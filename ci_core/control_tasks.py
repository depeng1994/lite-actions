"""Control Center CLI task source transport isomorphic to GitCodeClient."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import urllib.error
from types import SimpleNamespace

from ci_core.contract import (
    CLI_PROVIDER,
    CLI_TASK_ID,
    SHA40,
    digest,
    is_valid_cli_repo,
    normalize,
    parse_plan,
)
from ci_core.control_client import ControlTransport
from ci_core.egress_policy import estimate_http1_request_bytes
from ci_core.gitcode import _attempt_number

CONTROL_REQUEST_BYTE_LIMIT = 2000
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
REPORT_STATUS_MAP = {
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
_OPTIONAL_REPORT_FIELDS = (
    "assets_groups",
    "result_status",
    "last_20_lines",
    "assets_group",
    "finished_at",
)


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


def _require_task_id(task_id: object) -> str:
    if not isinstance(task_id, str) or not CLI_TASK_ID.fullmatch(task_id):
        raise ValueError("invalid CLI task ID")
    return task_id


def _iso_timestamp(raw) -> str:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw) / 1000.0 if raw > 10**11 else float(raw)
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


class ControlCenterTaskClient(ControlTransport):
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
        super().__init__(
            worker, cfg, token, policy, extra_headers={"Accept": "application/json"}
        )
        self.owned_pools = owned_pools
        self._tasks_api_missing = False

    def _owns_task(self, task: dict) -> bool:
        task_worker = task.get("worker")
        if task_worker is not None and task_worker != self.worker:
            return False
        target_pool = task.get("target_pool") or task.get("pool")
        if not isinstance(target_pool, str) or not target_pool:
            return False
        owned = self.owned_pools() if callable(self.owned_pools) else self.owned_pools
        return owned is None or target_pool in owned

    def _fit_report_budget(
        self, path: str, body: dict, *, limit: int = CONTROL_REQUEST_BYTE_LIMIT
    ) -> dict:
        """Trim optional fields until the final HTTP/1.1 request is strictly < limit bytes."""
        while (
            estimate_http1_request_bytes(self._request(path, body, method="POST"))
            >= limit
        ):
            lines = body.get("last_20_lines")
            if isinstance(lines, list) and lines:
                lines.pop()
                continue
            for field in _OPTIONAL_REPORT_FIELDS:
                if field in body:
                    body.pop(field)
                    break
            else:
                raise ValueError("CLI result request exceeds egress byte budget")
        return body

    def request(self, method: str, path: str, data=None, *, timeout: int = 15):
        if (
            not path.startswith("/api/v1/worker/tasks")
            or path.startswith("//")
            or "://" in path
            or "\\" in path
            or ".." in path.split("/")
        ):
            raise ValueError("relative Control Center task API path required")
        return self._send(path, data, method=method, timeout=timeout, unique_keys=True)

    def _task_to_run(self, task: dict) -> dict | None:
        if not isinstance(task, dict) or not self._owns_task(task):
            return None
        raw_status = str(task.get("status") or task.get("state") or "QUEUED").upper()
        if task.get("cancel_requested") is True or raw_status not in ACTIVE_TASK_STATES:
            return None
        if raw_status in {"QUEUED", "PENDING"} and task.get("can_start") is False:
            return None
        task_id = task.get("task_id") or task.get("id")
        gitea_repo = task.get("gitea_repo")
        git_commit = task.get("git_commit")
        git_ref = task.get("git_ref")
        if (
            not isinstance(task_id, str)
            or not CLI_TASK_ID.fullmatch(task_id)
            or not is_valid_cli_repo(gitea_repo)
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
        return {
            "_ci_provider": CLI_PROVIDER,
            "_ci_repo": gitea_repo,
            "_ci_task": task,
            "id": task_id,
            "run_attempt": attempt,
            "head_sha": git_commit,
            "head_branch": git_ref,
            "actor": {"login": user} if isinstance(user, str) and user else {},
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
        try:
            body = self.request("GET", "/api/v1/worker/tasks")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                if not self._tasks_api_missing:
                    logging.info(
                        "Control Center CLI tasks endpoint not available yet (404); skipping polling"
                    )
                    self._tasks_api_missing = True
                return []
            raise
        self._tasks_api_missing = False
        if not isinstance(body, dict) or not isinstance(body.get("tasks", []), list):
            raise ValueError("invalid Control Center task list")
        return [
            run
            for row in body.get("tasks", [])
            if (run := self._task_to_run(row)) is not None
        ]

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
            env, node_env = raw_env["global"], raw_env.get("nodes")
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
            task_id = _require_task_id(str(run["id"]))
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
                cli=self._build_cli_payload(task, run),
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
        task_id = _require_task_id(run_id)
        body = self.request("GET", f"/api/v1/worker/tasks/{task_id}")
        task = body.get("task", body) if isinstance(body, dict) else None
        if not isinstance(task, dict):
            raise ValueError("invalid Control Center task payload")
        raw_status = str(task.get("status") or task.get("state") or "").upper()
        cancelled = (
            bool(task.get("cancel_requested")) or raw_status in CANCELLED_TASK_STATES
        )
        completed = cancelled or raw_status in TERMINAL_TASK_STATES
        return {
            "status": "completed" if completed else "in_progress",
            "run_attempt": _attempt_number(task.get("attempt", 1)),
            "cancelled": cancelled,
            "task_status": raw_status,
        }

    def send_result(self, task_id: str, payload: dict):
        task_id = _require_task_id(task_id)
        if not isinstance(payload, dict):
            raise ValueError("CLI result payload must be a JSON object")
        body = dict(payload)
        if isinstance(body.get("last_20_lines"), list):
            body["last_20_lines"] = list(body["last_20_lines"])
        raw_status = str(body.get("status") or "").upper()
        if raw_status in REPORT_STATUS_MAP:
            body.setdefault("result_status", raw_status)
            body["status"] = REPORT_STATUS_MAP[raw_status]
        if "timings" in body and "stage_timings" not in body:
            body["stage_timings"] = body.pop("timings")
        path = f"/api/v1/worker/tasks/{task_id}/report"
        self._fit_report_budget(path, body)
        return self.request("POST", path, body)

    def send_progress(self, task_id: str, phase: str, *, allocation=None):
        task_id = _require_task_id(task_id)
        mapped = REPORT_STATUS_MAP.get(str(phase or "").upper())
        body = {"task_id": task_id, "worker": self.worker, "phase": phase}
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
                    parsed = json.loads(raw) if raw else None
                    if isinstance(parsed, dict):
                        detail = str(parsed.get("error") or parsed.get("message") or "")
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
