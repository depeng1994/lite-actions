"""Control Center CLI task source transport isomorphic to GitCodeClient."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import ssl
import urllib.error
import urllib.request
from types import SimpleNamespace

from ci_core.contract import (
    CLI_PROVIDER,
    CLI_TASK_ID,
    REPOSITORY,
    SHA40,
    digest,
    normalize,
    parse_plan,
    parse_worker_identity,
)
from ci_core.egress_policy import (
    control_origin,
    control_proxy,
    estimate_http1_request_bytes,
)

RESPONSE_LIMIT = 1024 * 1024
CONTROL_REQUEST_BYTE_LIMIT = 2000


class TaskLaunchDeferred(RuntimeError):
    """Control Center rejected launching a task right now (e.g. 409 USER_RUNNING_LIMIT)."""

    def __init__(
        self,
        reason: str = "USER_RUNNING_LIMIT",
        *,
        status_code: int = 409,
        retry_after: float = 15.0,
    ):
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code
        self.retry_after = retry_after


ACTIVE_TASK_STATES = frozenset(
    {"QUEUED", "PENDING", "RESERVED", "STAGING", "RUNNING", "IN_PROGRESS"}
)
CANCELLED_TASK_STATES = frozenset(
    {"CANCELLED", "CANCELED", "CANCEL_REQUESTED", "CANCELLING", "STOPPED"}
)
TERMINAL_TASK_STATES = CANCELLED_TASK_STATES | frozenset(
    {
        "COMPLETED",
        "PASSED",
        "PASS",
        "FAILED",
        "FAIL",
        "TIMED_OUT",
        "INFRA_ERROR",
        "RESOURCE_TIMEOUT",
        "NOT_RUN",
    }
)
_REPORT_STATUS_MAP = {
    "QUEUED": "queued",
    "PENDING": "queued",
    "RESERVED": "staging",
    "STAGING": "staging",
    "PREPARE": "staging",
    "RUNNING": "running",
    "IN_PROGRESS": "running",
    "PASS": "passed",
    "PASSED": "passed",
    "FAIL": "failed",
    "FAILED": "failed",
    "INFRA_ERROR": "failed",
    "RESOURCE_TIMEOUT": "failed",
    "NOT_RUN": "failed",
    "TIMED_OUT": "timed_out",
    "CANCELLED": "cancelled",
    "CANCELED": "cancelled",
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON field")
        obj[key] = value
    return obj


def _attempt_number(raw) -> int:
    if type(raw) is str and raw.isascii() and raw.isdecimal():
        raw = int(raw)
    if type(raw) is not int or not 1 <= raw < 2**31:
        raise ValueError("invalid CLI task attempt")
    return raw


def _iso_timestamp(raw) -> str:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if ts > 10**11:
            ts /= 1000.0
        return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()
    if isinstance(raw, str) and raw.strip():
        parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat()
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _safe_label(task_name: object, fallback: str) -> str:
    raw = str(task_name or fallback).strip()
    cleaned = "".join(ch for ch in raw if ord(ch) >= 32 and ord(ch) != 127).strip()
    return (cleaned or fallback)[:115]


def _safe_workflow_suffix(task_name: object, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(task_name or fallback)).strip("-")
    return (cleaned or "task")[:64]


class ControlCenterTaskClient:
    """Poll queued CLI tasks, check cancellations, and submit results to Control Center."""

    provider = CLI_PROVIDER

    def __init__(
        self,
        worker: str,
        cfg: dict,
        token: str | None,
        *,
        policy=None,
        owned_pools=None,
    ):
        if not re.fullmatch(r"[!-~]{16,64}", token or ""):
            raise ValueError("INVALID_CONTROL_MACHINE_TOKEN")
        self.worker = worker
        self.zone = parse_worker_identity(worker)["zone"]
        self.origin = control_origin(cfg["control_center"]["url"])
        self.proxy = (
            control_proxy(cfg["control_center"]["proxy"])
            if "proxy" in cfg["control_center"]
            else None
        )
        self.policy = policy
        if owned_pools is None:
            if isinstance(cfg.get("owned_pools"), (list, tuple, set, frozenset)):
                owned_pools = frozenset(str(p) for p in cfg["owned_pools"])
            elif isinstance(cfg.get("pools"), dict):
                owned_pools = frozenset(
                    name
                    for name, pool in cfg["pools"].items()
                    if isinstance(pool, dict) and pool.get("owner") == self.zone
                )
        self._owned_pools_source = (
            owned_pools
            if callable(owned_pools) or owned_pools is None
            else frozenset(str(p) for p in owned_pools)
        )
        self.headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
            "User-Agent": "lite-actions-control-client/1.0",
        }

    def has_owned_pools(self) -> bool:
        return self._owned_pools_source is not None

    def set_owned_pools(self, owned_pools) -> None:
        self._owned_pools_source = (
            owned_pools
            if callable(owned_pools) or owned_pools is None
            else frozenset(str(p) for p in owned_pools)
        )

    def _owned_pools(self) -> set[str] | None:
        source = self._owned_pools_source
        if source is None:
            return None
        if callable(source):
            return {str(p) for p in source()}
        return set(source)

    def _owns_task(self, task: dict) -> bool:
        task_worker = task.get("worker")
        if task_worker is not None and task_worker != self.worker:
            return False
        target_pool = task.get("target_pool") or task.get("pool")
        if not isinstance(target_pool, str) or not target_pool:
            return False
        owned = self._owned_pools()
        if owned is not None and target_pool not in owned:
            return False
        return True

    def _build_request(
        self, method: str, path: str, data=None
    ) -> urllib.request.Request:
        payload = (
            json.dumps(
                data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
            if data is not None
            else None
        )
        headers = dict(self.headers)
        if payload is not None:
            headers["Content-Type"] = "application/json"
        return urllib.request.Request(
            self.origin + path,
            data=payload,
            headers=headers,
            method=method,
        )

    def _fit_report_budget(
        self, path: str, body: dict, *, limit: int = CONTROL_REQUEST_BYTE_LIMIT
    ) -> dict:
        """Trim optional fields until the final HTTP/1.1 request is strictly < limit bytes."""
        while True:
            req = self._build_request("POST", path, body)
            if estimate_http1_request_bytes(req) < limit:
                return body
            lines = body.get("last_20_lines")
            if isinstance(lines, list) and lines:
                lines.pop()
                continue
            if "assets_groups" in body:
                body.pop("assets_groups", None)
                continue
            if "result_status" in body:
                body.pop("result_status", None)
                continue
            if "last_20_lines" in body:
                body.pop("last_20_lines", None)
                continue
            if "assets_group" in body:
                body.pop("assets_group", None)
                continue
            if "finished_at" in body:
                body.pop("finished_at", None)
                continue
            raise ValueError("CLI result request exceeds egress byte budget")

    def request(self, method: str, path: str, data=None, *, timeout: int = 15):
        if (
            not path.startswith("/api/v1/worker/tasks")
            or path.startswith("//")
            or "://" in path
            or "\\" in path
            or ".." in path.split("/")
        ):
            raise ValueError("relative Control Center task API path required")
        req = self._build_request(method, path, data)
        if self.policy is not None:
            req = self.policy.before(req, repo="", provider="control")
        proxy_handlers = {"https": self.proxy} if self.proxy is not None else {}
        handlers: list[urllib.request.BaseHandler] = [
            urllib.request.ProxyHandler(proxy_handlers),
            _NoRedirect(),
        ]
        ca_file = os.environ.get("LITE_ACTIONS_CONTROL_CA_FILE")
        if ca_file:
            handlers.append(
                urllib.request.HTTPSHandler(
                    context=ssl.create_default_context(cafile=ca_file)
                )
            )
        opener = urllib.request.build_opener(*handlers)
        with opener.open(req, timeout=timeout) as response:
            raw = response.read(RESPONSE_LIMIT + 1)
        if len(raw) > RESPONSE_LIMIT:
            raise ValueError("CONTROL_RESPONSE_TOO_LARGE")
        return json.loads(raw, object_pairs_hook=_unique_object) if raw else None

    def _task_to_run(self, task: dict) -> dict | None:
        if not isinstance(task, dict):
            return None
        if not self._owns_task(task):
            return None
        raw_status = str(task.get("status") or task.get("state") or "QUEUED").upper()
        if task.get("cancel_requested") is True or raw_status not in ACTIVE_TASK_STATES:
            return None
        if raw_status in {"QUEUED", "PENDING"} and task.get("can_start") is False:
            return None
        task_id = task.get("task_id") or task.get("id")
        if not isinstance(task_id, str) or not CLI_TASK_ID.fullmatch(task_id):
            return None
        gitea_repo = task.get("gitea_repo")
        git_commit = task.get("git_commit")
        git_ref = task.get("git_ref")
        if (
            not isinstance(gitea_repo, str)
            or not REPOSITORY.fullmatch(gitea_repo)
            or ".." in gitea_repo.split("/")
            or not isinstance(git_commit, str)
            or not SHA40.fullmatch(git_commit)
            or not isinstance(git_ref, str)
            or not git_ref.startswith("refs/runs/")
        ):
            return None
        try:
            attempt = _attempt_number(task.get("attempt", 1))
            created_at = _iso_timestamp(task.get("created_at"))
        except (ValueError, TypeError, OverflowError):
            return None
        task_name = task.get("task_name") or task.get("name") or task_id
        user = task.get("user") or task.get("user_id")
        actor = {"login": user} if isinstance(user, str) and user else {}
        return {
            "_ci_provider": CLI_PROVIDER,
            "_ci_repo": gitea_repo,
            "_ci_task": task,
            "id": task_id,
            "run_attempt": attempt,
            "head_sha": git_commit,
            "head_branch": git_ref,
            "actor": actor,
            "path": CLI_PROVIDER,
            "name": f"lite-ci-cli-{_safe_workflow_suffix(task_name, task_id)}",
            "display_title": _safe_label(task_name, task_id),
            "run_number": 1,
            "created_at": created_at,
            "event": "cli",
            "status": "queued"
            if raw_status in {"QUEUED", "PENDING"}
            else "in_progress",
        }

    def running_workflows(self) -> list[dict]:
        body = self.request("GET", "/api/v1/worker/tasks")
        if not isinstance(body, dict):
            raise ValueError("invalid Control Center task list")
        rows = body.get("tasks", [])
        if not isinstance(rows, list):
            raise ValueError("invalid Control Center task rows")
        runs = []
        for row in rows:
            run = self._task_to_run(row)
            if run is not None:
                runs.append(run)
        return runs

    def _build_cli_payload(self, task: dict, run: dict) -> dict:
        image_ref = task.get("image_ref")
        image_digest = task.get("image_digest")
        if (
            isinstance(image_ref, str)
            and "@sha256:" not in image_ref
            and isinstance(image_digest, str)
            and image_digest.startswith("sha256:")
        ):
            image_ref = f"{image_ref}@{image_digest}"
        raw_env = task.get("env", {})
        node_env = task.get("node_env")
        if (
            isinstance(raw_env, dict)
            and isinstance(raw_env.get("global"), dict)
            and node_env is None
            and set(raw_env).issubset({"global", "nodes"})
        ):
            env = raw_env["global"]
            node_env = raw_env.get("nodes")
        else:
            env = raw_env
        cli = {
            "image_ref": image_ref,
            "gitea_repo": task.get("gitea_repo"),
            "git_ref": task.get("git_ref"),
            "git_commit": task.get("git_commit"),
            "nnodes": task.get("nnodes"),
            "ngpus_per_node": task.get("ngpus_per_node"),
            "commands": task.get("commands"),
            "env": env,
            "timeout_minute": task.get("timeout_minute"),
            "version_id": task.get("version_id"),
            "task_id": str(run["id"]),
        }
        if node_env is not None:
            cli["node_env"] = node_env
        user = task.get("user") or task.get("user_id")
        if user is not None:
            cli["user"] = user
        submit_ms = task.get("submit_ms")
        if submit_ms is None and isinstance(task.get("stage_timings"), dict):
            submit_ms = task["stage_timings"].get("submit_ms")
        if submit_ms is not None:
            cli["submit_ms"] = submit_ms
        for optional in ("uid", "base_image_id"):
            if task.get(optional) is not None:
                cli[optional] = task[optional]
        return cli

    def ci_request(self, run: dict) -> dict | None:
        task = run.get("_ci_task")
        if not isinstance(task, dict):
            task_id = str(run["id"])
            if not CLI_TASK_ID.fullmatch(task_id):
                raise ValueError("invalid CLI task ID")
            body = self.request("GET", f"/api/v1/worker/tasks/{task_id}")
            task = body.get("task", body) if isinstance(body, dict) else None
        if not isinstance(task, dict) or not self._owns_task(task):
            return None
        raw_status = str(task.get("status") or task.get("state") or "QUEUED").upper()
        if task.get("cancel_requested") is True or raw_status in TERMINAL_TASK_STATES:
            return None
        worker = task.get("worker") or self.worker
        target_pool = task.get("target_pool") or task.get("pool")
        timeout_minute = task.get("timeout_minute")
        if type(timeout_minute) is not int or timeout_minute < 1:
            raise ValueError("invalid cli timeout_minute")
        defaults = {
            "worker": worker,
            "target_pool": str(target_pool or ""),
            "docker": "",
        }
        cli_payload = self._build_cli_payload(task, run)
        case = normalize(
            SimpleNamespace(
                test_name="cli_task",
                test_descr=_safe_label(
                    task.get("task_name") or task.get("name"), str(run["id"])
                ),
                nnodes=task.get("nnodes"),
                ngpu=task.get("ngpus_per_node"),
                ci_kind="cli",
                ci_overrides={
                    "worker": worker,
                    "target_pool": target_pool,
                    "docker": None,
                },
                timeout=timeout_minute * 60,
                cli=cli_payload,
            ),
            defaults,
            0,
        )
        workflow = run["path"].rsplit("/", 1)[-1]
        repo = run.get("_ci_repo") or task.get("gitea_repo")
        plan = dict(
            schema=3,
            repo=repo,
            workflow=workflow,
            run_id=run["id"],
            attempt=run.get("run_attempt", 1),
            sha=run["head_sha"],
            defaults=defaults,
            cases=[case],
        )
        plan["plan_digest"] = digest(plan)
        parse_plan(plan, run, workflow, repo=repo)
        return plan

    def workflow_status(self, run_id: str) -> dict:
        if not isinstance(run_id, str) or not CLI_TASK_ID.fullmatch(run_id):
            raise ValueError("invalid CLI task ID")
        body = self.request("GET", f"/api/v1/worker/tasks/{run_id}")
        if not isinstance(body, dict):
            raise ValueError("invalid Control Center task status response")
        task = body.get("task", body)
        if not isinstance(task, dict):
            raise ValueError("invalid Control Center task payload")
        raw_status = str(task.get("status") or task.get("state") or "").upper()
        cancelled = (
            bool(task.get("cancel_requested")) or raw_status in CANCELLED_TASK_STATES
        )
        completed = cancelled or raw_status in TERMINAL_TASK_STATES
        attempt = _attempt_number(task.get("attempt", 1))
        return {
            "status": "completed" if completed else "in_progress",
            "run_attempt": attempt,
            "cancelled": cancelled,
            "task_status": raw_status,
        }

    def send_result(self, task_id: str, payload: dict, *, category: str = "terminal"):
        if not isinstance(task_id, str) or not CLI_TASK_ID.fullmatch(task_id):
            raise ValueError("invalid CLI task ID")
        if not isinstance(payload, dict):
            raise ValueError("CLI result payload must be a JSON object")
        body = dict(payload)
        if isinstance(body.get("last_20_lines"), list):
            body["last_20_lines"] = list(body["last_20_lines"])
        raw_status = str(body.get("status") or "").upper()
        if raw_status in _REPORT_STATUS_MAP:
            body.setdefault("result_status", raw_status)
            body["status"] = _REPORT_STATUS_MAP[raw_status]
        if "timings" in body and "stage_timings" not in body:
            body["stage_timings"] = body.pop("timings")
        path = f"/api/v1/worker/tasks/{task_id}/report"
        self._fit_report_budget(path, body)
        return self.request("POST", path, body)

    def send_progress(self, task_id: str, phase: str, *, allocation=None):
        if not isinstance(task_id, str) or not CLI_TASK_ID.fullmatch(task_id):
            raise ValueError("invalid CLI task ID")
        mapped = _REPORT_STATUS_MAP.get(str(phase or "").upper())
        body = {
            "task_id": task_id,
            "worker": self.worker,
            "phase": phase,
        }
        if mapped is not None:
            body["status"] = mapped
        if allocation is not None:
            body["allocated_nodes"] = list(allocation)
        try:
            return self.request("POST", f"/api/v1/worker/tasks/{task_id}/report", body)
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                detail = ""
                try:
                    raw = exc.read(1024)
                    if raw:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            detail = str(
                                parsed.get("error") or parsed.get("message") or ""
                            )
                except Exception:
                    pass
                retry_after = 15.0
                header = exc.headers.get("Retry-After") if exc.headers else None
                if isinstance(header, str) and header.strip():
                    try:
                        retry_after = max(0.0, float(header.strip()))
                    except ValueError:
                        pass
                raise TaskLaunchDeferred(
                    detail or "CONTROL_TASK_CONFLICT",
                    status_code=exc.code,
                    retry_after=retry_after,
                ) from exc
            logging.warning(
                "Control Center CLI status update deferred for %s (HTTPError %d)",
                task_id,
                exc.code,
            )
            return None
        except Exception as exc:
            logging.warning(
                "Control Center CLI status update deferred for %s (%s)",
                task_id,
                type(exc).__name__,
            )
            return None
