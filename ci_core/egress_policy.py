"""Worker-wide HTTP egress admission; budgets are reserved before opening a socket."""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

from ci_core.permissions import DIAGNOSTIC_FILE_MODE


class Deferred(Exception):
    """A local budget is exhausted; do not attempt or count an HTTP retry."""


class Rejected(ValueError):
    """A permanent policy rejection; never retry the same envelope."""


# Only the API reads needed for source proof, discovery, status and result correlation.
_READ = re.compile(
    r"(?:|/actions/runs(?:/[A-Za-z0-9_-]{1,128}(?:/artifacts|/attempts/[1-9][0-9]*(?:/jobs)?)?)?|/actions/workflows/[0-9]+|/actions/artifacts/[A-Za-z0-9_-]{1,128}/zip|/pulls/[0-9]+(?:/reviews)?|/branches/[A-Za-z0-9._/%-]{1,300}|/compare/[a-f0-9]{40}\.\.\.[a-f0-9]{40}|/commits/[a-f0-9]{40}/comments|/git/commits/[a-f0-9]{40})\Z"
)
_QUERY = {
    "status": r"queued|in_progress|RUNNING",
    "page": r"[1-9][0-9]?",
    "per_page": r"100|10|1",
    "name": r"lite-ci-(?:source|request|cleanup)-[1-9][0-9]*",
}


