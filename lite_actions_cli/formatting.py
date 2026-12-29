"""Table and human-readable output formatting aligned to canonical wire contract."""

from __future__ import annotations

import datetime as dt
import json
import time
import unicodedata
from typing import Any, Dict, Optional, Sequence

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

from lite_actions_cli.params import DEFAULT_TIMEOUT_MINUTE, MAX_TIMEOUT_MINUTE


def _resolve_policy_tz(tz_name: Any):
    if isinstance(tz_name, str) and tz_name.upper() in ("UTC", "GMT", "Z"):
        return dt.timezone.utc
    if ZoneInfo is not None:
        for candidate in (tz_name, "Asia/Shanghai"):
            if isinstance(candidate, str) and candidate:
                try:
                    return ZoneInfo(candidate)
                except Exception:
                    pass
    return dt.timezone(dt.timedelta(hours=8))


def _clean(value: Any) -> str:
    if value is None:
        return "-"
    return "".join(
        " " if unicodedata.category(c).startswith("C") else c for c in str(value)
    )


def _width(text: str) -> int:
    return sum(
        0
        if unicodedata.category(c).startswith("M")
        else 2
        if unicodedata.east_asian_width(c) in ("W", "F")
        else 1
        for c in text
    )


def format_plain_table(
    headers: Sequence[str], rows: Sequence[Sequence[str]], *, sep: str = "  "
) -> str:
    sh = [_clean(h) for h in headers]
    sr = [[_clean(c) for c in r] for r in rows]
    widths = [
        max([_width(sh[i]), *(_width(r[i]) for r in sr if i < len(r))])
        for i in range(len(sh))
    ]

    def render(cs):
        return sep.join(
            cs[i]
            if i == len(sh) - 1
            else cs[i] + " " * max(0, widths[i] - _width(cs[i]))
            for i in range(len(sh))
        )

    return "\n".join([render(sh), *(render(r) for r in sr)])


def format_bytes(num_bytes: Optional[int]) -> str:
    if num_bytes is None or num_bytes < 0:
        return "unknown"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return (
                f"{int(round(size))} {unit}"
                if unit in ("B", "KB") or size >= 100
                else f"{size:.1f} {unit}"
            )
        size /= 1024.0


def _fmt_nodes(nodes: Any) -> str:
    items = [
        _clean(n.get("host_id")) if isinstance(n, dict) else _clean(n)
        for n in (nodes or [])
        if n is not None
    ]
    return ",".join(x for x in items if x and x != "-") or "-"


def _fmt_shape(t: Dict[str, Any]) -> str:
    if t.get("shape"):
        return _clean(t["shape"])
    return (
        f"{t['nnodes']}x{t['ngpus_per_node']}"
        if t.get("nnodes") is not None and t.get("ngpus_per_node") is not None
        else "-"
    )


def format_task_list(tasks: Sequence[Dict[str, Any]], *, mine: bool = False) -> str:
    if not tasks:
        return "暂无任务。"
    if mine:
        headers = ["TASK_ID", "NAME", "STATE", "NODES", "VERSION", "RESULT_DIR"]
        rows = [
            [
                t.get("task_id"),
                t.get("task_name"),
                t.get("status"),
                _fmt_nodes(t.get("allocated_nodes")),
                t.get("version_id"),
                t.get("result_dir"),
            ]
            for t in tasks
        ]
    else:
        headers = [
            "TASK_ID",
            "USER",
            "NAME",
            "SHAPE",
            "STATE",
            "QUEUE",
            "NODES",
            "RESULT",
        ]
        rows = [
            [
                t.get("task_id"),
                t.get("user_id"),
                t.get("task_name"),
                _fmt_shape(t),
                t.get("status"),
                "-" if t.get("queue_pos") in (None, "", 0) else str(t["queue_pos"]),
                _fmt_nodes(t.get("allocated_nodes")),
                t.get("result_dir"),
            ]
            for t in tasks
        ]
    return format_plain_table(headers, rows)


def _fmt_timeout(task: Dict[str, Any]) -> Any:
    admin = task.get("admin_timeout_minute")
    if type(admin) is int and admin > 0:
        by = task.get("admin_timeout_by")
        suffix = f"管理员锁定，by {by}" if by else "管理员锁定"
        return f"{admin}（{suffix}）"
    return task.get("timeout_minute")


