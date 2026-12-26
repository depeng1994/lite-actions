"""Blue-zone GitCode PR start and result summary comment reporter.

This module moves PR comment reporting out of GitCode Actions workflows so
repositories like ``cann/torchtitan-npu`` require zero workflow secrets.
It runs strictly on production Blue Workers (never Yellow Workers) and posts
PR comments for both Blue (A5) and Yellow (A3) GitCode PR runs:

- Yellow cases strictly report pass/fail status only (never log text).
- Blue cases include a concise root-cause summary and a defense-in-depth
  redacted error excerpt inside a collapsible ``<details>`` block.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path

from ci_core.contract import worker_zone
from ci_core.logs import redact_public_line
from ci_core.permissions import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE

GITCODE_WEB_BASE = "https://gitcode.com"
MAX_PR_COMMENT_CHARS = 15000
DEFAULT_GITCODE_RESULT_AUTHORS = ("depeng1994", "weixin_69877254", "hitwdy", "Messi8")
STATE_FILENAME = "gitcode-pr-reports.json"
RETENTION_SECONDS = 7 * 86400
WORKFLOW_END_GRACE_SECONDS = 15.0
MAX_TRACK_SECONDS = 6 * 3600
DEFAULT_POLL_INTERVAL_SECONDS = 15.0

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_EMP_ID_PATH_RE = re.compile(r"(?<=/)[a-zA-Z]\d{8}(?=/|\b)")
_EXC_LINE_RE = re.compile(
    r"\b(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Fault)|CI_FAILURE)\b(?::|\s)"
)
_WRAPPER_EXC_RE = re.compile(r"\b(?:ChildFailedError|CalledProcessError|CI_FAILURE)\b")
_DECORATION_LINE_RE = re.compile(
    r"^(?:[-=~^_*]{3,}|Traceback \(most recent call last\):|Root Cause.*|"
    r"File \".*\"|from user code:.*|\[?\d+\]?:?)$"
)
_VALID_STATUSES = frozenset(
    {
        "PASS",
        "FAIL",
        "INFRA_ERROR",
        "RESOURCE_TIMEOUT",
        "TIMED_OUT",
        "CANCELLED",
        "NOT_RUN",
    }
)


def sanitize_public_line(line: str) -> str:
    """Defense-in-depth redaction for public PR comments."""
    text = _ANSI_RE.sub("", line).replace("\r", "")
    text = redact_public_line(text)
    text = _EMP_ID_PATH_RE.sub("[REDACTED_USER]", text)
    return text


def infer_suite(cases: list[dict]) -> str:
    zones = {
        worker_zone(str(item.get("worker") or ""))
        for item in cases
        if item.get("worker")
    }
    if zones == {"yellow"}:
        return "a3"
    if zones == {"blue"}:
        return "a5"
    return "nightly"


def gitcode_run_url(repo: str, run_id: str) -> str:
    return f"{GITCODE_WEB_BASE}/{repo}/actions/runs/{run_id}"


def _format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60:02d}s"
    return f"{total // 3600}h {(total % 3600) // 60:02d}m {total % 60:02d}s"


def _escape_table_cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|").replace("`", "'")


def _case_passed(result: dict | None) -> bool:
    return (
        result is not None
        and result.get("status") == "PASS"
        and type(result.get("exit_code")) is int
        and result["exit_code"] == 0
        and result.get("cleanup_verified") is True
    )


def _is_blue_worker(worker: str) -> bool:
    return worker == "blue" or worker.startswith("blue-")


def _summarize_blue_failure(
    result: dict | None,
    sanitized_lines: list[str],
    *,
    offline: bool,
    timed_out: bool,
) -> str:
    if offline:
        return "Worker 离线（未在超时时间内收到 ACK）"
    if timed_out:
        return "等待结果超时"
    if result is None:
        return "未收到执行结果"
    non_empty = [line.strip() for line in sanitized_lines if line.strip()]
    if non_empty:
        exc_matches = [line for line in non_empty if _EXC_LINE_RE.search(line)]
        preferred = [line for line in exc_matches if not _WRAPPER_EXC_RE.search(line)]
        chosen = (preferred or exc_matches)[-1] if exc_matches else None
        if chosen is None:
            for line in reversed(non_empty):
                if not _DECORATION_LINE_RE.match(line):
                    chosen = line
                    break
        chosen = chosen or non_empty[-1]
        cleaned = _escape_table_cell(chosen)
        if len(cleaned) > 120:
            cleaned = cleaned[:117] + "..."
        return f"`{cleaned}`"
    status = str(result.get("status") or "UNKNOWN")
    rc = result.get("exit_code")
    if status == "PASS" and result.get("cleanup_verified") is not True:
        return "清理校验未通过 (cleanup_verified=False)"
    if status == "TIMED_OUT":
        return "执行超时（未返回日志片段）"
    if status == "RESOURCE_TIMEOUT":
        return "等待 NPU 资源超时"
    if status == "INFRA_ERROR":
        return f"环境异常 (rc={rc}，未返回日志片段)"
    return f"执行失败 (status={status}, rc={rc}，未返回报错片段)"


def format_start_comment(
    *,
    repo: str,
    run_id: str,
    attempt: int,
    suite: str,
    sha: str,
) -> str:
    run_url = gitcode_run_url(repo, run_id)
    return "\n".join(
        [
            f"<!-- lite-ci:start run_id={run_id} attempt={attempt} suite={suite} sha={sha} -->",
            f"| 🚀 lite-ci {suite} 流水线已启动 |",
            "| --- |",
            f"| 📋 执行详情: [点击查看流水线]({run_url}) · Commit: `{sha[:8]}` |",
        ]
    )


def format_result_comment(
    *,
    repo: str,
    run_id: str,
    attempt: int,
    suite: str,
    sha: str,
    cases: list[dict],
    results: dict[str, dict],
    acked: set[str],
    elapsed_seconds: float,
    timed_out: bool = False,
) -> str:
    rows = []
    failure_blocks = []
    passed = 0
    offline_count = 0

    for item in cases:
        case_id = item["case_id"]
        case_name = item["test_id"]
        worker = str(item.get("worker") or "")
        blue = _is_blue_worker(worker)
        result = results.get(case_id)
        is_offline = result is None and case_id not in acked

        if _case_passed(result):
            passed += 1
            rows.append(f"| `{case_name}` | ✅ PASS | - |")
            continue

        if is_offline:
            offline_count += 1
            status_cell = "❌ OFFLINE"
            status_label = "OFFLINE"
        elif result is None and timed_out:
            status_cell = "⏱️ TIMEOUT"
            status_label = "TIMEOUT"
        elif result is None:
            status_cell = "❌ ERROR"
            status_label = "ERROR"
        else:
            raw_status = str(result.get("status") or "FAIL")
            if raw_status in ("TIMED_OUT", "RESOURCE_TIMEOUT"):
                status_cell = f"⏱️ {raw_status}"
                status_label = raw_status
            elif raw_status == "PASS":
                status_cell = "❌ FAIL"
                status_label = "FAIL"
            else:
                status_cell = f"❌ {raw_status}"
                status_label = raw_status

        if not blue:
            # Yellow (or unknown) zone: strictly report pass/fail only, never emit log text.
            rows.append(f"| `{case_name}` | {status_cell} | 黄区用例仅反馈执行状态 |")
            continue

        raw_lines = (result or {}).get("last_20_lines") or []
        sanitized = [sanitize_public_line(line) for line in raw_lines]
        while sanitized and not sanitized[0].strip():
            sanitized.pop(0)
        while sanitized and not sanitized[-1].strip():
            sanitized.pop()
        reason_cell = _summarize_blue_failure(
            result,
            sanitized,
            offline=is_offline,
            timed_out=(result is None and timed_out),
        )
        rows.append(f"| `{case_name}` | {status_cell} | {reason_cell} |")
        if sanitized:
            rc = (result or {}).get("exit_code")
            excerpt = "\n".join(sanitized).replace("```", "` ` `")
            rc_part = f", rc={rc}" if rc is not None else ""
            summary_tag = (
                f"🔍 报错片段：<code>{case_name}</code>"
                f"（<code>{status_label}</code>{rc_part}）"
            )
            failure_blocks.append(
                "\n".join(
                    [
                        "<details>",
                        f"<summary>{summary_tag}</summary>",
                        "",
                        "```text",
                        excerpt,
                        "```",
                        "",
                        "</details>",
                    ]
                )
            )

    total = len(cases)
    all_passed = passed == total and offline_count == 0 and not timed_out
    icon = "✅" if all_passed else "❌"
    run_url = gitcode_run_url(repo, run_id)
    marker = (
        f"<!-- lite-ci:result run_id={run_id} attempt={attempt} suite={suite} sha={sha} "
        f"passed={passed} total={total} status={'PASS' if all_passed else 'FAIL'} -->"
    )
    lines = [
        marker,
        f"### {icon} lite-ci {suite} 执行结果（{passed}/{total} 通过）",
        f"> 📋 执行详情: [点击查看流水线]({run_url}) · Commit: `{sha[:8]}` · 耗时: {_format_duration(elapsed_seconds)}",
        "",
        "| Case | 状态 | 失败原因 |",
        "| --- | --- | --- |",
        *rows,
    ]
    body = "\n".join(lines)
    if failure_blocks:
        for block in failure_blocks:
            candidate = body + "\n\n" + block
            if len(candidate) <= MAX_PR_COMMENT_CHARS:
                body = candidate
            else:
                body += "\n\n> ⚠️ 报错片段过长，已省略剩余用例，请查看流水线日志。"
                break
    return body


def collect_acked(
    comments: list[dict],
    entry: dict,
    *,
    authors: frozenset[str],
) -> set[str]:
    cases_by_id = {item["case_id"]: item for item in entry["cases"]}
    run_id = entry["run_id"]
    attempt = entry["attempt"]
    dispatch_id = entry.get("dispatch_id") or ""
    acked: set[str] = set()
    prefix = "Lite-CI-PROGRESS "
    for comment in comments:
        login = str((comment.get("user") or {}).get("login") or "").strip().lower()
        body = comment.get("body") or ""
        if login not in authors or not body.startswith(prefix):
            continue
        try:
            progress = json.loads(body[len(prefix) :])
        except json.JSONDecodeError:
            continue
        if not isinstance(progress, dict):
            continue
        case_id = progress.get("case_id")
        if (
            str(progress.get("run_id") or "") == run_id
            and progress.get("attempt") == attempt
            and (not dispatch_id or progress.get("dispatch_id") == dispatch_id)
            and case_id in cases_by_id
            and progress.get("worker") == cases_by_id[case_id]["worker"]
        ):
            acked.add(case_id)
    return acked


def collect_results(
    comments: list[dict],
    entry: dict,
    *,
    authors: frozenset[str],
) -> dict[str, dict]:
    cases_by_id = {item["case_id"]: item for item in entry["cases"]}
    run_id = entry["run_id"]
    attempt = entry["attempt"]
    dispatch_id = entry.get("dispatch_id") or ""
    sha = entry["sha"]
    prefix = (
        f"Lite-CI-V3 {run_id}:{attempt}:{dispatch_id}:"
        if dispatch_id
        else f"Lite-CI-V3 {run_id}:{attempt}:"
    )
    results: dict[str, dict] = {}
    for comment in comments:
        login = str((comment.get("user") or {}).get("login") or "").strip().lower()
        body = comment.get("body") or ""
        if login not in authors or not body.startswith(prefix):
            continue
        marker, separator, payload = body.partition("\n")
        if not separator:
            continue
        case_id = marker[len(prefix) :]
        if case_id not in cases_by_id:
            continue
        try:
            result = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(result, dict):
            continue
        expected_case = cases_by_id[case_id]
        if (
            result.get("sha") != sha
            or str(result.get("run_id") or "") != run_id
            or result.get("attempt") != attempt
            or (dispatch_id and result.get("dispatch_id") != dispatch_id)
            or result.get("case_id") != case_id
            or result.get("test_id") != expected_case["test_id"]
            or result.get("worker") != expected_case["worker"]
        ):
            continue
        status = result.get("status")
        if not isinstance(status, str) or status not in _VALID_STATUSES:
            continue
        raw_lines = result.get("last_20_lines") or result.get("diagnostics") or []
        if not isinstance(raw_lines, list) or any(
            not isinstance(line, str) for line in raw_lines
        ):
            raw_lines = []
        # Never carry diagnostic lines for non-blue cases even in memory.
        cleaned_lines = raw_lines if _is_blue_worker(expected_case["worker"]) else []
        results[case_id] = {
            "status": status,
            "exit_code": result.get("exit_code"),
            "cleanup_verified": result.get("cleanup_verified"),
            "last_20_lines": cleaned_lines,
        }
    return results


def _has_marker(pr_comments: list[dict], kind: str, run_id: str, attempt: int) -> bool:
    exact = f"<!-- lite-ci:{kind} run_id={run_id} attempt={attempt} "
    legacy = f"<!-- lite-ci:{kind} run_id={run_id} suite="
    for comment in pr_comments:
        body = comment.get("body") or ""
        if exact in body or (attempt == 1 and legacy in body):
            return True
    return False


class GitCodePRReporter:
    """Tracks active GitCode PR runs on Blue Worker and posts start/result comments."""

    def __init__(
        self,
        state_dir: Path | str,
        *,
        zone: str,
        is_test: bool = False,
        result_authors: set[str] | frozenset[str] | tuple[str, ...] | None = None,
        clock=time.time,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ):
        if zone != "blue" or is_test:
            raise ValueError(
                "GitCodePRReporter is restricted to production blue workers"
            )
        authors_raw = (
            DEFAULT_GITCODE_RESULT_AUTHORS if result_authors is None else result_authors
        )
        authors = frozenset(
            name.strip().lower() for name in authors_raw if str(name).strip()
        )
        if not authors:
            raise ValueError("at least one trusted GitCode result author is required")
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / STATE_FILENAME
        self.result_authors = authors
        self.clock = clock
        self.poll_interval = max(0.0, float(poll_interval))
        self._next_tick = 0.0
        self._records: dict[str, dict] = self._load()

    @classmethod
    def from_env(
        cls,
        state_dir: Path | str,
        *,
        zone: str,
        is_test: bool = False,
        local_author: str | None = None,
        gitcode_token: str | None = None,
    ) -> GitCodePRReporter | None:
        if zone != "blue" or is_test:
            return None
        toggle = os.environ.get("LITE_ACTIONS_GITCODE_PR_COMMENTS", "").strip().lower()
        if toggle in {"0", "false", "no", "off"}:
            return None
        gitcode_repos = os.environ.get("LITE_ACTIONS_GITCODE_REPOS", "").strip()
        token = (
            gitcode_token
            if gitcode_token is not None
            else os.environ.get("LITE_ACTIONS_GITCODE_TOKEN", "")
        ).strip()
        if not gitcode_repos or not token:
            return None
        raw_authors = os.environ.get("LITE_ACTIONS_GITCODE_RESULT_AUTHORS", "").strip()
        if raw_authors:
            authors = {x.strip().lower() for x in raw_authors.split(",") if x.strip()}
        else:
            authors = {x.lower() for x in DEFAULT_GITCODE_RESULT_AUTHORS}
        for extra in (
            local_author,
            os.environ.get("LITE_ACTIONS_GITCODE_RESULT_AUTHOR"),
        ):
            if extra and extra.strip():
                authors.add(extra.strip().lower())
        return cls(
            state_dir,
            zone=zone,
            is_test=is_test,
            result_authors=authors,
        )

    def _load(self) -> dict[str, dict]:
        if not self.state_path.exists():
            return {}
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            logging.warning(
                "Ignoring unreadable PR reporter state at %s", self.state_path
            )
            return {}
        if not isinstance(loaded, dict):
            return {}
        return {k: v for k, v in loaded.items() if isinstance(v, dict)}

    def _save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        encoded = json.dumps(
            self._records, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        with tempfile.NamedTemporaryFile(dir=self.state_dir, delete=False) as tmp:
            temp_name = tmp.name
            try:
                tmp.write(encoded)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.chmod(temp_name, PRIVATE_FILE_MODE)
                os.replace(temp_name, self.state_path)
            finally:
                Path(temp_name).unlink(missing_ok=True)

    @staticmethod
    def _entry_key(repo: str, run_id: str, attempt: int, dispatch_id: str) -> str:
        return f"{repo}:{run_id}:{attempt}:{dispatch_id}"

    def _gitcode_client_for(self, client, repo: str):
        if hasattr(client, "for_run"):
            return client.for_run({"_ci_provider": "gitcode", "_ci_repo": repo})
        return client

    def _ensure_start_posted(self, gc_client, entry: dict) -> None:
        if entry.get("start_posted"):
            return
        pr_comments = gc_client.pr_comments(entry["pr_number"])
        if not _has_marker(pr_comments, "start", entry["run_id"], entry["attempt"]):
            body = format_start_comment(
                repo=entry["repo"],
                run_id=entry["run_id"],
                attempt=entry["attempt"],
                suite=entry["suite"],
                sha=entry["sha"],
            )
            gc_client.post_pr_comment(entry["pr_number"], body)
        entry["start_posted"] = True
        self._save()

    def observe_plan(self, client, run: dict, plan: dict) -> None:
        if run.get("_ci_provider") != "gitcode" or not run.get("_ci_pr_number"):
            return
        cases = plan.get("cases") or []
        if not cases:
            return
        repo = str(run.get("_ci_repo") or plan.get("repo") or "").strip()
        pr_number = str(run["_ci_pr_number"]).strip()
        run_id = str(run["id"]).strip()
        attempt = int(run.get("run_attempt", plan.get("attempt", 1)))
        dispatch_id = str(run.get("_ci_dispatch_id") or "").strip()
        sha = str(run.get("_ci_execution_sha") or plan.get("sha") or "").strip()
        if not (repo and pr_number and run_id and sha):
            return
        key = self._entry_key(repo, run_id, attempt, dispatch_id)
        entry = self._records.get(key)
        if entry is None:
            entry = {
                "repo": repo,
                "pr_number": pr_number,
                "run_id": run_id,
                "attempt": attempt,
                "dispatch_id": dispatch_id,
                "sha": sha,
                "suite": infer_suite(cases),
                "cases": [
                    {
                        "case_id": item["case_id"],
                        "test_id": item["test_id"],
                        "worker": item["worker"],
                    }
                    for item in cases
                ],
                "started_at": float(self.clock()),
                "start_posted": False,
                "result_posted": False,
                "workflow_ended_at": None,
                "finished_at": None,
            }
            self._records[key] = entry
            self._save()
        if not entry.get("start_posted"):
            gc_client = self._gitcode_client_for(client, repo)
            self._ensure_start_posted(gc_client, entry)

    def tick(self, client) -> None:
        active_keys = [
            key
            for key, entry in self._records.items()
            if not entry.get("result_posted")
        ]
        now = float(self.clock())
        if not active_keys:
            self._prune(now)
            return
        if now < self._next_tick:
            return
        self._next_tick = now + self.poll_interval

        for key in active_keys:
            entry = self._records.get(key)
            if not entry or entry.get("result_posted"):
                continue
            try:
                gc_client = self._gitcode_client_for(client, entry["repo"])
            except (KeyError, ValueError):
                continue
            try:
                if not entry.get("start_posted"):
                    self._ensure_start_posted(gc_client, entry)
                comments = gc_client.commit_comments(entry["sha"])
                results = collect_results(comments, entry, authors=self.result_authors)
                acked = collect_acked(comments, entry, authors=self.result_authors)
                acked.update(results)

                ready = False
                timed_out = False
                if len(results) == len(entry["cases"]):
                    ready = True
                elif now - float(entry.get("started_at") or now) >= MAX_TRACK_SECONDS:
                    ready = True
                    timed_out = True
                else:
                    wf_status = gc_client.workflow_status(entry["run_id"])
                    if wf_status.get("status") == "completed" or (
                        wf_status.get("run_attempt", entry["attempt"])
                        > entry["attempt"]
                    ):
                        ended_at = entry.get("workflow_ended_at")
                        if ended_at is None:
                            entry["workflow_ended_at"] = now
                            self._save()
                        elif now - float(ended_at) >= WORKFLOW_END_GRACE_SECONDS:
                            ready = True
                            timed_out = len(acked) > len(results)

                if not ready:
                    continue

                pr_comments = gc_client.pr_comments(entry["pr_number"])
                if not _has_marker(
                    pr_comments, "result", entry["run_id"], entry["attempt"]
                ):
                    elapsed = max(0.0, now - float(entry.get("started_at") or now))
                    body = format_result_comment(
                        repo=entry["repo"],
                        run_id=entry["run_id"],
                        attempt=entry["attempt"],
                        suite=entry["suite"],
                        sha=entry["sha"],
                        cases=entry["cases"],
                        results=results,
                        acked=acked,
                        elapsed_seconds=elapsed,
                        timed_out=timed_out,
                    )
                    gc_client.post_pr_comment(entry["pr_number"], body)
                entry["result_posted"] = True
                entry["finished_at"] = now
                self._save()
            except Exception as exc:
                logging.warning(
                    "GitCode PR comment sync deferred for %s (%s: %s)",
                    key,
                    type(exc).__name__,
                    exc,
                )
        self._prune(now)

    def _prune(self, now: float) -> None:
        stale = [
            key
            for key, entry in self._records.items()
            if entry.get("result_posted")
            and now - float(entry.get("finished_at") or entry.get("started_at") or now)
            > RETENTION_SECONDS
        ]
        if stale:
            for key in stale:
                self._records.pop(key, None)
            self._save()
