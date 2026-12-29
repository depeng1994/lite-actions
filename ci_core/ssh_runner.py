"""One trusted SSH execution engine for A3/A5, 1..N nodes.

Only trusted local JSON selects the entrypoint. Training and validation live in
model repository at the exact GitHub SHA. No GitHub credential reaches nodes.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import gzip
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from ci_core.config import (
    DEFAULT_STAGE_RETENTION_DAYS,
    DEFAULT_STAGE_ROOT,
    execution_pools,
    node_scheduling_mode,
    remote_lease_dir,
    resolve_stage_root,
    validate_stage_root,
)
from ci_core.contract import (
    CLI_IMAGE_REF,
    CLI_MAX_TIMEOUT_MINUTES,
    PRELAUNCH_BUSY_EXIT,
    RANK_DISPATCH_MARKER,
)
from ci_core.contract import REPO as MODEL_REPO
from ci_core.contract import digest as canonical_digest
from ci_core.logs import sanitized_lines
from ci_core.registry import SELECTOR
from ci_core.scheduler import validate_allocation

ROOT = Path(__file__).resolve().parents[1]

REPO = f"https://github.com/{MODEL_REPO}.git"
VLLM = MODEL_REPO == "cann-framework/vllm-ascend"
DEST_ROOT = DEFAULT_STAGE_ROOT
GITCODE_SSH_KEY = "/root/.ssh/id_ed25519_gitcode"


def _gitcode_ssh_env(env: dict[str, str]) -> dict[str, str] | None:
    key = Path(env.get("LITE_ACTIONS_GITCODE_SSH_KEY") or GITCODE_SSH_KEY).expanduser()
    try:
        if not key.is_file():
            return None
    except OSError:
        return None
    command = (
        f"ssh -i {shlex.quote(str(key))} -o IdentitiesOnly=yes -o BatchMode=yes "
        "-o ConnectTimeout=30 -o StrictHostKeyChecking=accept-new"
    )
    return {**env, "GIT_SSH_COMMAND": command}


class StageDiskLow(Exception):
    """Execution node stage_root free space remains below watermark after pruning."""


def check_stage_disk(
    host: str,
    stage_root: str,
    min_free_gb: int,
    retention_days: int = DEFAULT_STAGE_RETENTION_DAYS,
) -> None:
    checked_root = validate_stage_root(stage_root, "stage_root")
    if min_free_gb <= 0:
        return
    min_bytes = min_free_gb * 1024 * 1024 * 1024
    days = max(1, int(retention_days))
    cmd = (
        f"mkdir -p -- {q(checked_root)} && "
        f"avail=$(df -B1 --output=avail {q(checked_root)} | tail -n 1 | tr -d ' ') && "
        f'if [ "$avail" -lt {min_bytes} ]; then '
        f"cd {q(checked_root)} && for d in */; do "
        '[ -d "$d" ] || continue; '
        f'[ -n "$(find "$d" -mtime -{days} -print -quit 2>/dev/null)" ] || rm -rf -- "$d"; '
        "done; "
        f"[ -d .archive-cache ] && find .archive-cache -maxdepth 1 \\( -type f -o -type l \\) -mtime +{days} -delete 2>/dev/null || true; "
        f"avail=$(df -B1 --output=avail {q(checked_root)} | tail -n 1 | tr -d ' '); "
        "fi && printf '%s\\n' \"$avail\""
    )
    res = ssh(host, cmd, timeout=60)
    lines = res.stdout.strip().splitlines()
    raw = lines[-1] if lines else ""
    if not raw.isdigit():
        raise RuntimeError(f"failed to query free space on {host}:{checked_root}")
    avail = int(raw)
    if avail < min_bytes:
        raise StageDiskLow(
            f"STAGE_DISK_LOW host={host} stage_root={checked_root} "
            f"avail_bytes={avail} min_free_gb={min_free_gb}"
        )


SHA = re.compile(r"[0-9a-f]{40}\Z")
STAMP = re.compile(r"[0-9A-Za-z_-]+\Z")
LEASE_ID = re.compile(r"[0-9A-Za-z_-]{1,64}\Z")


def stage_root_for(pool: dict | None, node: dict | None = None) -> str:
    return resolve_stage_root(pool, node, fallback=DEST_ROOT)


def q(value: object) -> str:
    return shlex.quote(str(value))


TOOLKIT_SETUP_MISSING = "ASCEND_SET_ENV_PATH_MISSING"


def toolkit_setup(path: str) -> str:
    """Shell prefix that loads the CANN setup quietly; a missing one is named before it exits."""
    return (
        f"test -r {q(path)} || {{ echo {q(TOOLKIT_SETUP_MISSING + ':')} {q(path)}; exit 1; }} && "
        f"source {q(path)} >/dev/null 2>&1 && "
    )


def pythonpath_export(node: dict) -> str:
    dependency = q(node["pythonpath"]) + ":" if node.get("pythonpath") else ""
    return f'export PYTHONPATH="$PWD":{dependency}"${{PYTHONPATH:-}}" && '


def ssh(
    host: str,
    command: str,
    *,
    timeout: int = 90,
    check: bool = True,
    multiplex: bool = True,
) -> subprocess.CompletedProcess:
    from ci_core.transport import no_multiplex, run

    if not multiplex:
        with no_multiplex():
            return run(host, command, timeout=timeout, check=check)
    return run(host, command, timeout=timeout, check=check)


AGENT_BIN = "lite-actions-agent"
AGENT_ACTIONS = frozenset(
    {"prewarm", "prepare", "run", "finalize", "cancel", "ensure-ci-image"}
)
_PREWARM_UNSUPPORTED_HOSTS: set[str] = set()
_PREWARM_UNSUPPORTED_LOCK = threading.Lock()
_CI_REPO_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z")
_NO_FAILOVER_IMG = frozenset(
    "E_INVALID_PARAM E_UNSAFE_PATH E_UNDECLARED_BUILD_FILE "
    "E_IMAGE_BUILD_FAILED E_REGISTRY_AUTH_FAILED".split()
)


def logical_repo_key(repo: str, *, plan_image: dict | None = None) -> str:
    raw = (plan_image or {}).get("repo_key")
    if isinstance(raw, str):
        key = raw.strip()
    else:
        tail = str(repo or "").strip().rsplit("/", 1)[-1].lower()
        key = re.sub(r"[^a-z0-9._-]+", "-", tail).strip("._-")[:64]
    if not key or not _CI_REPO_KEY_RE.fullmatch(key):
        raise ValueError(f"invalid CI logical repo key: {key or repo!r}")
    return key


def agent_command(action: str, payload: dict) -> str:
    if action not in AGENT_ACTIONS:
        raise ValueError("unsupported lite-actions-agent action")
    encoded = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return f"{AGENT_BIN} {action} --payload {q(encoded)}"


def parse_agent_json(output: str) -> dict:
    for line in reversed((output or "").splitlines()):
        text = line.strip()
        if not text.startswith("{") or not text.endswith("}"):
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _agent_error_detail(rc: int, stdout: str, stderr: str) -> str:
    data = parse_agent_json(stdout)
    if isinstance(data.get("error"), str) and data["error"].strip():
        code, msg = data["error"].strip(), data.get("message")
        return (
            f"{code}: {msg.strip()}"[:240]
            if isinstance(msg, str) and msg.strip()
            else code[:200]
        )
    lines = [
        line.strip()
        for line in sanitized_lines([(stderr or "") + "\n" + (stdout or "")])
        if line.strip()
    ]
    detail = lines[-1][:200] if lines else ""
    return f"exit={rc} {detail}".rstrip()


def agent_invoke(
    node: dict, action: str, payload: dict, *, timeout: int = 120, execute=None
) -> tuple[int, dict, str, str]:
    cmd = agent_command(action, payload)
    runner = execute if execute is not None else ssh
    try:
        proc = runner(node["ssh"], cmd, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, {}, "", f"agent {action} timed out after {timeout}s"
    except (OSError, RuntimeError) as exc:
        return 125, {}, "", f"{type(exc).__name__}: {exc}"
    rc = getattr(proc, "returncode", 1)
    out = getattr(proc, "stdout", "") or ""
    err = getattr(proc, "stderr", "") or ""
    return rc, parse_agent_json(out), out, err


def agent_prewarm(
    node: dict, image_ref: str, *, timeout: int = 180, execute=None
) -> bool:
    """Best-effort off-card image prewarm on a candidate host; degrades silently on older agents."""
    host = node["ssh"]
    with _PREWARM_UNSUPPORTED_LOCK:
        if host in _PREWARM_UNSUPPORTED_HOSTS:
            return False
    rc, data, out, err = agent_invoke(
        node, "prewarm", {"image_ref": image_ref}, timeout=timeout, execute=execute
    )
    if rc == 0 and data.get("ok") is True:
        return True
    combined = f"{out}\n{err}".lower()
    if "invalid choice" in combined or "unrecognized arguments" in combined:
        with _PREWARM_UNSUPPORTED_LOCK:
            _PREWARM_UNSUPPORTED_HOSTS.add(host)
    return False


def _norm_rel(raw: str) -> str:
    parts = raw.replace("\\", "/").lstrip("/").split("/")
    return "/".join(p for p in parts if p and p != ".")


def _build_ci_image_context_archive(
    archive: Path,
    dockerfile: str,
    deps: list[str],
    payload_bytes: bytes | None = None,
    *,
    context: str = ".",
) -> bytes:
    """Build a minimal deterministic tar.gz (`src/...` + optional `payload.json`)."""
    buf = io.BytesIO()
    with tarfile.open(archive, "r:*") as src:
        members = src.getmembers()
        ctx = _norm_rel(context)
        if (
            str(context).startswith("/")
            or "\\" in str(context)
            or ".." in ctx.split("/")
        ):
            raise ValueError(f"E_INVALID_PARAM invalid build context: {context!r}")
        if ctx and not any(
            (r == ctx and m.isdir()) or r.startswith(ctx + "/")
            for m in members
            if (r := _norm_rel(m.name))
        ):
            raise ValueError(f"E_INVALID_PARAM missing build context dir: {ctx!r}")
        by_path = {
            r: m
            for m in members
            if not m.isdir()
            and (r := _norm_rel(m.name))
            and not ({"..", ".git"} & set(r.split("/")))
        }
        selected, queue, seen = {}, deque(), set()

        def _add(p: str, err: str) -> None:
            hits = (
                [p]
                if p in by_path
                else [c for c in sorted(by_path) if c.startswith(p + "/")]
            )
            if not hits:
                raise ValueError(err)
            for h in hits:
                if h not in seen:
                    seen.add(h)
                    queue.append(h)

        for req in sorted({_norm_rel(p) for p in [dockerfile, *deps] if p}):
            _add(req, f"E_INVALID_PARAM missing build context path: {req!r}")
        while queue:
            rel = queue.popleft()
            m = by_path[rel]
            if m.issym() or m.islnk():
                link = m.linkname.replace("\\", "/")
                base = posixpath.dirname(rel)
                tgt = (
                    posixpath.normpath(posixpath.join(base, link))
                    if m.issym()
                    else _norm_rel(link)
                )
                if link.startswith("/") or tgt in ("", ".") or tgt.startswith(".."):
                    raise ValueError(f"E_UNSAFE_PATH {rel!r}->{link!r}")
                _add(tgt, f"E_INVALID_PARAM missing symlink target: {rel!r}->{tgt!r}")
                selected[rel] = m if m.issym() else by_path.get(tgt, m)
            elif m.isfile():
                selected[rel] = m

        pfx = "src/" if payload_bytes is not None else ""
        with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w") as dst:
                if payload_bytes is not None:
                    pi = tarfile.TarInfo("payload.json")
                    pi.size = len(payload_bytes)
                    dst.addfile(pi, io.BytesIO(payload_bytes))
                for rel, sm in sorted(selected.items()):
                    ti = tarfile.TarInfo(f"{pfx}{rel}")
                    ti.mtime = 0
                    if sm.issym():
                        ti.type, ti.linkname = tarfile.SYMTYPE, sm.linkname
                        dst.addfile(ti)
                    elif (ef := src.extractfile(sm)) is not None:
                        raw = ef.read()
                        ti.size, ti.mode = len(raw), stat.S_IMODE(sm.mode)
                        dst.addfile(ti, io.BytesIO(raw))
    return buf.getvalue()


def agent_ensure_ci_image(
    host, repo_key, archive, plan_image, build_args=None, *, timeout=3600
) -> dict:
    """Resolve content-addressed CI image via a single SSH round-trip."""
    from ci_core.transport import run as transport_run

    if not _CI_REPO_KEY_RE.fullmatch(repo_key):
        raise ValueError(f"invalid repo_key: {repo_key!r}")
    deps = list(plan_image.get("dependencies") or ())
    nonce = hashlib.sha256(f"{time.time_ns()}:{repo_key}".encode()).hexdigest()[:12]
    rdir = f"/var/lib/lite-actions/ci-build/{repo_key}-{os.getpid()}-{nonce}"
    pl = {
        "repo_key": repo_key,
        "source_dir": f"{rdir}/src",
        "dockerfile": plan_image["dockerfile"],
        "context": plan_image.get("context", "."),
        "build_args": {**(plan_image.get("build_args") or {}), **(build_args or {})},
        "dependencies": deps,
        "force_rebuild": False,
    }
    raw_pl = json.dumps(pl, ensure_ascii=False, separators=(",", ":")).encode()
    df, ctx = plan_image["dockerfile"], pl["context"]
    bundle = _build_ci_image_context_archive(archive, df, deps, raw_pl, context=ctx)
    ctx_dir = posixpath.normpath(f"{rdir}/src/{ctx}")
    cmd = (
        f"trap 'rm -rf -- {q(rdir)}' EXIT; mkdir -p -- {q(ctx_dir)} && "
        f"tar -xzf - -C {q(rdir)} && "
        f"{AGENT_BIN} ensure-ci-image --payload - < {q(rdir + '/payload.json')}"
    )
    try:
        p = transport_run(host, cmd, input=bundle, timeout=timeout, check=False)
        rc = getattr(p, "returncode", 1)
        out = (
            p.stdout.decode("utf-8", "replace")
            if isinstance(p.stdout, bytes)
            else (p.stdout or "")
        )
        err = (
            p.stderr.decode("utf-8", "replace")
            if isinstance(p.stderr, bytes)
            else (p.stderr or "")
        )
    except subprocess.TimeoutExpired:
        rc, out, err = 124, "", f"agent ensure-ci-image timed out after {timeout}s"
    except (OSError, RuntimeError) as exc:
        rc, out, err = 125, "", f"{type(exc).__name__}: {exc}"
    data = parse_agent_json(out)
    ref = str(data.get("image_ref") or "").strip()
    bad = rc != 0 or data.get("ok") is not True
    if bad or not CLI_IMAGE_REF.fullmatch(ref):
        d = _agent_error_detail(rc, out, err) if bad else f"invalid image_ref {ref!r}"
        raise RuntimeError(f"CI_IMAGE_ENSURE_FAILED host={host} detail={d}")
    return data


def resolve_run_archive(
    run, work: Path, *, case=None, default_repo: str = MODEL_REPO, archive_fn=None
) -> Path:
    env, c = os.environ, case or {}
    sa = c.get("_ci_stage_archive") or run.get("_ci_stage_archive")
    sa = sa or env.get("LITE_ACTIONS_STAGE_ARCHIVE_PATH", "").strip()
    if sa:
        if not Path(sa).is_file():
            raise ValueError("missing staged source archive")
        return Path(sa)
    src = c.get("native_source") or run.get("_ci_source") or {}
    is_mr = isinstance(src, dict) and src.get("mode") == "merge_result"
    pr = (src.get("pr_number") or run.get("_ci_pr_number")) if is_mr else None
    repo = run.get("_ci_repo") or env.get("LITE_ACTIONS_SOURCE_REPO", default_repo)
    prov = run.get("_ci_provider") or env.get("LITE_ACTIONS_SOURCE_PROVIDER", "github")
    fb = run.get("_ci_source_repo") or env.get("LITE_ACTIONS_SOURCE_FALLBACK_REPO")
    sha = run.get("_ci_execution_sha", run.get("head_sha", ""))
    kw = {"source_repo": repo, "provider": prov, "fallback_repo": fb or None}
    return (archive_fn or model_archive)(sha, work, source_pr=pr, **kw)


class OffCardImageResolver:
    """Thread-safe 256-entry success-only LRU + per-key singleflight image resolver."""

    def __init__(self, maxsize: int = 256) -> None:
        self._max, self._lock = max(1, int(maxsize)), threading.Lock()
        self._cache: OrderedDict[tuple, dict] = OrderedDict()
        self._inflight: dict[tuple, list] = {}

    def peek(self, bkey: tuple) -> dict | None:
        with self._lock:
            if (hit := self._cache.get(bkey)) is not None:
                self._cache.move_to_end(bkey)
            return hit

    def resolve(
        self, bkey, run, pool_cfg, plan_image, *, case=None, default_repo=MODEL_REPO
    ) -> dict:
        art = pool_cfg.get("agent_runtime") or {}
        if not plan_image:
            ref = str(art.get("default_image_ref") or "").strip()
            if not ref:
                raise RuntimeError("ERROR: no plan.image or default_image_ref")
            return {"image_ref": ref, "status": "DEFAULT"}
        bkey = (*bkey, canonical_digest(plan_image))
        if (hit := self.peek(bkey)) is not None:
            return hit
        with self._lock:
            entry = self._inflight.setdefault(bkey, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                if (hit := self.peek(bkey)) is not None:
                    return hit
                nodes = [
                    n
                    for n in pool_cfg.get("nodes", [])
                    if isinstance(n, dict)
                    and not (n.get("paused") or n.get("probe_unavailable"))
                    and node_scheduling_mode(pool_cfg, n) == "lite-actions"
                    and isinstance(n.get("ssh"), str)
                    and n["ssh"].strip()
                ]
                if not nodes:
                    raise RuntimeError("CI_IMAGE_ENSURE_FAILED no available agent node")
                repo = run.get("_ci_repo") or default_repo
                rkey = logical_repo_key(repo, plan_image=plan_image)
                ba = art.get("build_args")
                with tempfile.TemporaryDirectory(prefix="lite-plan-image-") as tmp:
                    arc = resolve_run_archive(
                        run, Path(tmp), case=case, default_repo=repo
                    )
                    for idx, n in enumerate(nodes):
                        try:
                            data = agent_ensure_ci_image(
                                n["ssh"], rkey, arc, plan_image, ba
                            )
                            break
                        except Exception as exc:
                            msg = str(exc)
                            no_fo = any(c in msg for c in _NO_FAILOVER_IMG)
                            if idx + 1 == len(nodes) or no_fo:
                                raise
                with self._lock:
                    self._cache[bkey] = data
                    self._cache.move_to_end(bkey)
                    while len(self._cache) > self._max:
                        self._cache.popitem(last=False)
                return data
        finally:
            with self._lock:
                entry[1] -= 1
                if entry[1] <= 0 and self._inflight.get(bkey) is entry:
                    self._inflight.pop(bkey, None)


def _agent_payload(
    node: dict, task_id: str, lease_id: str, meta: dict | None = None, **extra
) -> dict:
    payload = {
        "task_id": task_id,
        "lease_id": lease_id,
        "rank": int(node["position"]),
    }
    if meta is not None:
        if meta.get("version_id") is not None:
            payload["version_id"] = meta["version_id"]
        if meta.get("user") is not None:
            payload["user"] = meta["user"]
    payload.update(extra)
    return payload


def _agent_distributed_run_payload(
    node,
    nodes,
    case,
    task_id,
    lease_id,
    *,
    command,
    env,
    meta,
    timeout_seconds: int | None = None,
) -> dict:
    extra: dict = {
        "nnodes": len(nodes),
        "node_ips": [n["node_ip"] for n in nodes],
        "master_addr": nodes[0]["node_ip"],
        "devices": list(node["devices"]),
        "command": command,
        "env": env,
        "timeout_seconds": int(
            case["execution_timeout_seconds"]
            if timeout_seconds is None
            else timeout_seconds
        ),
    }
    for key, cast in (
        ("master_port", int),
        ("hccl_if_base_port", int),
        ("hccl_host_port_range", str),
        ("hccl_npu_port_range", str),
    ):
        if case.get(key) is not None:
            extra[key] = cast(case[key])
    if node.get("network_interface"):
        extra["network_interface"] = node["network_interface"]
    return _agent_payload(node, task_id, lease_id, meta, **extra)


def agent_run_payload(
    node, nodes, case, task_id, lease_id, *, pool: dict | None = None
) -> dict:
    cli, rank = case["cli"], str(node["position"])
    cli_env = cli.get("env") or {}
    merged = {
        **((pool or {}).get("runtime_env") or {}),
        **(cli_env.get("global") or {}),
        **((cli_env.get("nodes") or {}).get(rank) or {}),
    }
    cmd = cli["commands"][rank]
    # CLI runs use the 1440m ceiling on the host agent so Router can extend/shorten
    # live deadlines without the remote agent cutting the container short.
    remote_timeout = max(
        int(case["execution_timeout_seconds"]), CLI_MAX_TIMEOUT_MINUTES * 60
    )
    return _agent_distributed_run_payload(
        node,
        nodes,
        case,
        task_id,
        lease_id,
        command=cmd,
        env=merged,
        meta=cli,
        timeout_seconds=remote_timeout,
    )


def _agent_fanout(
    nodes: list[dict],
    action: str,
    payload_fn,
    *,
    timeout: int = 120,
    retries: int = 1,
    require_lease_release: bool = False,
    execute=None,
) -> tuple[dict[str, dict], set[str], dict[str, str]]:
    results: dict[str, dict] = {}
    revoked: set[str] = set()
    errors: dict[str, str] = {}

    def _one(node: dict):
        payload = payload_fn(node)
        rc, data, out, err = 125, {}, "", ""
        for _ in range(max(1, retries)):
            rc, data, out, err = agent_invoke(
                node, action, payload, timeout=timeout, execute=execute
            )
            if rc == 0 and (
                not require_lease_release or data.get("lease_released") is True
            ):
                break
        return node, rc, data, out, err

    with ThreadPoolExecutor(max_workers=max(1, len(nodes))) as executor:
        for future in as_completed([executor.submit(_one, node) for node in nodes]):
            node, rc, data, out, err = future.result()
            host_id = node["host_id"]
            results[host_id] = {"rc": rc, "data": data, "stdout": out, "stderr": err}
            if require_lease_release:
                if rc == 0 and data.get("lease_released") is True:
                    revoked.add(node["ssh"])
                else:
                    errors[host_id] = (
                        _agent_error_detail(rc, out, err)
                        if rc != 0
                        else "missing explicit lease_released confirmation"
                    )
            elif rc != 0:
                errors[host_id] = _agent_error_detail(rc, out, err)
    return results, revoked, errors


def agent_ci_run_payload(
    node, nodes, case, task_id, lease_id, dest_dir, test_case, stamp, ci_meta, pool=None
) -> dict:
    """Build `lite-actions-agent run` payload for CI (chaining verify on rank 0)."""
    venv = dict(case.get("verified_env") or {})
    env = {
        **((pool or {}).get("runtime_env") or {}),
        **venv,
        "NGPU": str(len(node["devices"])),
        "LITE_CI_JOB_ID": stamp,
        "CKPT_SAVE_LOAD_PATH": f"{dest_dir}/checkpoints",
    }
    if ni := node.get("network_interface"):
        env["Network_Interface"] = ni
        if node.get("node_ip"):
            env["HCCL_IF_IP"] = node["node_ip"]
    for ck in (
        "master_port",
        "hccl_if_base_port",
        "hccl_host_port_range",
        "hccl_npu_port_range",
    ):
        if case.get(ck) is not None:
            env[f"LITE_CI_{ck.upper()}"] = str(case[ck])
    eb = "python3 -u -m tests.integration_tests.tools.lite_actions.entrypoint"
    of = f"--test-id {q(test_case)} --output-dir {q(dest_dir + '/output')}"
    sp = venv.get("ASCEND_SET_ENV_PATH")
    pfx = f"{toolkit_setup(sp) if sp else ''}{pythonpath_export(node)}"
    if len(nodes) > 1 and int(node["position"]) == 0:
        vl = q(dest_dir + "/tmp/verify.log")
        cmd = f"{pfx}{eb} launch {of} && ({eb} verify {of} > {vl} 2>&1 || {{ rc=$?; cat {vl}; exit $rc; }})"
    else:
        cmd = f"{pfx}exec {eb} launch {of}"
    return _agent_distributed_run_payload(
        node, nodes, case, task_id, lease_id, command=cmd, env=env, meta=ci_meta
    )


def agent_prepare_all(
    nodes: list[dict],
    case: dict,
    task_id: str,
    lease_id: str,
    *,
    pool: dict | None = None,
    timeout: int = 600,
    source_mode: str = "gitea",
    keep_image: bool = False,
    ci_meta: dict | None = None,
) -> tuple[dict[str, dict], dict[str, str]]:
    """Run host agent prepare concurrently on every allocated node."""
    meta = ci_meta if ci_meta is not None else case["cli"]
    lease_timeout_seconds = int(
        case.get("timeout_seconds", int(case["execution_timeout_seconds"]) + 780)
    )
    if ci_meta is None:
        lease_timeout_seconds = max(
            lease_timeout_seconds, CLI_MAX_TIMEOUT_MINUTES * 60 + 780
        )

    def _payload(node: dict) -> dict:
        extra: dict = {
            "nnodes": len(nodes),
            "devices": list(node["devices"]),
            "image_ref": meta["image_ref"],
            "git_commit": meta["git_commit"],
            "timeout_seconds": lease_timeout_seconds,
        }
        if source_mode != "gitea":
            extra["source_mode"] = source_mode
            if source_mode == "staged":
                extra["stage_root"] = stage_root_for(pool or {}, node)
        else:
            extra["gitea_repo"] = meta["gitea_repo"]
            extra["git_ref"] = meta["git_ref"]
        if keep_image:
            extra["keep_image"] = True
        assets_group = node.get("assets_group") or (pool or {}).get("assets_group")
        if isinstance(assets_group, str) and assets_group:
            extra["assets_group"] = assets_group
        return _agent_payload(node, task_id, lease_id, meta, **extra)

    results, _, errors = _agent_fanout(nodes, "prepare", _payload, timeout=timeout)
    return results, errors


def agent_cancel_all(
    nodes: list[dict],
    task_id: str,
    lease_id: str,
    *,
    reason: str,
    timeout: int = 60,
    retries: int = 3,
    execute=None,
) -> tuple[set[str], dict[str, str]]:
    """Stop containers and remove lease files concurrently on every node."""
    _, revoked, errors = _agent_fanout(
        nodes,
        "cancel",
        lambda n: _agent_payload(n, task_id, lease_id, reason=reason),
        timeout=timeout,
        retries=retries,
        require_lease_release=True,
        execute=execute,
    )
    return revoked, errors


def agent_finalize_all(
    nodes: list[dict],
    case: dict,
    task_id: str,
    lease_id: str,
    *,
    exit_codes: dict[str, int],
    status: str,
    timeout: int = 180,
    ci_meta: dict | None = None,
) -> tuple[dict[str, dict], set[str], dict[str, str]]:
    meta = ci_meta if ci_meta is not None else case["cli"]
    ci_extra = {
        k: ci_meta[k] for k in ("image_ref", "git_commit") if ci_meta and ci_meta.get(k)
    }
    return _agent_fanout(
        nodes,
        "finalize",
        lambda n: _agent_payload(
            n,
            task_id,
            lease_id,
            meta,
            exit_code=int(exit_codes.get(str(n["position"]), 125)),
            status=status,
            **ci_extra,
        ),
        timeout=timeout,
        require_lease_release=True,
    )


def model_archive(
    sha: str,
    work: Path,
    *,
    source_repo: str = MODEL_REPO,
    provider: str = "github",
    fallback_repo: str | None = None,
    source_pr: int | None = None,
) -> Path:
    """Return a SHA-verified source archive, cached to avoid double Git fetches."""
    from ci_core.contract import trusted_gitcode_repositories, trusted_repositories
    from ci_core.source_cache import metadata_path, seal, verified

    if (
        not SHA.fullmatch(sha)
        or provider not in {"github", "gitcode"}
        or source_repo
        not in (
            trusted_gitcode_repositories()
            if provider == "gitcode"
            else trusted_repositories()
        )
    ):
        raise ValueError("invalid commit SHA / model repository")
    if fallback_repo and not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}/[A-Za-z0-9][A-Za-z0-9_.-]{0,127}",
        fallback_repo,
    ):
        raise ValueError("invalid PR source repository")
    if source_pr is not None and (
        provider != "github" or type(source_pr) is not int or source_pr < 1
    ):
        raise ValueError("invalid GitHub merge reference")
    cache_dir = ROOT / "cache" / "model-archives" / provider / source_repo
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{sha}.tar.gz"
    lock_path = cache_dir / f"{sha}.lock"
    # Nothing can answer a credential prompt here. A private repository is fetched with the
    # token of the Worker, scoped to github.com so that it follows no redirect elsewhere.
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    gitcode_ssh_env = _gitcode_ssh_env(git_env) if provider == "gitcode" else None
    if provider == "github":
        token = git_env.get("LITE_ACTIONS_GITHUB_TOKEN")
        if not token:
            from ci_core.github import authorization

            try:
                token = authorization()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                token = ""
        if token:
            config_count = int(git_env.get("GIT_CONFIG_COUNT", "0"))
            git_env["GIT_CONFIG_COUNT"] = str(config_count + 1)
            git_env[f"GIT_CONFIG_KEY_{config_count}"] = (
                "http.https://github.com/.extraheader"
            )
            git_env[f"GIT_CONFIG_VALUE_{config_count}"] = (
                "Authorization: Basic "
                + base64.b64encode(f"x-access-token:{token}".encode()).decode()
            )
    if provider == "gitcode":
        token = git_env.get("LITE_ACTIONS_GITCODE_TOKEN")
        if token:
            config_count = int(git_env.get("GIT_CONFIG_COUNT", "0"))
            git_env["GIT_CONFIG_COUNT"] = str(config_count + 1)
            git_env[f"GIT_CONFIG_KEY_{config_count}"] = "http.extraheader"
            git_env[f"GIT_CONFIG_VALUE_{config_count}"] = f"PRIVATE-TOKEN: {token}"
    if provider == "gitcode":
        # GitCode's web front door rejects Git's default User-Agent with 418.
        # Keep the override scoped to GitCode source fetches and pass it through
        # Git's isolated config environment instead of changing host config.
        config_count = int(git_env.get("GIT_CONFIG_COUNT", "0"))
        git_env["GIT_CONFIG_COUNT"] = str(config_count + 1)
        git_env[f"GIT_CONFIG_KEY_{config_count}"] = "http.userAgent"
        git_env[f"GIT_CONFIG_VALUE_{config_count}"] = (
            "Mozilla/5.0 (compatible; lite-actions)"
        )
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if verified(cached, source_repo, sha):
            return cached

        repo = work / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=25)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "remote",
                "add",
                "origin",
                f"https://{'gitcode.com' if provider == 'gitcode' else 'github.com'}/{source_repo}.git",
            ],
            check=True,
        )
        attempts: list[tuple[str, str, dict[str, str]]] = []
        if gitcode_ssh_env is not None:
            attempts.append(
                (f"git@gitcode.com:{source_repo}.git", sha, gitcode_ssh_env)
            )
        attempts.append(("origin", sha, git_env))
        if source_pr is not None:
            attempts.append(("origin", f"refs/pull/{source_pr}/merge", git_env))
        elif fallback_repo:
            attempts.append(
                (
                    f"https://{'gitcode.com' if provider == 'gitcode' else 'github.com'}/{fallback_repo}.git",
                    sha,
                    git_env,
                )
            )
        last_error = None
        for url, ref, env in attempts:
            try:
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "fetch",
                        "--depth=1",
                        "-q",
                        url,
                        ref,
                    ],
                    check=True,
                    timeout=180,
                    capture_output=True,
                    env=env,
                )
                break
            except subprocess.TimeoutExpired:
                if env is not gitcode_ssh_env:
                    raise
                # A stalled SSH transfer must still allow the HTTPS attempt.
                continue
            except subprocess.CalledProcessError as exc:
                last_error = exc
        else:
            assert last_error is not None
            raise last_error
        actual = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "FETCH_HEAD"], text=True
        ).strip()
        if actual != sha:
            raise RuntimeError("Source SHA mismatch")

        # PR export-ignore/export-subst attributes must not change the tested tree.
        (repo / ".git/info/attributes").write_text("* -export-ignore -export-subst\n")
        temp_archive = cache_dir / f".{sha}.{os.getpid()}.tmp"
        try:
            with temp_archive.open("wb") as output:
                pack = subprocess.Popen(
                    ["git", "-C", str(repo), "archive", "--format=tar", sha],
                    stdout=subprocess.PIPE,
                )
                assert pack.stdout is not None
                with gzip.GzipFile(
                    fileobj=output, mode="wb", compresslevel=6, mtime=0
                ) as zipped:
                    shutil.copyfileobj(pack.stdout, zipped)
                pack.stdout.close()
                if pack.wait(timeout=90) != 0:
                    raise RuntimeError("git archive failed")
            if temp_archive.stat().st_size == 0:
                raise RuntimeError("empty source archive")
            os.replace(temp_archive, cached)
            seal(cached, source_repo, sha)
        finally:
            temp_archive.unlink(missing_ok=True)

        # Bound disk growth during iterative development while preserving the
        # current archive. The dispatcher serializes hardware jobs globally.
        archives = sorted(
            cache_dir.glob("[0-9a-f]" * 40 + ".tar.gz"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        for stale in archives[20:]:
            if stale != cached:
                stale.unlink(missing_ok=True)
                metadata_path(stale).unlink(missing_ok=True)
        return cached


def allocations(case: dict, pools: dict) -> list[dict]:
    pool = pools[case["pool"]]
    lookup = {node["host_id"]: node for node in pool["nodes"]}
    nodes = []
    for position, allocated in enumerate(case["allocation"]):
        node = lookup[allocated["host_id"]]
        if case.get("docker"):
            from ci_core.config import execution_node

            node = execution_node(
                node, case["docker"], stage_root=stage_root_for(pool, node)
            )
        if not node.get("ssh") or not node.get("node_ip"):
            raise ValueError(f"missing SSH/HCCL address for {allocated['host_id']}")
        nodes.append(
            {**node, "devices": list(allocated["devices"]), "position": position}
        )
    if not nodes or len({n["host_id"] for n in nodes}) != len(nodes):
        raise ValueError("empty or duplicate multi-node allocation")
    if len({len(n["devices"]) for n in nodes}) != 1:
        raise ValueError("mixed devices-per-node not supported")
    return nodes


def stage(
    node: dict,
    base: str,
    archive: Path,
    sha: str,
    test_case: str | None = None,
    *,
    require_harness: bool = True,
    check_unlaunched: bool = True,
) -> str:
    host = node["ssh"]
    dest = f"{base}/node{node['position']}"
    cache_dir = f"{posixpath.dirname(base)}/.archive-cache"
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    cache_file = f"{cache_dir}/{sha}.{checksum[:12]}.tar.gz"

    def _format_stderr(stderr_text: str) -> str:
        lines = [
            line.strip()
            for line in sanitized_lines([stderr_text or ""])
            if line.strip()
        ]
        return (lines[-1] if lines else "")[:140]

    def _extract_cmd(archive_expr: str) -> str:
        # Use explicit dest-relative paths without cd so both absolute and relative base paths work.
        repo_dir = f"{dest}/repo"
        harness_check = (
            f"test -f {q(repo_dir + '/tests/integration_tests/__init__.py')} && "
            if require_harness
            else ""
        )
        return (
            f"rm -f -- {q(dest + '/source_sha.txt')} && "
            f"rm -rf -- {q(repo_dir)} && mkdir -p -- {q(repo_dir)} && "
            f"tar -xzf {archive_expr} -C {q(repo_dir)} && "
            + harness_check
            + f"printf '%s\\n' {q(sha)} > {q(dest + '/source_sha.txt')}"
        )

    # A late occupancy requeue can return to this node with the same case
    # identity. Only prelaunch workspaces can be staged again.
    # Combine workspace preparation, unlaunched guard, and verified cache extraction
    # into a single SSH round-trip (exit 43 = prep error, exit 42 = cache miss).
    prep_cmd = f"mkdir -p -- {q(dest)} {q(cache_dir)}"
    if check_unlaunched:
        prep_cmd += (
            f" && (cd {q(dest)} && "
            "if test -e job.intent || test -e run.log; then "
            "echo 'workspace already launched' >&2; exit 1; fi)"
        )
    merged_cache_cmd = (
        f"{{ {prep_cmd}; }} || exit 43; "
        f"test -f {q(cache_file)} && "
        f"test {q(checksum)} = \"$(sha256sum {q(cache_file)} | cut -d ' ' -f1)\" || exit 42; "
        + _extract_cmd(q(cache_file))
    )
    from ci_core.transport import run as transport_run

    cache_hit = False
    prep_done = False
    try:
        cache_res = ssh(host, merged_cache_cmd, timeout=90, check=False)
        if cache_res.returncode == 0:
            cache_hit = True
            prep_done = True
        elif cache_res.returncode == 42:
            prep_done = True
        elif cache_res.returncode == 43:
            detail = _format_stderr(cache_res.stderr or "")
            raise RuntimeError(f"prepare workspace: exit=1 {detail}".rstrip())
        elif cache_res.returncode != 255:
            detail = _format_stderr(cache_res.stderr or "")
            raise RuntimeError(
                f"extract archive: exit={cache_res.returncode} {detail}".rstrip()
            )
    except (OSError, subprocess.TimeoutExpired):
        cache_hit = False
    except RuntimeError as exc:
        if "prepare workspace:" in str(exc) or "extract archive:" in str(exc):
            raise
        cache_hit = False

    if not cache_hit:
        if not prep_done:
            prep_res = ssh(host, prep_cmd, check=False)
            if prep_res.returncode:
                detail = _format_stderr(prep_res.stderr or "")
                raise RuntimeError(
                    f"prepare workspace: exit={prep_res.returncode} {detail}".rstrip()
                )
        cache_tmp = f"{cache_dir}/.{sha}.{os.getpid()}.{node['position']}.tmp"
        cache_update = (
            f"(cp {q(dest + '/source.tar.gz')} {q(cache_tmp)} && "
            f"mv -f {q(cache_tmp)} {q(cache_file)} && "
            f"ls -1t {q(cache_dir)}/*.tar.gz 2>/dev/null | tail -n +11 | xargs -r rm -f) "
            ">/dev/null 2>&1 || true"
        )
        upload_and_extract = (
            f"cat > {q(dest + '/source.tar.gz')} && "
            + "test "
            + q(checksum)
            + ' = "$(sha256sum '
            + q(dest + "/source.tar.gz")
            + " | cut -d ' ' -f1)\" && "
            + _extract_cmd(q(dest + "/source.tar.gz"))
            + " && { "
            + cache_update
            + "; }"
        )
        from ci_core.transport import no_multiplex

        for attempt in range(2):
            try:
                with archive.open("rb") as source:
                    if attempt:
                        with no_multiplex():
                            res = transport_run(
                                host,
                                upload_and_extract,
                                stdin=source,
                                timeout=900,
                                check=False,
                            )
                    else:
                        res = transport_run(
                            host,
                            upload_and_extract,
                            stdin=source,
                            timeout=900,
                            check=False,
                        )
                if res.returncode == 0:
                    break
                if res.returncode == 255 and not attempt:
                    continue
                detail = _format_stderr(
                    res.stderr.decode("utf-8", errors="replace")
                    if isinstance(res.stderr, bytes)
                    else (res.stderr or "")
                )
                raise RuntimeError(
                    f"verify and extract archive: exit={res.returncode} {detail}".rstrip()
                )
            except subprocess.TimeoutExpired:
                if attempt:
                    raise
            except RuntimeError as exc:
                if attempt or "exit=255" not in str(exc):
                    raise
    print(f"STAGED: {node['host_id']} SHA={sha[:12]} dir={dest}", flush=True)
    return dest


def prewarm_archive_cache(
    node: dict,
    stage_root: str,
    archive: Path,
    sha: str,
    *,
    checksum: str | None = None,
) -> bool:
    """Populate node `.archive-cache` off-card so on-card `stage()` hits locally."""
    host = node["ssh"]
    cache_dir = f"{stage_root}/.archive-cache"
    digest = checksum or hashlib.sha256(archive.read_bytes()).hexdigest()
    cache_file = f"{cache_dir}/{sha}.{digest[:12]}.tar.gz"
    hit = ssh(
        host,
        f"test -f {q(cache_file)} && "
        f"test {q(digest)} = \"$(sha256sum {q(cache_file)} | cut -d ' ' -f1)\"",
        timeout=60,
        check=False,
    )
    if hit.returncode == 0:
        return True
    cache_tmp = f"{cache_dir}/.{sha}.{os.getpid()}.{threading.get_ident()}.prewarm.tmp"
    upload_cmd = (
        f"mkdir -p -- {q(cache_dir)} && "
        f"trap 'rm -f -- {q(cache_tmp)}' EXIT && "
        f"cat > {q(cache_tmp)} && "
        f"test {q(digest)} = \"$(sha256sum {q(cache_tmp)} | cut -d ' ' -f1)\" && "
        f"mv -f -- {q(cache_tmp)} {q(cache_file)} && "
        f"{{ (ls -1t {q(cache_dir)}/*.tar.gz 2>/dev/null | tail -n +11 | xargs -r rm -f) >/dev/null 2>&1 || true; }}"
    )
    from ci_core.transport import run as transport_run

    with archive.open("rb") as source:
        res = transport_run(host, upload_cmd, stdin=source, timeout=900, check=False)
    return res.returncode == 0


def remote_command(
    node: dict,
    nodes: list[dict],
    runner: dict,
    dest: str,
    stamp: str,
    timeout: int,
    test_case: str,
    *,
    lease_id: str | None = None,
    lease_dir: str | None = None,
) -> str:
    """Remote job owns its own process group; its complete log stays remote."""
    # Generic, fixed model-owned entrypoint; never interpolate GitHub modules.
    entry = (
        "python3 -u -m tests.integration_tests.tools.lite_actions.entrypoint launch --test-id "
        + q(test_case)
        + " --output-dir "
        + q(dest + "/output")
    )
    env = {
        **(runner.get("runtime_env") or {}),
        "NODE_IPS": ",".join(x["node_ip"] for x in nodes),
        "NGPU": str(len(node["devices"])),
        "NNODES": str(len(nodes)),
        "ASCEND_RT_VISIBLE_DEVICES": ",".join(map(str, node["devices"])),
        "PYTHONUNBUFFERED": "1",
        "LITE_CI_JOB_ID": stamp,
        **runner["env_vars"],
    }
    if runner.get("kind") == "npu_smoke":
        position = node.get("position")
        if type(position) is not int or not 0 <= position < len(nodes):
            raise ValueError("invalid allocated node rank")
        # The verified allocation already determines each node's position.
        # Do not depend on container hostname or interface discovery.
        env["NODE_RANK"] = str(position)
    if node.get("network_interface"):
        env["Network_Interface"] = node["network_interface"]
        iface_value = (
            "=" + node["network_interface"] if VLLM else node["network_interface"]
        )
        env["HCCL_SOCKET_IFNAME"] = iface_value
        env["GLOO_SOCKET_IFNAME"] = iface_value
        if node.get("node_ip"):
            env["HCCL_IF_IP"] = node["node_ip"]
    for key in ("LITE_CI_MASTER_PORT", "LITE_CI_HCCL_IF_BASE_PORT"):
        if key in runner:
            port = runner[key]
            if type(port) is not int or not 1024 <= port < 65536:
                raise ValueError("invalid dispatcher-issued rendezvous port")
            env[key] = str(port)
            # The 8P single-node runner inherits the standard environment,
            # whereas the 16P adapter applies LITE_CI_* after recipe defaults.
            env[
                "MASTER_PORT" if key == "LITE_CI_MASTER_PORT" else "HCCL_IF_BASE_PORT"
            ] = str(port)
    for key, hccl_key in (
        ("LITE_CI_HCCL_HOST_PORT_RANGE", "HCCL_HOST_SOCKET_PORT_RANGE"),
        ("LITE_CI_HCCL_NPU_PORT_RANGE", "HCCL_NPU_SOCKET_PORT_RANGE"),
    ):
        if key in runner:
            value = runner[key]
            if not isinstance(value, str) or not re.fullmatch(
                r"[1-9][0-9]{3,4}-[1-9][0-9]{3,4}", value
            ):
                raise ValueError("invalid dispatcher-issued HCCL port range")
            start, end = map(int, value.split("-"))
            if not (1024 <= start <= end <= 65535 and end - start >= 31):
                raise ValueError("unsafe dispatcher-issued HCCL range")
            env[key] = value
            env[hccl_key] = value
    env["CKPT_SAVE_LOAD_PATH"] = dest + "/checkpoints"
    setup = toolkit_setup(runner["env_vars"]["ASCEND_SET_ENV_PATH"])
    # PID file enables bounded cancellation. Python on the dispatcher always
    # validates job identity before killing its *own* remote process group.
    exports = " ".join(f"{key}={q(value)}" for key, value in env.items())
    # Source the selected CANN toolkit first, then apply trusted
    # NODE_IPS / HCCL / device variables so the toolkit cannot override them.
    inner = (
        f"cd {q(dest + '/repo')} && {setup}"
        f"export {exports} && "
        + pythonpath_export(node)
        + f"exec timeout --signal=TERM --kill-after=30s {int(timeout)}s {entry}"
    )
    # The previous `setsid ... & pid=$!` occasionally recorded a wrapper PID
    # instead of the process-group leader. Python's start_new_session creates
    # the exact PGID/PID that we persist and may safely cancel by job marker.
    if lease_id is not None:
        if not LEASE_ID.fullmatch(lease_id):
            raise ValueError("unsafe lease identifier")
        resolved_lease_dir = remote_lease_dir(lease_dir)
        meta_json = json.dumps(
            {
                "lease_id": lease_id,
                "marker": stamp,
                "dest": dest,
                "devices": list(node.get("devices") or []),
                "ports": {
                    k: runner[k]
                    for k in (
                        "LITE_CI_MASTER_PORT",
                        "LITE_CI_HCCL_IF_BASE_PORT",
                        "LITE_CI_HCCL_HOST_PORT_RANGE",
                        "LITE_CI_HCCL_NPU_PORT_RANGE",
                    )
                    if k in runner
                },
            },
            separators=(",", ":"),
        )
        supervisor = """\
