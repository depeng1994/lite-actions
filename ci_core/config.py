"""Trusted worker ownership, canonical nodes, and existing-container bindings."""

import datetime as dt
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path

from ci_core.contract import (
    CLI_FORBIDDEN_ENV_KEYS,
    CLI_IMAGE_REF,
    CLI_USER,
    parse_worker_identity,
    validate_env_map,
)
from ci_core.permissions import NON_OWNER_WRITE_BITS
from ci_core.transport import run

# The workspace of a case is created below the stage root of its node, or else of its pool.
# A node keeps the lease files of its cases in the lease directory.
DEFAULT_STAGE_ROOT = "/var/lib/lite-actions/runs"
DEFAULT_STAGE_RETENTION_DAYS = 3
LEASE_ROOT = "/run/lite-actions-leases"
_STAGE_ROOT = re.compile(r"/[A-Za-z0-9_./-]{1,200}")
_RESERVED_RUNTIME_ENV_KEYS = CLI_FORBIDDEN_ENV_KEYS | frozenset(
    {
        "ASCEND_RT_VISIBLE_DEVICES",
        "ASCEND_SET_ENV_PATH",
        "CKPT_SAVE_LOAD_PATH",
        "GLOO_SOCKET_IFNAME",
        "HCCL_IF_IP",
        "HCCL_SOCKET_IFNAME",
        "LITE_CI_JOB_ID",
        "NGPU",
        "NNODES",
        "NODE_IPS",
        "NODE_RANK",
    }
)
SCHEDULING_MODES = (
    "qrun",
    "draining_to_la",
    "lite-actions",
    "draining_to_qrun",
    "manual",
    "draining_to_manual",
)
OBSERVE_ONLY_NODE_MODES = frozenset(
    {"qrun", "draining_to_la", "manual", "draining_to_manual"}
)
# Runs as the user of the container. A directory that does not exist yet counts as writable
# when its nearest existing ancestor can create it.
WRITABLE_CHECK = """import os, sys
for path in sys.argv[1:]:
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    if not (os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK)):
        print(path)
        sys.exit(3)
"""


def node_scheduling_mode(pool, node):
    """Resolve effective node scheduling mode from pool/node scheduling_mode."""
    mode = node.get("scheduling_mode") or pool.get("scheduling_mode")
    if mode is not None:
        return mode
    return "qrun" if pool.get("observe_only") else "lite-actions"


def validate_stage_root(value, context="pool"):
    """An absolute path without an empty, current or parent component."""
    if not isinstance(value, str) or "//" in value:
        raise ValueError(f"invalid {context} stage_root")
    root = value.rstrip("/")
    if not _STAGE_ROOT.fullmatch(root) or any(
        part in ("", ".", "..") for part in root.split("/")[1:]
    ):
        raise ValueError(f"invalid {context} stage_root")
    return root


def resolve_stage_root(pool, node=None, *, fallback=DEFAULT_STAGE_ROOT):
    """The stage root that the node of a pool keeps the workspaces of its cases below."""
    return validate_stage_root(
        (node or {}).get("stage_root") or (pool or {}).get("stage_root") or fallback,
        "stage_root",
    )


def _validate_scope_fields(obj, context, *, observe_only=False, is_pool=False):
    if "qrun_policy" in obj:
        _validate_qrun_policy(obj["qrun_policy"], context)
    if "qrun_only" in obj and type(obj["qrun_only"]) is not bool:
        raise ValueError(f"{context} qrun_only must be a boolean")
    if "scheduling_mode" in obj:
        mode = obj["scheduling_mode"]
        if not isinstance(mode, str) or mode not in SCHEDULING_MODES:
            raise ValueError(f"invalid {context} scheduling_mode")
        if observe_only:
            if is_pool and mode != "qrun":
                raise ValueError("observe_only pool cannot leave qrun scheduling_mode")
            if not is_pool and mode not in OBSERVE_ONLY_NODE_MODES:
                raise ValueError(
                    "observe_only node cannot enter lite-actions scheduling_mode"
                )
    if "stage_root" in obj:
        validate_stage_root(obj["stage_root"], context)
    if "assets_group" in obj:
        if not isinstance(obj["assets_group"], str) or not ASSETS_GROUP_RE.fullmatch(
            obj["assets_group"]
        ):
            raise ValueError(f"invalid {context} assets_group")
    if is_pool:
        if "stage_min_free_gb" in obj and (
            type(obj["stage_min_free_gb"]) is not int or obj["stage_min_free_gb"] < 0
        ):
            raise ValueError(f"invalid {context} stage_min_free_gb")
        if "stage_retention_days" in obj and (
            type(obj["stage_retention_days"]) is not int
            or obj["stage_retention_days"] < 1
        ):
            raise ValueError(f"invalid {context} stage_retention_days")
        if "runtime_env" in obj:
            validate_env_map(
                obj["runtime_env"],
                context=f"{context} runtime_env",
                reserved=_RESERVED_RUNTIME_ENV_KEYS,
            )
        if "agent_runtime" in obj:
            _validate_agent_runtime(obj["agent_runtime"], context)