def yellow_body(payload, commit, *, expected_worker="yellow"):
    from ci_core.contract import is_valid_worker_id, worker_zone
    from ci_core.logs import yellow_lines

    if not payload:
        raise Rejected("YELLOW_ENVELOPE_SIZE")
    from ci_core.registry import _unique

    obj = json.loads(payload, object_pairs_hook=_unique)
    if set(obj) != {"body"} or not isinstance(obj["body"], str):
        raise Rejected("YELLOW_ENVELOPE_SHAPE")
    body = obj["body"]
    if body.startswith("Lite-CI-PROGRESS "):
        r = json.loads(body[len("Lite-CI-PROGRESS ") :], object_pairs_hook=_unique)
        keys = {"run_id", "attempt", "case_id", "worker", "plan_digest", "phase"}
        if (
            set(r) - {"dispatch_id"} != keys
            or r["phase"] != "QUEUED"
            or len(payload) > 1024
        ):
            raise Rejected("YELLOW_ACK_INVALID")
    elif body.startswith(("Lite-CI-V3 ", "Lite-CI-V4 ")):
        _, _, text = body.partition("\n")
        r = json.loads(text, object_pairs_hook=_unique)
        lines = r.get("diagnostics", r.get("last_20_lines"))
        if (
            not isinstance(lines, list)
            or r.get("sha") != commit
            or lines != yellow_lines(lines)
        ):
            raise Rejected("YELLOW_DIAGNOSTICS_INVALID")
        allowed = {
            "schema",
            "repo",
            "workflow",
            "run_id",
            "attempt",
            "sha",
            "plan_digest",
            "case_id",
            "test_id",
            "worker",
            "target_pool",
            "docker",
            "resources",
            "status",
            "exit_code",
            "cleanup_verified",
            "last_20_lines",
            "diagnostics",
            "log_locator",
            "source_digest",
            "finished_at",
            "dispatch_id",
        }
        if set(r) - allowed or ("diagnostics" in r) == ("last_20_lines" in r):
            raise Rejected("YELLOW_RESULT_FIELDS")
    else:
        raise Rejected("YELLOW_WRITE_NOT_ALLOWED")
    run_id = r.get("run_id")
    if (
        not (
            (type(run_id) is int and 0 < run_id < 2**63)
            or (type(run_id) is str and re.fullmatch(r"[0-9A-Za-z_-]{1,128}", run_id))
        )
        or type(r.get("attempt")) is not int
        or not 1 <= r["attempt"] < 2**31
    ):
        raise Rejected("YELLOW_RUN_IDENTITY_INVALID")
    if not re.fullmatch(
        r"case_[0-9]{3}_[a-z][a-z0-9_]{0,79}", str(r.get("case_id"))
    ) or not re.fullmatch(r"[0-9a-f]{64}", str(r.get("plan_digest"))):
        raise Rejected("YELLOW_CASE_IDENTITY_INVALID")
    if "dispatch_id" in r and not re.fullmatch(
        r"[0-9A-Za-z_-]{1,128}", str(r["dispatch_id"])
    ):
        raise Rejected("YELLOW_DISPATCH_INVALID")
    if not body.startswith("Lite-CI-PROGRESS "):
        from ci_core.contract import REPOSITORY, STATUS
        from ci_core.reporting import marker

        required = {
            "schema",
            "sha",
            "repo",
            "workflow",
            "test_id",
            "target_pool",
            "docker",
            "resources",
            "status",
            "exit_code",
            "cleanup_verified",
        }
        if (
            not required <= r.keys()
            or r["schema"] != 3
            or r["status"] not in STATUS
            or type(r["exit_code"]) is not int
            or type(r["cleanup_verified"]) is not bool
        ):
            raise Rejected("YELLOW_RESULT_SHAPE")
        if (
            not REPOSITORY.fullmatch(str(r["repo"]))
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,180}\.ya?ml", str(r["workflow"]))
            or r["test_id"] != r["case_id"][9:]
        ):
            raise Rejected("YELLOW_RESULT_IDENTITY_INVALID")
        envelope_run = {
            "id": run_id,
            "run_attempt": r["attempt"],
            "_ci_dispatch_id": r.get("dispatch_id"),
        }
        if body.split("\n", 1)[0] != marker(envelope_run, r):
            raise Rejected("YELLOW_RESULT_MARKER")
        res = r["resources"]
        if (
            type(res) is not dict
            or set(res) != {"nodes", "devices_per_node"}
            or any(type(n) is not int or not 0 <= n <= 256 for n in res.values())
        ):
            raise Rejected("YELLOW_RESOURCES_INVALID")
        if any(
            v is not None and not re.fullmatch(r"[0-9A-Za-z._:/-]{1,256}", str(v))
            for v in (r["docker"], r["target_pool"])
        ):
            raise Rejected("YELLOW_BINDING_INVALID")
        if "source_digest" in r and not re.fullmatch(
            r"[0-9a-f]{64}", str(r["source_digest"])
        ):
            raise Rejected("YELLOW_SOURCE_DIGEST_INVALID")
        if "finished_at" in r and type(r["finished_at"]) is not int:
            raise Rejected("YELLOW_FINISH_INVALID")
        if "log_locator" in r:
            from ipaddress import IPv4Address

            loc = r["log_locator"]
            if (
                type(loc) is not dict
                or set(loc) != {"host", "path"}
                or not isinstance(loc["host"], str)
                or not re.fullmatch(
                    r"/[0-9A-Za-z./_-]{1,600}/(?:run|probe|pipeline)\.log",
                    str(loc["path"]),
                )
                or ".." in loc["path"].split("/")
            ):
                raise Rejected("YELLOW_LOCATOR_INVALID")
            ip, _, port = loc["host"].partition(":")
            IPv4Address(ip)
            if port and (not port.isdigit() or not 1 <= int(port) <= 65535):
                raise Rejected("YELLOW_LOCATOR_INVALID")
    worker_id = r.get("worker")
    if not is_valid_worker_id(worker_id) or worker_zone(worker_id) != "yellow":
        raise Rejected("YELLOW_IDENTITY_MISMATCH")
    if (
        expected_worker is not None
        and expected_worker != "yellow"
        and worker_id != expected_worker
    ):
        raise Rejected("YELLOW_IDENTITY_MISMATCH")


def _category(provider, method, path, payload, override=None):
    if override is not None:
        if override not in {
            "discovery_get",
            "metadata_get",
            "cancel_check_get",
            "ack",
            "ack_retry",
            "ack_retry_lookup",
            "progress",
            "terminal",
            "terminal_retry",
            "terminal_retry_lookup",
            "terminal_replay_lookup",
            "old_result_replay_lookup",
            "other_write",
        }:
            raise Rejected("UNKNOWN_EGRESS_CATEGORY")
        return override
    if method == "GET" and path == "/actions/runs":
        return "discovery_get"
    if method == "POST" and path.endswith("/comments"):
        body = (payload or b"").decode("utf-8", "replace")
        if body.startswith('{"body":"Lite-CI-PROGRESS '):
            return "ack"
        if body.startswith('{"body":"Lite-CI-V3 ') or body.startswith(
            '{"body":"Lite-CI-V4 '
        ):
            return "terminal"
        return "other_write"
    return "metadata_get" if method == "GET" else "other_write"