def format_task_show(task: Dict[str, Any]) -> str:
    keys = (
        ("TASK_ID", task.get("task_id")),
        ("VERSION_ID", task.get("version_id")),
        ("NAME", task.get("task_name")),
        ("USER", task.get("user_id")),
        ("POOL", task.get("pool")),
        ("STATE", task.get("status")),
        ("SHAPE", _fmt_shape(task)),
        ("TIMEOUT_MIN", _fmt_timeout(task)),
        ("QUEUE_POS", task.get("queue_pos") or "-"),
        ("IMAGE", task.get("image_ref")),
        ("IMAGE_DIGEST", task.get("image_digest")),
        ("REPO", task.get("gitea_repo")),
        ("GIT_REF", task.get("git_ref")),
        ("GIT_COMMIT", task.get("git_commit")),
        ("NODES", _fmt_nodes(task.get("allocated_nodes"))),
        ("RESULT_DIR", task.get("result_dir")),
        ("EXIT_CODES", task.get("exit_codes")),
        ("STAGE_TIMINGS", task.get("stage_timings")),
        ("CREATED_AT", task.get("created_at")),
        ("STARTED_AT", task.get("started_at")),
        ("FINISHED_AT", task.get("finished_at")),
    )
    pairs = [(k, v) for k, v in keys if v not in (None, "", {})]
    w = max((len(k) for k, _ in pairs), default=8)
    lines = [f"{k:<{w}}  {_clean(v)}" for k, v in pairs]
    for label, field in (("NODE_CMDS", "commands"), ("ENV", "env")):
        if task.get(field):
            lines += [
                "",
                f"{label}:",
                json.dumps(task[field], indent=2, ensure_ascii=False, sort_keys=True),
            ]
    return "\n".join(lines)


def _format_pool_timeout_line(
    policy: Any, *, now_sec: Optional[float] = None
) -> Optional[str]:
    if not isinstance(policy, dict):
        return None
    day_min, night_min = policy.get("day_timeout_min"), policy.get("night_timeout_min")
    start_h, end_h = policy.get("night_start_hour"), policy.get("night_end_hour")
    if any(type(v) is not int for v in (day_min, night_min, start_h, end_h)) or not (
        1 <= day_min <= MAX_TIMEOUT_MINUTE
        and 1 <= night_min <= MAX_TIMEOUT_MINUTE
        and 0 <= start_h <= 23
        and 0 <= end_h <= 23
    ):
        return None
    if start_h == end_h:
        eff_min = day_min
        rule = f"忙 {day_min}m（全周）"
    else:
        ts = time.time() if now_sec is None else now_sec
        current = dt.datetime.fromtimestamp(
            ts, _resolve_policy_tz(policy.get("timezone"))
        )
        if current.weekday() == 6:
            is_idle = True
        elif start_h < end_h:
            is_idle = start_h <= current.hour < end_h
        else:
            is_idle = current.hour >= start_h or current.hour < end_h
        eff_min = night_min if is_idle else day_min
        rule = f"忙 {day_min}m / 闲 {start_h:02d}:00-{end_h:02d}:00及周日 {night_min}m"
    eff_def = min(DEFAULT_TIMEOUT_MINUTE, eff_min)
    return f"TIMEOUT: 默认 {eff_def}m / 当前上限 {eff_min}m（{rule}，按调度时间生效）"


def format_devices(
    result: Dict[str, Any],
    *,
    default_pool: Optional[str] = None,
    now_sec: Optional[float] = None,
) -> str:
    pool_objs = [
        p
        for p in (result.get("pools") or [])
        if isinstance(p, dict) and p.get("pool_name")
    ]
    pools = [p["pool_name"] for p in pool_objs]
    header = (
        f"POOL: {_clean(pools[0])}"
        if len(pools) == 1
        else (
            f"POOLS: {', '.join(_clean(p) for p in pools)}"
            if pools
            else (f"POOL: {_clean(default_pool)}" if default_pool else None)
        )
    )
    tline = (
        _format_pool_timeout_line(pool_objs[0].get("qrun_policy"), now_sec=now_sec)
        if len(pool_objs) == 1
        else None
    )
    head = "\n".join(x for x in (header, tline) if x)
    nodes = [n for n in (result.get("nodes") or []) if isinstance(n, dict)]
    if not nodes:
        return f"{head}\n暂无节点信息。" if head else "暂无节点信息。"
    rows = [
        [
            n.get("host_id"),
            n.get("mode"),
            n.get("status") or "online",
            f"{n['gpus_used']}/{n['gpus_total']}"
            if n.get("gpus_used") is not None and n.get("gpus_total") is not None
            else "-",
            ",".join(_clean(t) for t in (n.get("tasks") or [])) or "-",
        ]
        for n in nodes
    ]
    table = format_plain_table(["NODE", "MODE", "STATE", "GPUS", "TASKS"], rows)
    return f"{head}\n{table}" if head else table


def format_doctor(checks: Sequence[Dict[str, Any]]) -> str:
    if not checks:
        return "没有执行任何检查项。"
    rows = [
        [
            f"[{str(c.get('status', 'UNKNOWN')).upper()}]",
            c.get("name"),
            c.get("detail") or "",
        ]
        for c in checks
    ]
    return format_plain_table(["STATUS", "CHECK", "DETAIL"], rows)