import fcntl, json, os, pathlib, subprocess, sys
dest = pathlib.Path(sys.argv[1])
marker = sys.argv[2]
inner = sys.argv[3]
ldir = pathlib.Path(sys.argv[4])
lid = sys.argv[5]
meta = json.loads(sys.argv[6])
ldir.mkdir(parents=True, exist_ok=True)
(dest / 'job.intent').write_text(marker)
log = (dest / 'run.log').open('wb')
lock = (ldir / f'{lid}.lock').open('a+b')
state_file = ldir / f'{lid}.state'
meta_file = ldir / f'{lid}.json'
def wsync(p, text):
    tmp = ldir / f'{p.name}.tmp.{os.getpid()}'
    tmp.write_text(text)
    with tmp.open('r+b') as fh:
        os.fsync(fh.fileno())
    tmp.replace(p)
    dfd = os.open(ldir, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
try:
    if state_file.exists() and state_file.read_text().strip() == 'REVOKED':
        log.write(b'REMOTE_LEASE_REVOKED\\n')
        log.flush()
        log.close()
        (dest / 'exit_code.txt').write_text('130\\n')
        print('REMOTE_LEASE_REVOKED:', lid, flush=True)
        sys.exit(130)
    wsync(state_file, 'ACTIVE\\n')
    env = dict(os.environ, LITE_CI_JOB_ID=marker, LITE_CI_LEASE_ID=lid)
    proc = subprocess.Popen(
        ['bash', '-lc', inner],
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    (dest / 'job.pgid').write_text(str(proc.pid) + '\\n')
    st = ''
    try:
        st = pathlib.Path(f'/proc/{proc.pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]
    except Exception:
        pass
    meta['pgid'] = proc.pid
    meta['start_time'] = st
    try:
        cg = pathlib.Path('/sys/fs/cgroup/lite-actions-leases') / lid
        cg.mkdir(parents=True, exist_ok=True)
        (cg / 'cgroup.procs').write_text(str(proc.pid))
        meta['cgroup_dir'] = str(cg)
    except OSError:
        pass
    wsync(meta_file, json.dumps(meta, separators=(',', ':')) + '\\n')
finally:
    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    lock.close()
rc = proc.wait()
log.close()
(dest / 'exit_code.txt').write_text(str(rc) + '\\n')
print('NODE_EXIT:', rc, flush=True)
sys.exit(rc)
"""
        return (
            f"cd {q(dest)} || exit 125; "
            f"exec env LITE_CI_JOB_ID={q(stamp)} LITE_CI_LEASE_ID={q(lease_id)} "
            f"python3 -c {q(supervisor)} {q(dest)} {q(stamp)} {q(inner)} "
            f"{q(resolved_lease_dir)} {q(lease_id)} {q(meta_json)}"
        )
    supervisor = (
        "import os,pathlib,subprocess,sys; "
        "dest=pathlib.Path(sys.argv[1]); marker=sys.argv[2]; inner=sys.argv[3]; "
        "(dest/'job.intent').write_text(marker); "
        "log=(dest/'run.log').open('wb'); "
        "env=dict(os.environ,LITE_CI_JOB_ID=marker); "
        "proc=subprocess.Popen(['bash','-lc',inner],stdout=log,"
        "stderr=subprocess.STDOUT,env=env,start_new_session=True); "
        "(dest/'job.pgid').write_text(str(proc.pid)+'\\n'); "
        "rc=proc.wait(); log.close(); "
        "(dest/'exit_code.txt').write_text(str(rc)+'\\n'); "
        "print('NODE_EXIT:',rc,flush=True); sys.exit(rc)"
    )
    return (
        f"cd {q(dest)} || exit 125; "
        f"exec env LITE_CI_JOB_ID={q(stamp)} python3 -c {q(supervisor)} {q(dest)} {q(stamp)} {q(inner)}"
    )


def cancel(node: dict, dest: str, stamp: str) -> None:
    """Stop all verified processes owned by this exact CI job.

    Torchrun's ranks can create independent process groups; killing only the
    saved launcher PGID leaves active NPU ranks.  Match the unique inherited
    LITE_CI_JOB_ID in /proc, record PID start times, and signal each PID only
    after an identity recheck. Never match an unrelated command line.
    """
    code = """\
import os
from pathlib import Path
import signal
import sys
import time

folder = Path(sys.argv[1])
marker = sys.argv[2]
leader = int((folder / 'job.pgid').read_text().strip()) if (folder / 'job.pgid').exists() else None
if leader is not None and leader <= 1:
    raise SystemExit('invalid recorded job pid')
tag = b'LITE_CI_JOB_ID=' + marker.encode()

def identity(pid):
    try:
        env = Path(f'/proc/{pid}/environ').read_bytes()
        if tag not in env.split(b'\\x00'):
            return None
        # Field 22 is process starttime; remove the '(comm)' part first.
        data = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        return data[19]
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None

# Never act on a reused launcher PID or any unverified foreign process.
if leader is not None and Path(f'/proc/{leader}').exists() and identity(leader) is None:
    raise SystemExit('refuse reused/foreign launcher PID')
owned = {}
for entry in os.scandir('/proc'):
    if entry.name.isdecimal():
        pid = int(entry.name)
        start = identity(pid)
        if start is not None:
            owned[pid] = start

if owned:
    for pid, start in owned.items():
        if identity(pid) == start:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    for _ in range(12):
        if not any(identity(pid) == start for pid, start in owned.items()):
            break
        time.sleep(1)

    killed = False
    for pid, start in owned.items():
        if identity(pid) == start:
            try:
                os.kill(pid, signal.SIGKILL)
                killed = True
            except ProcessLookupError:
                pass

    if killed:
        time.sleep(1)
    left = [pid for pid, start in owned.items() if identity(pid) == start]
    if left:
        raise SystemExit('owned process cleanup unverified: ' + str(left))
if (folder / 'job.intent').exists() and (folder / 'job.intent').read_text() == marker:
    (folder / 'cleanup_verified.txt').write_text(marker)
"""
    try:
        ssh(node["ssh"], f"python3 -c {q(code)} {q(dest)} {q(stamp)}", timeout=60)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"CLEANUP_UNVERIFIED: {node['host_id']} {type(exc).__name__}", flush=True)


def owned_processes_gone(node, dest, stamp):
    code = r"""
from pathlib import Path
import sys
folder=Path(sys.argv[1]); marker=sys.argv[2]
if not (folder/'job.intent').exists() or (folder/'job.intent').read_text()!=marker:
    raise SystemExit('launch intent is unverified')
finished=(folder/'exit_code.txt').exists()
cleaned=(folder/'cleanup_verified.txt').exists() and (folder/'cleanup_verified.txt').read_text()==marker
if not (finished or cleaned): raise SystemExit('completion/cleanup acknowledgement missing')
tag=('LITE_CI_JOB_ID='+marker).encode()
# The job runs as the user of this check, so a process whose environment this user
# cannot read does not belong to it.
for entry in Path('/proc').glob('[0-9]*'):
    try:
        if tag in (entry/'environ').read_bytes().split(b'\x00'):
            raise SystemExit('owned process remains')
    except (FileNotFoundError,ProcessLookupError,PermissionError): pass
"""
    import time

    cmd = f"python3 -c {q(code)} {q(dest)} {q(stamp)}"
    for attempt in range(3):
        try:
            ssh(node["ssh"], cmd, timeout=60)
            return
        except subprocess.TimeoutExpired:
            if attempt >= 2:
                raise
        except RuntimeError as exc:
            if attempt >= 2 or "exit=255" not in str(exc):
                raise
        time.sleep(3)


def revoke_remote_lease(
    lease: dict,
    *,
    execute=None,
    lease_dir: str | None = None,
    check_npu: bool = False,
    strict: bool = False,
    errors: dict[str, str] | None = None,
) -> set[str]:
    """Atomically fence future launches and terminate ONLY this lease's processes on all nodes."""
    lease_id = lease.get("lease_id")
    if not isinstance(lease_id, str) or not LEASE_ID.fullmatch(lease_id):
        raise ValueError("unsafe or missing lease identifier")
    nodes = list(lease.get("remote_nodes") or lease.get("nodes") or ())
    if not nodes:
        return set()
    agent_task_id = lease.get("agent_task_id")
    if isinstance(agent_task_id, str) and agent_task_id.strip():
        agent_nodes = [
            {
                **node,
                "host_id": node.get("host_id") or node["ssh"],
                "position": int(node["position"])
                if node.get("position") is not None
                else idx,
            }
            for idx, node in enumerate(nodes)
            if isinstance(node, dict) and node.get("ssh")
        ]
        if not agent_nodes:
            return set()
        revoked, cancel_errors = agent_cancel_all(
            agent_nodes,
            agent_task_id.strip(),
            lease_id,
            reason=str(lease.get("revoke_reason") or "lease_revoke"),
            timeout=int(lease.get("revoke_timeout") or 30),
            retries=int(lease.get("revoke_retries") or 2),
            execute=execute,
        )
        if errors is not None:
            errors.update(cancel_errors)
        if strict and cancel_errors:
            detail = "; ".join(f"{h}: {e}" for h, e in sorted(cancel_errors.items()))
            raise RuntimeError(f"agent lease revoke failed for {lease_id}: {detail}")
        return revoked
    resolved_dir = remote_lease_dir(lease.get("remote_lease_dir") or lease_dir)
    runner = execute if execute is not None else ssh
    grouped: dict[str, dict] = {}
    for node in nodes:
        host_ssh = node.get("ssh")
        if not host_ssh:
            continue
        entry = grouped.setdefault(
            host_ssh,
            {
                "ssh": host_ssh,
                "devices": set(),
                "indexing": node.get("indexing", "card-die"),
            },
        )
        entry["devices"].update(int(d) for d in (node.get("devices") or ()))

    code = """\
import fcntl, json, os, re, shutil, signal, subprocess, sys, time
from pathlib import Path

ldir = Path(sys.argv[1])
lid = sys.argv[2]
devices = set(json.loads(sys.argv[3]))
indexing = sys.argv[4]
do_npu = sys.argv[5] == '1'

ldir.mkdir(parents=True, exist_ok=True)
lock_file = (ldir / f'{lid}.lock').open('a+b')
state_file = ldir / f'{lid}.state'
meta_file = ldir / f'{lid}.json'

def wsync(path, text):
    tmp = ldir / f'{path.name}.tmp.{os.getpid()}'
    tmp.write_text(text)
    with tmp.open('r+b') as fh:
        os.fsync(fh.fileno())
    tmp.replace(path)
    dfd = os.open(ldir, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)

def stat_start(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
        # An exited process can stay in cgroup.procs until its parent reaps it.
        return None if fields[0] == 'Z' else fields[19]
    except (FileNotFoundError, ProcessLookupError, PermissionError, IndexError):
        return None

tag = b'LITE_CI_LEASE_ID=' + lid.encode()

def owned_start(pid, *, recorded_pgid=None, recorded_start=''):
    try:
        env = Path(f'/proc/{pid}/environ').read_bytes().split(b'\\x00')
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        env = []
    start = stat_start(pid)
    if start is None:
        return None
    if tag in env:
        return start
    if recorded_pgid is not None and pid == recorded_pgid and recorded_start and start == recorded_start:
        return start
    return None

fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
try:
    wsync(state_file, 'REVOKED\\n')
    meta = {}
    if meta_file.exists():
        try:
            meta = json.loads(meta_file.read_text())
        except Exception:
            meta = {}
    rec_pgid = meta.get('pgid')
    rec_start = str(meta.get('start_time') or '')
    cg_dir = meta.get('cgroup_dir')
    owned = {}
    if isinstance(rec_pgid, int) and rec_pgid > 1:
        st = owned_start(rec_pgid, recorded_pgid=rec_pgid, recorded_start=rec_start)
        if st is not None:
            owned[rec_pgid] = st
    if isinstance(cg_dir, str) and cg_dir:
        cfile = Path(cg_dir) / 'cgroup.procs'
        if cfile.exists():
            for line in cfile.read_text().splitlines():
                if line.strip().isdecimal():
                    pid = int(line.strip())
                    if pid > 1:
                        st = owned_start(pid, recorded_pgid=rec_pgid, recorded_start=rec_start)
                        if st is not None:
                            owned[pid] = st
    for entry in os.scandir('/proc'):
        if entry.name.isdecimal():
            pid = int(entry.name)
            if pid > 1:
                st = owned_start(pid, recorded_pgid=rec_pgid, recorded_start=rec_start)
                if st is not None:
                    owned[pid] = st
    for pid, st in list(owned.items()):
        if owned_start(pid, recorded_pgid=rec_pgid, recorded_start=rec_start) == st:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    for _ in range(12):
        if not any(owned_start(pid, recorded_pgid=rec_pgid, recorded_start=rec_start) == st for pid, st in owned.items()):
            break
        time.sleep(1)
    for pid, st in list(owned.items()):
        if owned_start(pid, recorded_pgid=rec_pgid, recorded_start=rec_start) == st:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    left = []
    for _ in range(20):
        left = [pid for pid, st in owned.items() if owned_start(pid, recorded_pgid=rec_pgid, recorded_start=rec_start) == st]
        if not left:
            break
        time.sleep(0.5)
    if left:
        raise SystemExit('owned lease processes remain: ' + str(left))
    dest_dir = meta.get('dest')
    marker = meta.get('marker')
    if isinstance(dest_dir, str) and isinstance(marker, str) and dest_dir:
        dp = Path(dest_dir)
        if (dp / 'job.intent').exists() and (dp / 'job.intent').read_text() == marker:
            (dp / 'cleanup_verified.txt').write_text(marker)
    if do_npu and devices and shutil.which('npu-smi'):
        pat = re.compile(r'^\\|\\s*(\\d+)(?:\\s+([01]))?\\s*\\|\\s*(\\d+)\\s*\\|')
        for attempt in range(5):
            try:
                proc = subprocess.run(['npu-smi', 'info'], capture_output=True, text=True, check=False, timeout=25)
            except subprocess.TimeoutExpired:
                if attempt < 4:
                    time.sleep(1.5)
                    continue
                raise SystemExit('npu-smi info timed out')
            if proc.returncode != 0:
                if attempt < 4:
                    time.sleep(1.5)
                    continue
                raise SystemExit('npu-smi info failed')
            busy = []
            for raw in proc.stdout.splitlines():
                m = pat.match(raw)
                if not m:
                    continue
                stripped = raw.strip()
                if stripped.startswith('|') and stripped.endswith('|'):
                    cells = [part.strip() for part in stripped[1:-1].split('|')]
                    if len(cells) >= 5 and cells[4] == 'NA':
                        continue
                card = int(m.group(1))
                die = int(m.group(2) or 0)
                pid = int(m.group(3))
                chip = card * 2 + die if (indexing == 'card-die' and m.group(2) is not None) else card
                if chip in devices and pid > 1:
                    busy.append((chip, pid))
            if not busy:
                break
            if attempt < 4:
                time.sleep(1.5)
            else:
                raise SystemExit('leased npu remains occupied: ' + str(busy))
    print('REVOKED:' + lid, flush=True)
finally:
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    lock_file.close()
"""

    def revoke_one(target: dict) -> tuple[str, bool, str]:
        host_ssh = target["ssh"]
        cmd = (
            f"python3 -c {q(code)} {q(resolved_dir)} {q(lease_id)} "
            f"{q(json.dumps(sorted(target['devices'])))} {q(target['indexing'])} "
            f"{'1' if check_npu else '0'}"
        )
        last_err = ""
        for _ in range(2):
            try:
                res = runner(host_ssh, cmd, timeout=90, check=False)
                out = (
                    (getattr(res, "stdout", "") or "")
                    + "\n"
                    + (getattr(res, "stderr", "") or "")
                )
                rc = getattr(res, "returncode", 1)
                if rc == 0 and f"REVOKED:{lease_id}" in out:
                    return host_ssh, True, out.strip()
                last_err = out.strip() or f"exit={rc}"
                if rc == 255:
                    continue
                return host_ssh, False, last_err
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                return host_ssh, False, last_err
        return host_ssh, False, last_err

    revoked: set[str] = set()
    failed: dict[str, str] = {}
    targets = list(grouped.values())
    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        for host_ssh, ok, err in pool.map(revoke_one, targets):
            if ok:
                revoked.add(host_ssh)
            else:
                failed[host_ssh] = err
    if errors is not None:
        errors.update(failed)
    if strict and failed:
        details = "; ".join(
            f"{host} ({failed[host][:120]})" if failed.get(host) else host
            for host in sorted(failed)
        )
        raise RuntimeError("remote lease revoke failed on " + details)
    return revoked


def verify(
    nodes: list[dict], runner: dict, base: str, timeout: int, test_case: str
) -> int:
    if runner["mode"] != "distributed":
        return 0
    node = nodes[0]
    dest = base + "/node0"
    exports = runner["env_vars"]
    exported = " ".join(f"{key}={q(value)}" for key, value in exports.items())
    command = (
        f"cd {q(dest + '/repo')} && "
        + toolkit_setup(runner["env_vars"]["ASCEND_SET_ENV_PATH"])
        + f"export {exported} && "
        + pythonpath_export(node)
        + f"python3 -u -m tests.integration_tests.tools.lite_actions.entrypoint verify --test-id {q(test_case)} --output-dir {q(dest + '/output')} > {q(dest + '/verify.log')} 2>&1; "
        + f"rc=$?; if test $rc -ne 0; then cat {q(dest + '/verify.log')} >> {q(dest + '/run.log')}; fi; exit $rc"
    )
    try:
        return ssh(node["ssh"], command, timeout=timeout, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 124


def run(
    case: dict,
    sha: str,
    stamp: str,
    *,
    test_case: str,
    remote_dir: str | None = None,
    root: Path = ROOT,
) -> int:
    # stamp is the internal immutable GitHub run identity used for safe process
    # termination; remote_dir is only the operator-facing folder name.
    remote_dir = remote_dir if remote_dir is not None else stamp
    if (
        not STAMP.fullmatch(stamp)
        or not SHA.fullmatch(sha)
        or not STAMP.fullmatch(remote_dir)
        or not SELECTOR.fullmatch(test_case)
    ):
        raise ValueError("unsafe run identifier / commit / execution directory")
    pools = execution_pools(root, case)
    pool = pools[case["pool"]]
    validate_allocation(case, pools, case["allocation"], include_paused=True)
    nodes = allocations(case, pools)
    with tempfile.TemporaryDirectory(prefix="lite-ci-stage-") as tmp:
        archive = resolve_run_archive(
            {"_ci_execution_sha": sha}, Path(tmp), case=case, default_repo=MODEL_REPO
        )
        runner = {
            "kind": case.get("kind"),
            "mode": "single" if len(nodes) == 1 else "distributed",
            "env_vars": case["verified_env"],
            "runtime_env": dict(pool.get("runtime_env") or {}),
            "LITE_CI_MASTER_PORT": case.get("master_port", 16000),
            "LITE_CI_HCCL_IF_BASE_PORT": case.get("hccl_if_base_port", 20000),
            "LITE_CI_HCCL_HOST_PORT_RANGE": case.get(
                "hccl_host_port_range", "24000-24063"
            ),
            "LITE_CI_HCCL_NPU_PORT_RANGE": case.get(
                "hccl_npu_port_range", "28000-28063"
            ),
        }
        dirs = {}
        with ThreadPoolExecutor(max_workers=len(nodes)) as executor:
            futures = {
                executor.submit(
                    stage,
                    node,
                    f"{stage_root_for(pool, node)}/{remote_dir}",
                    archive,
                    sha,
                    test_case,
                ): node
                for node in nodes
            }
            errors = []
            for future in as_completed(futures):
                node = futures[future]
                try:
                    dirs[node["host_id"]] = future.result()
                except Exception as exc:
                    errors.append(node["host_id"])
                    detail = " ".join(
                        line.strip()
                        for line in sanitized_lines([f"{type(exc).__name__}: {exc}"])
                        if line.strip()
                    )[:200]
                    print(f"STAGING_ERROR host={node['host_id']} {detail}", flush=True)
            if errors:
                raise RuntimeError(f"staging failed: {errors}")
    if case.get("native_source"):
        from ci_core.config import deployment
        from ci_core.egress_policy import Egress
        from ci_core.github import GitHubClient, authorization
        from ci_core.github_source import check_current

        worker, cfg = deployment()
        check_current(
            GitHubClient(authorization(), MODEL_REPO, policy=Egress(worker, cfg)),
            case["native_source"],
            check_run=True,
        )
    # Reclaim preemptible nodes and verify wait-only nodes RIGHT AFTER source
    # staging completes so external auto-restart loops have virtually zero window
    # to re-occupy NPUs before rank dispatch.
    from ci_core.executor import remote_preflight

    remote_preflight(
        case,
        pools,
        ascend_env=case["verified_env"]["ASCEND_SET_ENV_PATH"],
        evidence=sys.stdout,
        prepare_nodes=False,
    )
    print(RANK_DISPATCH_MARKER, flush=True)
    # Preserve a trusted log locator if cancellation interrupts the rank wait.
    # A normal multi-node failure replaces this with the failing node below.
    print(f"RESULT_HOST: {nodes[0]['ssh']}", flush=True)
    print(f"RESULT_LOG: {dirs[nodes[0]['host_id']]}/run.log", flush=True)
    results = {}
    first_error: tuple[str, int] | None = None

    def terminated(signum: int, _frame: object) -> None:
        raise KeyboardInterrupt(f"dispatcher signal {signum}; cancel owned ranks")

    previous_term = signal.signal(signal.SIGTERM, terminated)
    try:
        with ThreadPoolExecutor(max_workers=len(nodes)) as executor:
            futures = {}
            for node in nodes:
                dest = dirs[node["host_id"]]
                cmd = remote_command(
                    node,
                    nodes,
                    runner,
                    dest,
                    stamp,
                    case["timeout_seconds"] - 120,
                    test_case,
                    lease_id=case.get("lease_id"),
                    lease_dir=case.get("remote_lease_dir"),
                )
                futures[
                    executor.submit(
                        ssh,
                        node["ssh"],
                        cmd,
                        timeout=case["timeout_seconds"] - 30,
                        check=False,
                        multiplex=False,
                    )
                ] = node
            try:
                for future in as_completed(futures):
                    node = futures[future]
                    try:
                        outcome = future.result()
                        rc = outcome.returncode
                    except (OSError, subprocess.TimeoutExpired):
                        rc = 124
                    results[node["host_id"]] = rc
                    print(f"NODE_EXIT: {node['host_id']}={rc}", flush=True)
                    if rc != 0 and first_error is None:
                        first_error = (node["host_id"], rc)
                        # An early rank failure can leave other nodes blocked in
                        # HCCL indefinitely. Stop siblings immediately, do not
                        # wait for their SSH timeouts to finish.
                        pending = [
                            other for other in nodes if other["host_id"] not in results
                        ]
                        if pending:
                            with ThreadPoolExecutor(
                                max_workers=len(pending)
                            ) as cleaner:
                                list(
                                    cleaner.map(
                                        lambda other: cancel(
                                            other, dirs[other["host_id"]], stamp
                                        ),
                                        pending,
                                    )
                                )
            except BaseException:
                # Cleanup begins BEFORE the thread pool waits for SSH clients.
                # Parallel SSH cancellation bounds eight-node cleanup latency.
                with ThreadPoolExecutor(max_workers=len(nodes)) as cleaners:
                    list(
                        cleaners.map(
                            lambda node: cancel(node, dirs[node["host_id"]], stamp),
                            nodes,
                        )
                    )
                raise
    finally:
        signal.signal(signal.SIGTERM, previous_term)
    if any(rc for rc in results.values()):
        for node in nodes:
            if results.get(node["host_id"]) in (124, 255):
                cancel(node, dirs[node["host_id"]], stamp)
    rc = first_error[1] if first_error else 0
    if rc == 0:
        rc = verify(
            nodes,
            runner,
            posixpath.dirname(dirs[nodes[0]["host_id"]]),
            min(360, case["timeout_seconds"] // 5),
            test_case,
        )
    # Dispatcher's log selector chooses a success/error excerpt from this path.
    failed = next(
        (n for n in nodes if first_error and n["host_id"] == first_error[0]), nodes[0]
    )
    path = dirs[failed["host_id"]] + "/run.log"
    print(f"RESULT_HOST: {failed['ssh']}", flush=True)
    print(f"RESULT_LOG: {path}", flush=True)
    print(f"RESULT_EXIT_CODE: {rc}", flush=True)
    return rc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case-file", required=True)
    parser.add_argument("--test-id", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--stamp", required=True)
    parser.add_argument("--remote-dir", required=True)
    parser.add_argument("--lease-id", default=None)
    parser.add_argument("--lease-dir", default=None)
    parser.add_argument("--prelaunch-busy-file", type=Path)
    args = parser.parse_args()
    case = json.loads(Path(args.case_file).read_text())
    if args.lease_id:
        case["lease_id"] = args.lease_id
    if args.lease_dir:
        case["remote_lease_dir"] = args.lease_dir
    if not case.get("enabled") or not SELECTOR.fullmatch(args.test_id):
        raise ValueError("disabled or invalid test")
    from ci_core.resources import port_profile

    validate_allocation(
        case, execution_pools(ROOT, case), case["allocation"], include_paused=True
    )
    approved = port_profile(case["port_slot"])
    if any(case.get(field) != value for field, value in approved.items()):
        raise ValueError("allocation/port lease mismatch")
    print("CASE_START " + args.test_id, flush=True)
    from ci_core.executor import ExternalNpuOccupancy

    try:
        rc = run(
            case,
            args.sha,
            args.stamp,
            test_case=args.test_id,
            remote_dir=args.remote_dir,
        )
    except ExternalNpuOccupancy as exc:
        if args.prelaunch_busy_file is None:
            raise
        args.prelaunch_busy_file.write_text("prelaunch busy\n")
        print(f"PRELAUNCH_BUSY: {exc}", flush=True)
        return PRELAUNCH_BUSY_EXIT
    print(
        f"CASE_RESULT {args.test_id} {'PASS' if rc == 0 else 'FAIL'} {rc}", flush=True
    )
    return rc


if __name__ == "__main__":
    sys.exit(main())