def estimate_http1_request_bytes(request):
    """Count explicit headers plus a conservative urllib framing allowance."""
    url = urllib.parse.urlsplit(request.full_url)
    target = (url.path or "/") + (f"?{url.query}" if url.query else "")
    headers = sum(
        len(f"{key}: {value}\r\n".encode()) for key, value in request.header_items()
    )
    return (
        len(f"{request.get_method()} {target} HTTP/1.1\r\n".encode())
        + len(f"Host: {url.netloc}\r\n".encode())
        + headers
        + 2
        + 128
        + len(request.data or b"")
    )


_CONTROL_READ = re.compile(
    r"/api/v1/worker/(?:commands|configs/[1-9][0-9]*|tasks(?:/[A-Za-z0-9_-]{1,128})?)"
)
_CONTROL_WRITE = re.compile(
    r"/api/v1/worker/(?:heartbeat|command-receipts|events|snapshots|test-workers/(?:register|deregister)|tasks/[A-Za-z0-9_-]{1,128}/(?:result|status))"
)


def control_origin(url):
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not re.fullmatch(r"[a-z0-9.-]{1,80}(?::[0-9]{1,5})?", parsed.netloc)
        or parsed.port == 0
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("INVALID_CONTROL_CENTER_ORIGIN")
    return f"https://{parsed.netloc}"


def control_proxy(url):
    """Validate an explicit proxy URL without exposing its userinfo."""
    if not isinstance(url, str) or any(
        ord(char) < 32 or ord(char) == 127 for char in url
    ):
        raise ValueError("INVALID_CONTROL_CENTER_PROXY")
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError("INVALID_CONTROL_CENTER_PROXY") from None
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or port is not None
        and not 1 <= port <= 65535
        or any(
            ord(char) < 32 or ord(char) == 127
            for value in (parsed.username, parsed.password)
            for char in urllib.parse.unquote(value or "")
        )
    ):
        raise ValueError("INVALID_CONTROL_CENTER_PROXY")
    return url