def remote_lease_dir(explicit: str | None = None) -> str:
    raw = (
        explicit
        if explicit is not None
        else os.environ.get("LITE_ACTIONS_REMOTE_LEASE_DIR", "")
    ).strip() or LEASE_ROOT
    if (
        not raw.startswith("/")
        or ".." in Path(raw).parts
        or not re.fullmatch(r"/[A-Za-z0-9_./-]{1,240}", raw)
    ):
        raise ValueError("unsafe remote lease directory")
    return raw


def format_pools(pools):
    text = json.dumps(pools, indent=2) + "\n"
    return re.sub(
        r'("(?:device_ids|devices)"\s*:\s*)(\[[^\]]*\])',
        lambda match: match[1] + json.dumps(json.loads(match[2])),
        text,
    )


def legacy_reclaim(pool, node):
    """Preserve the existing Yellow A5 reclaim path for unmodified nodes."""
    return (
        pool.get("owner") == "yellow"
        and pool.get("type") == "ascend-a5"
        and "occupancy_policy" not in node
    )


def node_preempts(pool, node):
    policy = node.get("occupancy_policy", "inherit")
    if policy not in ("inherit", "wait", "preempt") or (
        policy == "inherit" and "occupancy_policy" in node
    ):
        raise ValueError("invalid node occupancy policy")
    reclaim = (
        pool.get("force_reclaim", False) if policy == "inherit" else policy == "preempt"
    )
    expected = {"ascend-a3": "card-die", "ascend-a5": "card"}
    kind = pool.get("type")
    if reclaim and (
        kind not in ("ascend-a3", "ascend-a5")
        or expected[kind] != pool.get("process_indexing")
    ):
        raise ValueError("preemption requires a verified NPU process index")
    if reclaim and not legacy_reclaim(pool, node):
        devices = node.get("device_ids")
        if (
            not isinstance(node.get("machine_fingerprint"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", node["machine_fingerprint"])
            or not isinstance(devices, list)
            or not devices
            or any(type(d) is not int or d < 0 for d in devices)
            or len(set(devices)) != len(devices)
        ):
            raise ValueError(
                "node preemption requires host fingerprint and device list"
            )
    return reclaim


def load(root, worker):
    zone = parse_worker_identity(worker)["zone"]
    workers = json.loads((root / "config/workers.json").read_text())
    pools = json.loads((root / "config/pools.json").read_text())
    if zone not in workers or not workers[zone].get("enabled"):
        raise ValueError("unknown/disabled worker")
    validate_pools(pools, workers)
    return workers, pools


AGENT_RUNTIME_KEYS = frozenset({"user", "default_image_ref", "build_args"})


def _validate_agent_runtime(raw, context):
    if not isinstance(raw, dict) or not raw or set(raw) - AGENT_RUNTIME_KEYS:
        raise ValueError(f"invalid {context} agent_runtime")
    user = raw.get("user")
    if not isinstance(user, str) or not CLI_USER.fullmatch(user):
        raise ValueError(f"invalid {context} agent_runtime user")
    if "default_image_ref" in raw:
        ref = raw["default_image_ref"]
        if (
            not isinstance(ref, str)
            or len(ref) > 512
            or not CLI_IMAGE_REF.fullmatch(ref)
        ):
            raise ValueError(f"invalid {context} agent_runtime default_image_ref")
    if "build_args" in raw:
        validate_env_map(
            raw["build_args"],
            context=f"{context} agent_runtime build_args",
        )


DEFAULT_TIMEOUT_LIMIT_MINUTES = 30
MAX_TIMEOUT_MINUTES = 1440


def _validate_qrun_policy(policy, context):
    if not isinstance(policy, dict) or set(policy) - {
        "day_timeout_min",
        "night_timeout_min",
        "night_start_hour",
        "night_end_hour",
    }:
        raise ValueError(f"invalid {context} qrun_policy")
    required = {
        "day_timeout_min",
        "night_timeout_min",
        "night_start_hour",
        "night_end_hour",
    }
    if set(policy) != required:
        raise ValueError(f"incomplete {context} qrun_policy")
    for key in ("day_timeout_min", "night_timeout_min"):
        val = policy[key]
        if type(val) is not int or not 1 <= val <= MAX_TIMEOUT_MINUTES:
            raise ValueError(f"invalid {context} qrun_policy {key}")
    for key in ("night_start_hour", "night_end_hour"):
        val = policy[key]
        if type(val) is not int or not 0 <= val <= 23:
            raise ValueError(f"invalid {context} qrun_policy {key}")


def effective_timeout_limit_minutes(policy, now=None) -> int:
    """Resolve effective busy/idle timeout ceiling (minutes) in Asia/Shanghai (UTC+8).

    Idle window: daily [night_start_hour, night_end_hour) and all day Sunday.
    If night_start_hour == night_end_hour, full week uses busy timeout (day_timeout_min).
    """
    if not isinstance(policy, dict):
        return DEFAULT_TIMEOUT_LIMIT_MINUTES
    day_min = policy.get("day_timeout_min")
    night_min = policy.get("night_timeout_min")
    start_h = policy.get("night_start_hour")
    end_h = policy.get("night_end_hour")
    if (
        type(day_min) is not int
        or not 1 <= day_min <= MAX_TIMEOUT_MINUTES
        or type(night_min) is not int
        or not 1 <= night_min <= MAX_TIMEOUT_MINUTES
        or type(start_h) is not int
        or not 0 <= start_h <= 23
        or type(end_h) is not int
        or not 0 <= end_h <= 23
    ):
        return DEFAULT_TIMEOUT_LIMIT_MINUTES
    if start_h == end_h:
        return day_min
    ts = time.time() if now is None else float(now)
    current = dt.datetime.fromtimestamp(ts, dt.timezone(dt.timedelta(hours=8)))
    if current.weekday() == 6:
        return night_min
    hour = current.hour
    is_idle = (
        start_h <= hour < end_h
        if start_h < end_h
        else (hour >= start_h or hour < end_h)
    )
    return night_min if is_idle else day_min


ASSETS_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
DEFAULT_NODE_CAPABILITIES = ("train", "npu_smoke", "cli")
ALLOWED_NODE_CAPABILITIES = frozenset(DEFAULT_NODE_CAPABILITIES)


def summarize_allocation_assets_group(allocation, pool) -> str | None:
    """Summarize configured assets_group across allocated hosts (single tag or 'mixed')."""
    if not allocation or not isinstance(pool, dict):
        return None
    pool_group = pool.get("assets_group")
    by_host = {node["host_id"]: node for node in pool.get("nodes", [])}
    unique = {
        group
        for entry in allocation
        if (host_id := entry.get("host_id"))
        and isinstance(
            group := by_host.get(host_id, {}).get("assets_group") or pool_group, str
        )
        and group
    }
    if not unique:
        return None
    return next(iter(unique)) if len(unique) == 1 else "mixed"


def validate_pools(pools, workers):
    if not isinstance(pools, dict) or len(pools) > 32:
        raise ValueError("invalid Pools document")
    seen = {}
    fingerprints = {}
    for pool in pools.values():
        if "default_docker" in pool and (
            not isinstance(pool["default_docker"], str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", pool["default_docker"])
        ):
            raise ValueError("invalid pool default_docker")
        if "paused" in pool and pool["paused"] is not True:
            raise ValueError("paused must be true when specified")
        if "observe_only" in pool and type(pool["observe_only"]) is not bool:
            raise ValueError("observe_only must be a boolean")
        if pool.get("observe_only") and pool.get("enabled") is not False:
            raise ValueError("observe_only pool must have enabled=false")
        if "visibility" in pool and pool["visibility"] not in {
            "public",
            "authenticated",
        }:
            raise ValueError("invalid pool visibility")
        _validate_scope_fields(
            pool, "pool", observe_only=bool(pool.get("observe_only")), is_pool=True
        )
        if pool.get("owner") not in workers:
            raise ValueError("unknown pool owner")
        reclaim = pool.get("force_reclaim", False)
        if type(reclaim) is not bool:
            raise ValueError("force_reclaim must be a boolean")
        for node in pool["nodes"]:
            if "paused" in node and node["paused"] is not True:
                raise ValueError("paused must be true when specified")
            _validate_scope_fields(
                node, "node", observe_only=bool(pool.get("observe_only"))
            )
            for group in node.get("allocation_groups", []):
                if "paused" in group and group["paused"] is not True:
                    raise ValueError("paused must be true when specified")
            node_preempts(pool, node)
            pythonpath = node.get("pythonpath")
            if pythonpath is not None and (
                not isinstance(pythonpath, str)
                or not pythonpath.startswith("/")
                or any(c in pythonpath for c in ":\r\n\0")
            ):
                raise ValueError(
                    "node pythonpath must be one absolute dependency directory"
                )
            capabilities = node.get("capabilities", list(DEFAULT_NODE_CAPABILITIES))
            if (
                not isinstance(capabilities, list)
                or any(
                    not isinstance(k, str) or k not in ALLOWED_NODE_CAPABILITIES
                    for k in capabilities
                )
                or len(capabilities) != len(set(capabilities))
            ):
                raise ValueError("invalid node capabilities")
            ident = node["host_id"]
            if not re.fullmatch(
                r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}:[1-9][0-9]{0,4}", ident
            ):
                raise ValueError("canonical node must be IPv4:port")
            import ipaddress

            address, port = ident.rsplit(":", 1)
            ipaddress.ip_address(address)
            if int(port) > 65535:
                raise ValueError("invalid node port")
            if ident in seen:
                raise ValueError("duplicate physical node")
            seen[ident] = pool["owner"]
            fp = node.get("machine_fingerprint")
            if fp:
                if fp in fingerprints:
                    raise ValueError("duplicate physical fingerprint")
                fingerprints[fp] = ident


def checked_pools(document, workers):
    config_json = document.get("config_json")
    pools = document["pools"]
    if config_json is None:
        config_json = json.dumps(pools, ensure_ascii=False, separators=(",", ":"))
    if (
        not isinstance(config_json, str)
        or hashlib.sha256(config_json.encode()).hexdigest() != document.get("sha256")
        or json.loads(config_json) != pools
    ):
        raise ValueError("POOLS_SHA256_MISMATCH")
    validate_pools(pools, workers)
    return pools


def load_active_pools(root, worker, state_dir=None):
    identity = parse_worker_identity(worker)
    zone = identity["zone"]
    override_pools = (
        os.environ.get("LITE_ACTIONS_ACTIVE_POOLS_PATH", "").strip()
        if identity["is_test"]
        else ""
    )
    directory = Path(
        state_dir or os.environ.get("LITE_ACTIONS_STATE_DIR") or (root / "state")
    )
    path = Path(override_pools) if override_pools else (directory / "pools-active.json")
    if not path.exists():
        workers, pools = load(root, worker)
        return workers, pools, 0
    workers = json.loads((root / "config/workers.json").read_text())
    if zone not in workers or not workers[zone].get("enabled"):
        raise ValueError("unknown/disabled worker")
    document = json.loads(path.read_text())
    revision = document.get("revision")
    if type(revision) is not int or revision < 1:
        raise ValueError("INVALID_POOLS_REVISION")
    return workers, checked_pools(document, workers), revision


def execution_pools(root, case):
    if "pools_snapshot" in case:
        return case["pools_snapshot"]
    return json.loads((root / "config/pools.json").read_text())


def _run_node_probe(host, script, *, timeout=45, check=True):
    """Run one read-only container check with retries on transient SSH failure."""
    import time

    for attempt, delay in enumerate((3, 6, 12, 0)):
        try:
            result = run(host, script, timeout=timeout, check=check)
        except subprocess.TimeoutExpired:
            if attempt == 3:
                raise
            time.sleep(delay)
        except RuntimeError as exc:
            if attempt == 3 or "exit=255" not in str(exc):
                raise
            time.sleep(delay)
        else:
            # A caller that reads the exit code itself still gets a lost connection tried again.
            if check or result.returncode != 255 or attempt == 3:
                return result
            time.sleep(delay)


def execution_node(
    node, environment, *, start_if_stopped=False, on_event=None, stage_root=None
):
    """Resolve a pinned container; only execution preparation may start it."""
    host = node["ssh"]
    target = f"host={node.get('host_id', host)} environment={environment}"
    # A caller that knows the pool of the case names its stage root; the node decides otherwise.
    checked_stage_root = (
        validate_stage_root(stage_root, "stage_root")
        if stage_root is not None
        else resolve_stage_root(None, node)
    )
    env = node.get("environments", {}).get(environment)
    if not env or not all(
        env.get(k) for k in ("container_id", "image_id", "image_ref")
    ):
        raise ValueError(f"CONTAINER_BINDING_MISSING {target}")
    container = env["container_id"]
    if not re.fullmatch(r"[a-f0-9]{64}", container):
        raise ValueError(f"container must be pinned by ID: {target}")
    target = f"{target} id={container[:12]}"
    script = (
        'docker inspect --format \'{"Name":{{json .Name}},"Id":{{json .Id}},"Image":{{json .Image}},"State":{"Running":{{json .State.Running}},"Status":{{json .State.Status}}}}\' '
        + container
    )

    def inspect():
        try:
            data = json.loads(_run_node_probe(host, script, timeout=45).stdout)
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(
                f"CONTAINER_INSPECT_FAILED {target} error={type(exc).__name__}: {str(exc)[:80]}"
            ) from exc
        state = data.get("State", {})
        label = (
            f"host={node.get('host_id', host)} id={container[:12]} "
            f"name={str(data.get('Name', '?'))[:60]!r} "
            f"status={state.get('Status', 'unknown')} running={state.get('Running')}"
        )
        if data.get("Id") != container:
            raise ValueError(
                f"CONTAINER_IDENTITY_MISMATCH {label} actual_id={data.get('Id')}"
            )
        if data.get("Image") != env["image_id"]:
            raise ValueError(
                f"CONTAINER_IMAGE_MISMATCH {label} "
                f"expected={env['image_id'][:19]} actual={str(data.get('Image'))[:19]}"
            )
        return state, label

    def emit(event, label):
        message = f"{event} {label}"
        logging.info("%s", message)
        if on_event is not None:
            on_event(message)

    state, label = inspect()
    import shlex

    try:
        actual = _run_node_probe(
            host,
            "docker image inspect --format '{{.Id}}' " + shlex.quote(env["image_ref"]),
            timeout=45,
        ).stdout.strip()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(
            f"IMAGE_TAG_INSPECT_FAILED {label} error={type(exc).__name__}: {str(exc)[:80]}"
        ) from exc
    if actual != env["image_id"]:
        raise ValueError(
            f"IMAGE_TAG_CHANGED {label} "
            f"expected={env['image_id'][:19]} actual={actual[:19]}"
        )
    if state.get("Running") is not True:
        if not start_if_stopped or state.get("Running") is not False:
            raise ValueError(f"CONTAINER_NOT_RUNNING {label}")
        emit("CONTAINER_START", label)
        try:
            run(host, "docker start " + container, timeout=90)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(
                f"CONTAINER_START_FAILED {label} error={type(exc).__name__}: {str(exc)[:80]}"
            ) from exc
        state, label = inspect()
        if state.get("Running") is not True:
            raise ValueError(f"CONTAINER_NOT_RUNNING_AFTER_START {label}")
        emit("CONTAINER_START_OK", label)
    execution_ssh = host + "/" + container
    # One read-only round trip: the user of the container has to be able to create the workspace
    # and the lease files. A node that cannot do so fails here, before it is admitted.
    probe = "python3 -c " + shlex.quote(WRITABLE_CHECK)
    for path in (checked_stage_root, remote_lease_dir()):
        probe += " " + shlex.quote(path)
    try:
        result = _run_node_probe(execution_ssh, probe, timeout=45, check=False)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(
            f"CONTAINER_EXEC_CHECK_FAILED {label} error={type(exc).__name__}: {str(exc)[:80]}"
        ) from exc
    # The check itself names the directory it cannot use; any other exit code comes from SSH,
    # docker or the missing interpreter of the container.
    if result.returncode == 3:
        raise ValueError(
            f"CONTAINER_DIRECTORIES_NOT_WRITABLE {label} "
            f"path={result.stdout.strip()[:180]}"
        )
    if result.returncode:
        raise RuntimeError(
            f"CONTAINER_EXEC_CHECK_FAILED {label} exit={result.returncode}"
        )
    if start_if_stopped:
        emit("CONTAINER_READY", f"{label} image={env['image_id'][:19]}")
    return {**node, "ssh": execution_ssh}


class PoolDefaultError(ValueError):
    """A missing or ambiguous deployment-owned container binding."""


def resolve_pool_default_docker(pool, *, kind):
    if "default_docker" in pool:
        return pool["default_docker"]
    bindings = {
        name
        for node in pool["nodes"]
        if not node.get("paused")
        and not node.get("probe_unavailable")
        and kind in node.get("capabilities", list(DEFAULT_NODE_CAPABILITIES))
        and any(
            group.get("verified")
            and not group.get("paused")
            and not group.get("probe_unavailable")
            for group in node.get("allocation_groups", [])
        )
        for name, binding in node.get("environments", {}).items()
        if binding
    }
    if len(bindings) != 1:
        raise PoolDefaultError(
            "DEFAULT_DOCKER_AMBIGUOUS" if bindings else "CONTAINER_BINDING_MISSING"
        )
    return next(iter(bindings))


def runtime_case(item, pools, worker):
    identity = parse_worker_identity(worker)
    if "worker" in item and item["worker"] != worker:
        raise ValueError("CASE_WORKER_MISMATCH")
    pool = pools.get(item["target_pool"])
    if not pool:
        raise ValueError("UNKNOWN_POOL")
    if pool["owner"] != identity["zone"]:
        raise ValueError("POOL_OWNER_MISMATCH")
    docker = item["docker"]
    agent_runtime = pool.get("agent_runtime")
    use_agent_runtime = (
        docker is None
        and item["kind"] not in {"worker_probe", "cli"}
        and isinstance(agent_runtime, dict)
    )
    if (
        docker is None
        and item["kind"] not in {"worker_probe", "cli"}
        and not use_agent_runtime
    ):
        docker = resolve_pool_default_docker(pool, kind=item["kind"])
    case = dict(
        name=item["case_id"],
        pool=item["target_pool"],
        resources=item["resources"],
        enabled=True,
        docker=docker,
        kind=item["kind"],
        timeout_seconds=item["execution_timeout_seconds"] + 780,
        execution_timeout_seconds=item["execution_timeout_seconds"],
        force_reclaim=pool.get("force_reclaim", False),
    )
    if use_agent_runtime:
        case["agent_runtime"] = dict(agent_runtime)
    if item["kind"] == "cli":
        case["cli"] = item["cli"]
    return case


def identify_worker(addresses, assigned, asserted=None):
    """Derive the role from exact host IPv4s; never infer it from network reachability."""
    from ipaddress import IPv4Address

    if set(assigned) != {"blue", "yellow"} or len(set(assigned.values())) != 2:
        raise ValueError("WORKER_IDENTITY_CONFIG_INVALID")
    for ip in assigned.values():
        if not isinstance(ip, str) or str(IPv4Address(ip)) != ip:
            raise ValueError("WORKER_IDENTITY_CONFIG_INVALID")
    expected_zone = None
    if asserted is not None:
        expected_zone = parse_worker_identity(asserted)["zone"]
    matched = [w for w, ip in assigned.items() if ip in addresses]
    if len(matched) != 1 or expected_zone is not None and expected_zone != matched[0]:
        raise ValueError("WORKER_IDENTITY_MISMATCH")
    return asserted if asserted is not None else matched[0]


def deployment(asserted=None):
    """Read operator-owned configuration before any provider credentials or HTTP."""
    import os
    import stat
    import subprocess
    from pathlib import Path

    path = Path("/etc/lite-actions/deployment.json")
    for parent in path.parents:
        st = parent.lstat()
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != 0
            or st.st_mode & NON_OWNER_WRITE_BITS
        ):
            raise ValueError("UNTRUSTED_DEPLOYMENT_DIRECTORY")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        data = f.read(65537) if stat.S_ISREG(st.st_mode) else b""
        if (
            not data
            or len(data) > 65536
            or st.st_uid != 0
            or st.st_mode & NON_OWNER_WRITE_BITS
        ):
            raise ValueError("UNTRUSTED_DEPLOYMENT_CONFIG")
    from ci_core.registry import _unique

    doc = json.loads(data, object_pairs_hook=_unique)
    locals_ = json.loads(
        subprocess.check_output(["ip", "-j", "-4", "address", "show"], timeout=5)
    )
    ips = {
        a["local"]
        for link in locals_
        for a in link["addr_info"]
        if a.get("family") == "inet"
    }
    worker = identify_worker(ips, doc["addresses"], asserted)
    identity = parse_worker_identity(worker)
    zone = identity["zone"]
    is_test = identity["is_test"]
    cfg = doc["workers"][zone]
    if "control_center" in cfg:
        from ci_core.egress_policy import control_origin, control_proxy

        control = cfg["control_center"]
        if not isinstance(control, dict) or set(control) - {
            "url",
            "ci_reserve_bytes",
            "proxy",
        }:
            raise ValueError("INVALID_CONTROL_CENTER_CONFIG")
        control_origin(control.get("url", ""))
        if "proxy" in control:
            control_proxy(control["proxy"])
        reserve = control.get("ci_reserve_bytes", 262144)
        if type(reserve) is not int or reserve < 0:
            raise ValueError("INVALID_CONTROL_CENTER_RESERVE")
    zone_state = Path(cfg["state_dir"])
    if is_test:
        raw_state = os.environ.get("LITE_ACTIONS_STATE_DIR", "").strip()
        if not raw_state:
            raise ValueError("STATE_OWNER_MISMATCH")
        state = Path(raw_state)
        if not state.is_absolute() or state.resolve() != state or state == zone_state:
            raise ValueError("STATE_OWNER_MISMATCH")
    else:
        state = zone_state
        if (
            not state.is_absolute()
            or state.resolve() != state
            or Path(os.environ.get("LITE_ACTIONS_STATE_DIR", str(state))) != state
        ):
            raise ValueError("STATE_OWNER_MISMATCH")
    # Preprovision this marker even for a fresh worker. Never adopt an old directory by writing a marker at startup.
    if (
        not state.is_dir()
        or state.stat().st_uid not in {0, os.geteuid()}
        or state.stat().st_mode & NON_OWNER_WRITE_BITS
    ):
        raise ValueError("UNTRUSTED_STATE_DIRECTORY")
    owner = state / "worker-id"
    st = owner.lstat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid not in {0, os.geteuid()}
        or st.st_size > 64
        or st.st_mode & NON_OWNER_WRITE_BITS
        or owner.read_text().strip() != worker
    ):
        raise ValueError("STATE_OWNER_MISMATCH")
    if zone == "yellow" and (
        type(cfg.get("daily_upload_bytes")) is not int or cfg["daily_upload_bytes"] < 1
    ):
        raise ValueError("YELLOW_DAILY_QUOTA_REQUIRED")
    dbfile = state / "unified-jobs.sqlite"
    statefile = state / "unified-jobs.json"
    use_db = dbfile.exists()
    if use_db and statefile.exists():
        db_mtime = dbfile.stat().st_mtime_ns
        wal = Path(f"{dbfile}-wal")
        if wal.exists():
            db_mtime = max(db_mtime, wal.stat().st_mtime_ns)
        if statefile.stat().st_mtime_ns > db_mtime:
            use_db = False
    if use_db:
        import contextlib
        import sqlite3

        uri = f"{dbfile.resolve().as_uri()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        except sqlite3.OperationalError:
            conn = sqlite3.connect(str(dbfile), timeout=10.0)
            conn.execute("PRAGMA query_only = ON")
        with contextlib.closing(conn):
            mismatch = conn.execute(
                "SELECT 1 FROM jobs WHERE phase != 'REPORTED' AND worker != ? LIMIT 1",
                (worker,),
            ).fetchone()
            if mismatch is not None:
                raise ValueError("STATE_OWNER_MISMATCH")
    elif statefile.exists():
        from ci_core.job_state import _META

        records = json.loads(statefile.read_bytes(), object_pairs_hook=_unique)
        for key, record in records.items():
            if (
                key != _META
                and record.get("phase") != "REPORTED"
                and record.get("item", {}).get("worker") != worker
            ):
                raise ValueError("STATE_OWNER_MISMATCH")
    return worker, {
        **cfg,
        "state_dir": str(state),
        "zone_state_dir": str(zone_state),
        "zone": zone,
        "worker_id": worker,
        "is_test": is_test,
        "address": doc["addresses"][zone],
    }
