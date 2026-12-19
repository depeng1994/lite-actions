#!/usr/bin/env python3
"""lite-actions: Unified CLI for A5 400G cluster task submission & queuing (M2-11..15)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from lite_actions_cli.formatting import (
    format_bytes,
    format_devices,
    format_doctor,
    format_task_list,
    format_task_show,
)
from lite_actions_cli.git_snapshot import (
    GitSnapshotError,
    collect_repos_to_push,
    freeze_git_snapshot,
    get_current_username,
    get_gitea_token_path,
    load_gitea_token,
    push_git_snapshot,
)
from lite_actions_cli.params import (
    DEFAULT_NGPUS_PER_NODE,
    DEFAULT_NNODES,
    DEFAULT_POOL,
    DEFAULT_TIMEOUT_MINUTE,
    ValidationError,
    canonicalize_submit_params,
    compute_version_id,
    generate_task_id,
    validate_list_limit,
    validate_list_status,
    validate_pool,
    validate_pool_filter,
    validate_task_id,
    validate_task_name,
)

DEFAULT_AGENT_SOCKET = "/run/lite-actions/agent.sock"
LOGS_POLL_INTERVAL_SEC = 0.5


class AgentError(RuntimeError):
    """Raised when the host lite-actions-agent returns an error or is unreachable."""


def _positive_int(val: str) -> int:
    n = int(val)
    if n < 1:
        raise argparse.ArgumentTypeError(f"必须为正整数，收到: {val}")
    return n


def resolve_socket_path() -> str:
    return os.environ.get("LITE_ACTIONS_AGENT_SOCK") or DEFAULT_AGENT_SOCKET


def agent_rpc(
    action: str,
    payload: Optional[Dict[str, Any]] = None,
    *,
    socket_path: str,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    encoded = (
        json.dumps({"action": action, **(payload or {})}, ensure_ascii=False).encode(
            "utf-8"
        )
        + b"\n"
    )
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(socket_path)
            conn.sendall(encoded)
            buf = bytearray()
            while not buf.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    if buf:
                        break
                    raise AgentError("lite-actions-agent disconnected before replying")
                buf.extend(chunk)
    except FileNotFoundError as exc:
        raise AgentError(
            f"无法连接 lite-actions-agent（{socket_path} 不存在）；请确认在个人 a-docker 容器内运行，或执行 `lite-actions doctor` 排查"
        ) from exc
    except OSError as exc:
        raise AgentError(
            f"连接 lite-actions-agent（{socket_path}）失败: {exc}"
        ) from exc

    try:
        resp = json.loads(bytes(buf).split(b"\n", 1)[0].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AgentError(f"lite-actions-agent 返回了无效 JSON: {exc}") from exc
    if not isinstance(resp, dict) or "ok" not in resp:
        raise AgentError("lite-actions-agent 返回了格式错误的响应")
    if not resp["ok"]:
        code, msg = resp.get("error"), resp.get("message")
        raise AgentError(
            f"{code}: {msg}"
            if code and msg and str(code) != str(msg)
            else str(msg or code or "unknown agent error")
        )
    return {k: v for k, v in resp.items() if k != "ok"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lite-actions",
        description="lite-actions: A5 400G 集群统一任务提交与排队。",
    )
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument(
        "--json", action="store_true", dest="as_json", help="以 JSON 格式输出"
    )
    sub = parser.add_subparsers(
        dest="command",
        required=True,
        metavar="{login,submit,list,show,logs,cancel,resubmit,devices,doctor}",
    )

    sub.add_parser(
        "login", parents=[json_parent], help="开通个人 Gitea 账号并保存 token"
    )
    p_sub = sub.add_parser(
        "submit", parents=[json_parent], help="冻结当前容器与代码，提交单机或多机任务"
    )
    p_sub.add_argument("--task-name", required=True, metavar="NAME", help="任务名")
    p_sub.add_argument(
        "--repo-path",
        default=".",
        metavar="PATH",
        help="git 仓库根目录（默认当前目录）",
    )
    p_sub.add_argument(
        "--timeout-minute",
        type=_positive_int,
        default=None,
        metavar="N",
        help=f"超时分钟（默认 {DEFAULT_TIMEOUT_MINUTE}）",
    )
    p_sub.add_argument(
        "--nnodes",
        type=_positive_int,
        default=DEFAULT_NNODES,
        metavar="N",
        help=f"节点数（默认 {DEFAULT_NNODES}）",
    )
    p_sub.add_argument(
        "--ngpus-per-node",
        type=_positive_int,
        default=DEFAULT_NGPUS_PER_NODE,
        metavar="M",
        help=f"每节点卡数（默认 {DEFAULT_NGPUS_PER_NODE}）",
    )
    p_sub.add_argument(
        "--cmd", default=None, metavar="CMD", help="所有节点执行同一条命令"
    )
    p_sub.add_argument(
        "--node-cmd",
        action="append",
        default=[],
        metavar="RANK=CMD",
        help="按节点序号指定命令，与 --cmd 二选一",
    )
    p_sub.add_argument(
        "--env", action="append", default=[], metavar="KEY=VAL", help="全局环境变量"
    )
    p_sub.add_argument(
        "--node-env",
        action="append",
        default=[],
        metavar="RANK:KEY=VAL",
        help="节点专属环境变量（覆盖 --env）",
    )
    p_sub.add_argument(
        "--image",
        default=None,
        metavar="REF@sha256:DIGEST",
        help="直接使用已推送镜像，跳过 docker commit",
    )
    p_sub.add_argument(
        "--pool",
        default=DEFAULT_POOL,
        metavar="POOL",
        help=f"目标资源池（默认 {DEFAULT_POOL}）",
    )

    p_list = sub.add_parser(
        "list", parents=[json_parent], help="查看任务队列；--mine 只看自己的"
    )
    p_list.add_argument("--mine", action="store_true", help="只看自己的任务")
    p_list.add_argument("--pool", default=None, metavar="POOL", help="按资源池过滤")
    p_list.add_argument(
        "--status",
        default=None,
        metavar="STATUS",
        help="按状态过滤（active|finished|all|queued|...）",
    )
    p_list.add_argument(
        "--limit", type=_positive_int, default=None, metavar="N", help="最多返回条数"
    )

    sub.add_parser(
        "show", parents=[json_parent], help="查看任务详情、退出码与产物目录"
    ).add_argument("task_id", metavar="TASK_ID")
    p_logs = sub.add_parser(
        "logs", help="查看或跟随任务日志；-f 跟随，--node RANK 指定节点"
    )
    p_logs.add_argument("task_id", metavar="TASK_ID")
    p_logs.add_argument("-f", "--follow", action="store_true", help="持续跟随实时日志")
    p_logs.add_argument(
        "--node", type=int, default=0, metavar="RANK", help="节点序号（默认 0）"
    )
    p_logs.add_argument(
        "--tail", type=int, default=None, metavar="N", help="显示最后 N 行"
    )

    p_cancel = sub.add_parser(
        "cancel", parents=[json_parent], help="取消自己的排队中或运行中任务"
    )
    p_cancel.add_argument("task_id", metavar="TASK_ID")
    p_cancel.add_argument("--reason", default=None, metavar="REASON")

    p_resub = sub.add_parser(
        "resubmit", parents=[json_parent], help="按版本 ID 或任务 ID 原样重跑"
    )
    p_resub.add_argument("target", metavar="VERSION_ID|TASK_ID")
    p_resub.add_argument("--task-name", default=None, metavar="NAME")
    p_resub.add_argument("--pool", default=None, metavar="POOL")

    sub.add_parser(
        "devices", parents=[json_parent], help="查看池内节点、卡占用与调度模式"
    ).add_argument("--pool", default=DEFAULT_POOL, metavar="POOL")
    sub.add_parser(
        "doctor",
        parents=[json_parent],
        help="检查 socket、凭据、Registry、Gitea 与 Control Center 连通性",
    )
    return parser


def _emit_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _cmd_login(args: argparse.Namespace, sock: str) -> int:
    res = agent_rpc("login", socket_path=sock)
    if args.as_json:
        _emit_json(res)
        return 0
    status_str = "已创建账号并保存 token" if res.get("created") else "已更新个人 token"
    print(
        f"Gitea 登录完成（用户: {res['user_id']}, 服务: {res['gitea_url']}）: {status_str} -> {res['token_path']}"
    )
    return 0


def _cmd_submit(args: argparse.Namespace, sock: str) -> int:
    params = canonicalize_submit_params(
        task_name=args.task_name,
        timeout_minute=args.timeout_minute,
        nnodes=args.nnodes,
        ngpus_per_node=args.ngpus_per_node,
        cmd=args.cmd,
        node_cmds=args.node_cmd,
        envs=args.env,
        node_envs=args.node_env,
        image=args.image,
        pool=args.pool,
    )
    username = get_current_username()
    gitea_token, tok_warn = load_gitea_token()
    warnings: List[str] = []
    if tok_warn:
        warnings.append(tok_warn)
        if not args.as_json:
            print(f"警告: {tok_warn}", file=sys.stderr)
    snapshot = freeze_git_snapshot(args.repo_path, username)
    task_id = generate_task_id(username)
    git_ref = f"refs/runs/{task_id}"

    t0 = time.monotonic()
    if params.image and params.image_digest:
        image_ref, image_digest = params.image, params.image_digest
        if not args.as_json:
            print(f"[1/4] 使用指定镜像 {image_ref}\n[2/4] 跳过 docker commit / push")
    else:
        cres = agent_rpc(
            "commit_and_push",
            {
                "repo": snapshot.repo_name,
                "task_id": task_id,
                "task_name": params.task_name,
            },
            socket_path=sock,
            timeout=600.0,
        )
        image_ref, image_digest = (
            str(cres.get("image_ref") or ""),
            str(cres.get("image_digest") or ""),
        )
        if not image_ref or not image_digest:
            raise AgentError(
                "lite-actions-agent commit_and_push 响应缺少 image_ref 或 image_digest"
            )
        if "@sha256:" not in image_ref:
            image_ref = f"{image_ref}@{image_digest}"
        for w in cres.get("warnings") or []:
            warnings.append(str(w))
            if not args.as_json:
                print(f"警告: {w}", file=sys.stderr)
        if not args.as_json:
            cname = cres.get("container_name") or "current-container"
            short_d = (
                f"{image_digest[:15]}…" if len(image_digest) > 15 else image_digest
            )
            print(
                f"[1/4] docker commit {cname} -> {short_d}  (容器可写层 {format_bytes(cres.get('writable_bytes'))})\n[2/4] docker push {image_ref} …"
            )
    t_img_ms = int((time.monotonic() - t0) * 1000)

    t1 = time.monotonic()
    for repo_name in collect_repos_to_push(snapshot):
        agent_rpc("ensure_repo", {"repo": repo_name}, socket_path=sock)
    repo_slug = push_git_snapshot(snapshot, task_id, username, gitea_token)
    t_git_ms, t_sub_ms = (
        int((time.monotonic() - t1) * 1000),
        int((time.monotonic() - t0) * 1000),
    )
    if not args.as_json:
        print(
            f"[3/4] git push gitea {repo_slug} {git_ref} -> {snapshot.commit_sha[:8]}"
        )

    vid = compute_version_id(image_digest, snapshot.commit_sha, params)
    submit_payload = {
        "task_id": task_id,
        "version_id": vid,
        "task_name": params.task_name,
        "pool": params.pool,
        "nnodes": params.nnodes,
        "ngpus_per_node": params.ngpus_per_node,
        "timeout_minute": params.timeout_minute,
        "image_ref": image_ref,
        "image_digest": image_digest,
        "gitea_repo": repo_slug,
        "git_ref": git_ref,
        "git_commit": snapshot.commit_sha,
        "commands": {str(r): params.node_cmds[r] for r in range(params.nnodes)},
        "env": params.to_wire_env(),
        "stage_timings": {
            "submit_ms": t_sub_ms,
            "image_commit_push_ms": t_img_ms,
            "git_snapshot_push_ms": t_git_ms,
        },
    }
    task = agent_rpc("submit", {"payload": submit_payload}, socket_path=sock)["task"]
    final_tid, final_vid, qpos = (
        task.get("task_id") or task_id,
        task.get("version_id") or vid,
        task.get("queue_pos"),
    )
    eff_to = task.get("timeout_minute")
    if type(eff_to) is int and 0 < eff_to < params.timeout_minute:
        clamp_msg = f"请求超时 {params.timeout_minute}m 超过目标池当前生效上限，已按 {eff_to}m 提交"
        warnings.append(clamp_msg)
        if not args.as_json:
            print(f"提示: {clamp_msg}", file=sys.stderr)
    if args.as_json:
        _emit_json(
            {
                "task_id": final_tid,
                "version_id": final_vid,
                "image_ref": image_ref,
                "image_digest": image_digest,
                "gitea_repo": repo_slug,
                "git_ref": git_ref,
                "git_commit": snapshot.commit_sha,
                **task,
                **({"warnings": warnings} if warnings else {}),
            }
        )
        return 0
    print(
        f"[4/4] 已提交 task_id={final_tid}  version_id={final_vid}{f'  队列位置 {qpos}' if qpos is not None else ''}"
    )
    try:
        recent = agent_rpc("list", {"limit": 4}, socket_path=sock)
        preview = "\n".join(
            format_task_list(recent.get("tasks") or []).splitlines()[:5]
        )
        if preview:
            print(preview)
    except AgentError:
        pass
    return 0


def _cmd_list(args: argparse.Namespace, sock: str) -> int:
    pool = validate_pool_filter(args.pool) if args.pool is not None else None
    status = validate_list_status(args.status) if args.status is not None else None
    limit = validate_list_limit(args.limit) if args.limit is not None else None
    payload = {"mine": bool(args.mine), "pool": pool, "status": status, "limit": limit}
    res = agent_rpc("list", payload, socket_path=sock)
    if args.as_json:
        _emit_json(res)
        return 0
    print(format_task_list(res.get("tasks") or [], mine=args.mine))
    return 0


def _cmd_show(args: argparse.Namespace, sock: str) -> int:
    task_id = validate_task_id(args.task_id)
    task = agent_rpc("show", {"task_id": task_id}, socket_path=sock)["task"]
    if args.as_json:
        _emit_json(task)
        return 0
    print(format_task_show(task))
    return 0


def _dedup_tail_lines(seen_tail: List[str], incoming: List[str]) -> List[str]:
    """Return only newly appended suffix lines when polling a rolling tail window (e.g. CC last_20_lines)."""
    if not incoming:
        return []
    if not seen_tail:
        return list(incoming)
    max_ov = min(len(seen_tail), len(incoming))
    for k in range(max_ov, 0, -1):
        if seen_tail[-k:] == incoming[:k]:
            return incoming[k:]
    return list(incoming)


def _cmd_logs(args: argparse.Namespace, sock: str) -> int:
    validate_task_id(args.task_id)
    if args.node < 0 or (args.tail is not None and args.tail < 0):
        raise ValidationError("--node 和 --tail 必须为非负整数")
    offset, first = 0, True
    seen_tail: List[str] = []
    printed_any = False
    try:
        while True:
            req = {
                "task_id": args.task_id,
                "rank": args.node,
                "offset": offset,
                **({"tail": args.tail} if first and args.tail is not None else {}),
                **({"follow": True} if args.follow else {}),
            }
            first = False
            res = agent_rpc("logs", req, socket_path=sock)
            raw_lines = [str(x).rstrip("\r\n") for x in (res.get("lines") or [])]

            # If task is done and full log exists on shared mount, read it directly (normalizing legacy /node<rank> suffix).
            shared_log = None
            if res.get("done") and res.get("result_dir"):
                rdir = Path(res["result_dir"])
                base_dir = (
                    rdir.parent
                    if rdir.name.startswith("node") and rdir.name[4:].isdigit()
                    else rdir
                )
                shared_log = base_dir / f"node{args.node}" / "run.log"
            if shared_log and shared_log.is_file():
                content_lines = shared_log.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                if args.follow and printed_any:
                    content_lines = _dedup_tail_lines(seen_tail, content_lines)
                elif args.tail is not None:
                    content_lines = content_lines[-args.tail :] if args.tail > 0 else []
                if content_lines:
                    print("\n".join(content_lines))
                break

            new_off = res.get("offset")
            if isinstance(new_off, int) and new_off > offset:
                to_print = raw_lines
                offset = new_off
                if raw_lines:
                    seen_tail = (seen_tail + raw_lines)[-200:]
            else:
                to_print = _dedup_tail_lines(seen_tail, raw_lines)
                if raw_lines:
                    seen_tail = raw_lines[-200:]
            if to_print:
                print("\n".join(to_print), flush=True)
                printed_any = True
            if not args.follow or res.get("done"):
                break
            time.sleep(LOGS_POLL_INTERVAL_SEC)
    except KeyboardInterrupt:
        return 130
    return 0


def _cmd_cancel(args: argparse.Namespace, sock: str) -> int:
    task_id = validate_task_id(args.task_id)
    task = agent_rpc(
        "cancel",
        {"task_id": task_id, **({"reason": args.reason} if args.reason else {})},
        socket_path=sock,
    )["task"]
    if args.as_json:
        _emit_json(task)
        return 0
    print(
        f"任务 {args.task_id} 已请求取消 -> 状态: {task.get('status') or 'cancelled'}"
    )
    return 0


def _cmd_resubmit(args: argparse.Namespace, sock: str) -> int:
    target = validate_task_id(args.target, flag="target")
    task_name = (
        validate_task_name(args.task_name) if args.task_name is not None else None
    )
    pool = validate_pool(args.pool) if args.pool is not None else None
    payload = {
        "target": target,
        **({"task_name": task_name} if task_name else {}),
        **({"pool": pool} if pool else {}),
    }
    res = agent_rpc("resubmit", payload, socket_path=sock)
    task = res["task"]
    if args.as_json:
        _emit_json(
            {
                **task,
                **(
                    {"source_task_id": res["source_task_id"]}
                    if res.get("source_task_id")
                    else {}
                ),
            }
        )
        return 0
    qpos = task.get("queue_pos")
    print(
        f"已原样重跑 {args.target} -> task_id={task.get('task_id') or '-'}  version_id={task.get('version_id') or args.target}{f'  队列位置 {qpos}' if qpos is not None else ''}"
    )
    return 0


def _cmd_devices(args: argparse.Namespace, sock: str) -> int:
    pool = validate_pool_filter(args.pool) if args.pool else ""
    res = agent_rpc("devices", {"pool": pool} if pool else {}, socket_path=sock)
    if args.as_json:
        _emit_json(res)
        return 0
    print(format_devices(res, default_pool=pool))
    return 0


def _cmd_doctor(args: argparse.Namespace, sock: str) -> int:
    tok = get_gitea_token_path()
    tok_mode = stat.S_IMODE(tok.stat().st_mode) if tok.is_file() else None
    git_bin = shutil.which("git")
    checks: List[Dict[str, str]] = [
        {
            "name": "gitea_token",
            "status": "fail"
            if tok_mode is None
            else ("warn" if tok_mode & 0o077 else "ok"),
            "detail": f"未找到 {tok}，请执行 `lite-actions login`"
            if tok_mode is None
            else f"{tok} ({oct(tok_mode)})",
        },
        {
            "name": "git",
            "status": "ok" if git_bin else "fail",
            "detail": git_bin or "未安装 git",
        },
    ]
    try:
        checks.extend(
            {
                "name": str(i.get("name", "agent")),
                "status": str(i.get("status", "ok")).lower(),
                "detail": str(i.get("detail", "")),
            }
            for i in (agent_rpc("doctor", socket_path=sock).get("checks") or [])
            if isinstance(i, dict)
        )
    except AgentError as exc:
        checks.append({"name": "agent_rpc", "status": "fail", "detail": str(exc)})
    failed = any(c["status"] == "fail" for c in checks)
    _emit_json({"ok": not failed, "checks": checks}) if args.as_json else print(
        format_doctor(checks)
    )
    return 1 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    sock = resolve_socket_path()
    handlers = {
        "login": _cmd_login,
        "submit": _cmd_submit,
        "list": _cmd_list,
        "show": _cmd_show,
        "logs": _cmd_logs,
        "cancel": _cmd_cancel,
        "resubmit": _cmd_resubmit,
        "devices": _cmd_devices,
        "doctor": _cmd_doctor,
    }
    try:
        return handlers[args.command](args, sock)
    except (ValidationError, GitSnapshotError, AgentError, OSError, ValueError) as exc:
        _emit_json({"ok": False, "error": str(exc)}) if getattr(
            args, "as_json", False
        ) else print(f"lite-actions: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