class Egress:
    def __init__(self, worker, cfg, clock=time.time):
        from ci_core.contract import parse_worker_identity

        try:
            identity = parse_worker_identity(worker)
        except ValueError as exc:
            raise Rejected("UNKNOWN_WORKER") from exc
        self.worker = worker
        self.zone = identity["zone"]
        self.is_test = identity["is_test"]
        self.cfg = cfg
        self.clock = clock
        ledger_dir = (
            cfg.get("egress_ledger_dir")
            or cfg.get("zone_state_dir")
            or cfg["state_dir"]
        )
        self.root = Path(ledger_dir)
        self.path = self.root / "http-egress.json"
        self._lock = threading.Lock()

    def before(self, request, *, repo, provider, storage=False, category=None):
        if provider == "control":
            return self._control(request)
        if self.zone != "yellow":
            return request
        url = urllib.parse.urlsplit(request.full_url)
        method = request.get_method()
        payload = request.data
        if (
            url.scheme != "https"
            or url.username
            or url.password
            or url.fragment
            or url.port not in (None, 443)
        ):
            raise Rejected("UNTRUSTED_DESTINATION")
        if storage:
            if (
                method != "GET"
                or payload is not None
                or url.hostname not in self.cfg.get("artifact_hosts", [])
                or any(
                    k.lower() in ("authorization", "private-token", "cookie")
                    for k, _ in request.header_items()
                )
            ):
                raise Rejected("UNTRUSTED_ARTIFACT_DESTINATION")
        else:
            host = {"github": "api.github.com", "gitcode": "api.gitcode.com"}[provider]
            prefix = (
                r"/repos/" if provider == "github" else r"/api/v[58]/repos/"
            ) + re.escape(repo)
            match = re.fullmatch(prefix + r"(/.*|)", url.path)
            if url.hostname != host or not match:
                raise Rejected("UNTRUSTED_API")
            path = match[1]
            if (
                len(url.query) > 300
                or len(url.query.split("&")) > 4
                or ".." in urllib.parse.unquote(path).split("/")
            ):
                raise Rejected("UNSUPPORTED_URL")
            if method == "GET":
                if (
                    not (
                        _READ.fullmatch(path)
                        or (
                            provider == "gitcode"
                            and not url.query
                            and re.fullmatch(
                                r"/commits/refs%2Fmerge-requests%2F[1-9][0-9]{0,9}%2Fmerge",
                                path,
                            )
                        )
                    )
                    or payload is not None
                    or not all(
                        k in _QUERY and re.fullmatch(_QUERY[k], v)
                        for k, v in urllib.parse.parse_qsl(
                            url.query, keep_blank_values=True, strict_parsing=True
                        )
                    )
                ):
                    raise Rejected("UNSUPPORTED_READ")
            else:
                m = re.fullmatch(r"/commits/([a-f0-9]{40})/comments", path)
                if method != "POST" or url.query or not m:
                    raise Rejected("UNSUPPORTED_WRITE")
                yellow_body(payload, m[1], expected_worker=self.worker)
        size = estimate_http1_request_bytes(request)
        category = _category(
            provider, method, path if not storage else url.path, payload, category
        )
        if size >= 2000 and category in {"terminal", "terminal_retry"} and payload:
            # Diagnostics are optional; preserve every identity, result and cleanup field.
            from ci_core.registry import _unique

            try:
                envelope = json.loads(payload, object_pairs_hook=_unique)
                body = envelope["body"]
                marker, sep, text = body.partition("\n")
                result = json.loads(text, object_pairs_hook=_unique) if sep else None
                if isinstance(result, dict) and (
                    "diagnostics" in result or "last_20_lines" in result
                ):
                    key = "diagnostics" if "diagnostics" in result else "last_20_lines"
                    result[key] = []
                    envelope["body"] = (
                        marker
                        + "\n"
                        + json.dumps(result, separators=(",", ":"), ensure_ascii=False)
                    )
                    payload = json.dumps(
                        envelope, separators=(",", ":"), ensure_ascii=False
                    ).encode()
                    request.data = payload
                    size = estimate_http1_request_bytes(request)
            except (ValueError, KeyError, TypeError):
                pass
        if size >= 2000:
            self.record_rejection(provider, category, size)
            raise Rejected("REQUEST_SIZE_LIMIT")
        self.reserve(
            method == "GET",
            size,
            len(payload or b""),
            provider=provider,
            repo=repo,
            category=category,
        )
        return request

    def _control(self, request):
        settings = self.cfg.get("control_center") or {}
        url = urllib.parse.urlsplit(request.full_url)
        method = request.get_method()
        read = method == "GET"
        valid_path = (_CONTROL_READ if read else _CONTROL_WRITE).fullmatch(url.path)
        if (
            f"{url.scheme}://{url.netloc}" != control_origin(settings.get("url", ""))
            or url.query
            or url.fragment
            or not valid_path
            or (read and request.data is not None)
            or (not read and (method != "POST" or request.data is None))
        ):
            raise Rejected("UNTRUSTED_CONTROL_DESTINATION")
        if self.is_test:
            raise Rejected("UNTRUSTED_CONTROL_DESTINATION")
        size = estimate_http1_request_bytes(request)
        category = url.path.split("/")[4].replace("-", "_")
        if size >= 2000:
            if self.zone == "yellow":
                self.record_rejection("control", category, size)
            raise Rejected("REQUEST_SIZE_LIMIT")
        if self.zone == "yellow":
            self.reserve(
                read,
                size,
                len(request.data or b""),
                provider="control",
                repo="control-center",
                category=category,
            )
        return request

    @staticmethod
    def _counter_row(counters, key):
        row = counters.setdefault(key, {})
        # Upgrade earlier persisted counters without resetting A07 totals.
        row.setdefault("admitted", row.get("sent", 0))
        row.setdefault("rejected", 0)
        row.setdefault("overlimit_rejected", row.get("rejected", 0))
        row.setdefault("sent_violations", 0)
        row.setdefault("max_request_bytes", 0)
        row.setdefault("bytes", 0)
        return row

    def record_rejection(self, provider, category, size):
        self.reserve_counter(provider, category, size, rejected=True)

    def reserve_counter(self, provider, category, size, *, rejected=False):
        with self._lock, (self.root / "http-egress.lock").open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            now = self.clock()
            saved = (
                json.loads(self.path.read_bytes())
                if self.path.exists()
                else {
                    "at": now,
                    "day": int(now // 86400),
                    "used": 0,
                    "reads": 10,
                    "writes": 4,
                    "bytes": 16384,
                    "requests": 0,
                }
            )
            counters = saved.setdefault("classified", {})
            key = f"{provider}:{category}"
            row = self._counter_row(counters, key)
            row["rejected" if rejected else "admitted"] += 1
            if rejected:
                row["overlimit_rejected"] += 1
            row["max_request_bytes"] = max(row["max_request_bytes"], size)
            if not rejected:
                row["bytes"] += size
            self._save(saved)

    def record_sent_violation(self, provider, category, size):
        """Persist a post-send audit finding; normal admission never calls this."""
        with self._lock, (self.root / "http-egress.lock").open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            saved = (
                json.loads(self.path.read_bytes())
                if self.path.exists()
                else {
                    "at": self.clock(),
                    "day": int(self.clock() // 86400),
                    "used": 0,
                    "reads": 10,
                    "writes": 4,
                    "bytes": 16384,
                    "requests": 0,
                }
            )
            row = self._counter_row(
                saved.setdefault("classified", {}), f"{provider}:{category}"
            )
            row["sent_violations"] += 1
            row["max_request_bytes"] = max(row["max_request_bytes"], size)
            self._save(saved)

    def _save(self, saved):
        with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as temp:
            name = temp.name
            try:
                temp.write(json.dumps(saved, allow_nan=False).encode())
                temp.flush()
                os.fsync(temp.fileno())
                os.replace(name, self.path)
                os.chmod(self.path, DIAGNOSTIC_FILE_MODE)
                fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                Path(name).unlink(missing_ok=True)

    def reserve(
        self,
        read,
        size,
        body_bytes=0,
        *,
        provider="unknown",
        repo="unknown",
        category="other",
    ):
        with self._lock, (self.root / "http-egress.lock").open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            now = self.clock()
            day = int(now // 86400)
            saved = (
                json.loads(self.path.read_bytes())
                if self.path.exists()
                else {
                    "at": now,
                    "day": day,
                    "used": 0,
                    "reads": 10,
                    "writes": 4,
                    "bytes": 16384,
                    "requests": 0,
                }
            )
            if now < saved["at"] or day < saved["day"]:
                raise Deferred("CLOCK_ROLLBACK")
            elapsed = now - saved["at"]
            saved["at"] = now
            if day > saved["day"]:
                saved.update(day=day, used=0, by_worker={})
            for key, cap, rate in [
                ("reads", 10, 60),
                ("writes", 4, 12),
                ("bytes", 16384, 131072),
            ]:
                saved[key] = min(cap, saved[key] + elapsed * rate / 60)
            key = "reads" if read else "writes"
            if category == "discovery_get":
                window = int(now // 600)
                polls = saved.setdefault("discovery_600s", {})
                entry = polls.setdefault(
                    f"{provider}:{repo}", {"window": window, "count": 0}
                )
                if entry["window"] != window:
                    entry.update(window=window, count=0)
                cap = 20 if provider == "github" else 10
                total = saved.setdefault(
                    "discovery_600s_total", {"window": window, "count": 0}
                )
                if total["window"] != window:
                    total.update(window=window, count=0)
                if entry["count"] >= cap or total["count"] >= 50:
                    raise Deferred("DISCOVERY_POLL_LIMIT")
            if provider == "control" and self.cfg["daily_upload_bytes"] - saved[
                "used"
            ] - size < (self.cfg["control_center"].get("ci_reserve_bytes", 262144)):
                raise Deferred("CONTROL_CI_RESERVE")
            if (
                saved[key] < 1
                or saved["bytes"] < size
                or saved["used"] + size > self.cfg["daily_upload_bytes"]
            ):
                raise Deferred("YELLOW_BUDGET_EXHAUSTED")
            if category == "discovery_get":
                entry["count"] += 1
                total["count"] += 1
            saved[key] -= 1
            saved["bytes"] -= size
            saved["used"] += size
            by_worker = saved.setdefault("by_worker", {})
            by_worker[self.worker] = by_worker.get(self.worker, 0) + size
            saved["requests"] += 1
            saved["body_bytes"] = saved.get("body_bytes", 0) + body_bytes
            counter = "read_attempts" if read else "write_attempts"
            saved[counter] = saved.get(counter, 0) + 1
            counters = saved.setdefault("classified", {})
            row = self._counter_row(counters, f"{provider}:{category}")
            row["admitted"] += 1
            row["bytes"] += size
            row["max_request_bytes"] = max(row["max_request_bytes"], size)
            self._save(saved)
