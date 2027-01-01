"""Independent Pull workers sharing one schedule/execute implementation."""

import hashlib
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path

from ci_core.config import (
    DEFAULT_NODE_CAPABILITIES,
    PoolDefaultError,
    effective_timeout_limit_minutes,
    load_active_pools,
    runtime_case,
    summarize_allocation_assets_group,
)
from ci_core.contract import (
    CLI_MAX_TIMEOUT_MINUTES,
    CLI_PROVIDER,
    LIFECYCLE_KINDS,
    PR_SMOKE_WORKFLOW,
    PRIVATE_REPOS,
    REPO,
    SELF_REPO,
    SELF_WORKFLOW,
    parse_plan,
    parse_worker_identity,
    polled_repositories,
)
from ci_core.executor import ExternalNpuOccupancy, execute
from ci_core.gitcode import RunChanged
from ci_core.job_state import (
    JobState,
    duration_sample_key,
    extract_pass_duration,
    ordered_queued,
)
from ci_core.permissions import DIAGNOSTIC_DIR_MODE, DIAGNOSTIC_FILE_MODE
from ci_core.plan import verify_definition
from ci_core.reporting import (
    body_for,
    post,
    progress,
    progress_body,
    report,
    result_sha,
)
from ci_core.resources import (
    ResourceBusy,
    reserve,
    reserve_host_budget,
    reserve_ports,
    resource_keys,
    shared_resource_lock_root,
)
from ci_core.scheduler import (
    busy_resources_for_pool,
    candidates,
    eligible_resource_keys,
    plan_head_reservation,
)
from ci_core.ssh_runner import (
    OffCardImageResolver,
    StageDiskLow,
    agent_prewarm,
    model_archive,
    prewarm_archive_cache,
    resolve_run_archive,
    stage_root_for,
)
from ci_core.worker_probe import probe as probe_worker


def _is_self_smoke(run):
    return (
        run.get("_ci_provider", "github") == "github"
        and run.get("_ci_repo") == SELF_REPO
        and run.get("path") == f".github/workflows/{SELF_WORKFLOW}"
    )


def _is_pr_smoke(run):
    return (
        run.get("_ci_provider", "github") == "github"
        and run.get("_ci_repo") == SELF_REPO
        and run.get("path") == f".github/workflows/{PR_SMOKE_WORKFLOW}"
    )


def _effective_image(item, record=None, *, plan=None):
    """Resolve effective CI image descriptor: case `image` overrides `plan.image`."""
    if isinstance(item, dict) and item.get("image") is not None:
        return item["image"]
    if isinstance(record, dict) and record.get("plan_image") is not None:
        return record["plan_image"]
    if isinstance(plan, dict) and plan.get("image") is not None:
        return plan["image"]
    return None


def task_key(run, item):
    provider = run.get("_ci_provider", "github")
    prefix = f"{provider}:" if provider != "github" else ""
    dispatch = f":{run['_ci_dispatch_id']}" if run.get("_ci_dispatch_id") else ""
    return f"{prefix}{run.get('_ci_repo', REPO)}:{run['id']}:{run.get('run_attempt', 1)}{dispatch}:{item['case_id']}"


def _needs_source_freshness(run):
    return run.get("_ci_provider") == "gitcode" or bool(run.get("_ci_source"))


def run_key(run):
    return (
        run.get("_ci_provider", "github"),
        run.get("_ci_repo", REPO),
        run["id"],
        run.get("run_attempt", 1),
        run.get("_ci_dispatch_id"),
    )


def _filter_pool_nodes(case, pools, *, include_paused=False, limit=1):
    if not candidates(case, pools, include_paused=include_paused, limit=1):
        raise ValueError("NO_VERIFIED_TOPOLOGY")
    pool_name = case["pool"]
    pool = pools[pool_name]
    kind = case.get("kind", "train")
    capable_nodes = [
        n
        for n in pool["nodes"]
        if kind in n.get("capabilities", list(DEFAULT_NODE_CAPABILITIES))
    ]
    target_pools = {pool_name: {**pool, "nodes": capable_nodes}}
    docker = case.get("docker")
    sample = candidates(
        case,
        target_pools,
        include_paused=include_paused,
        limit=1 if docker else limit,
    )
    if not sample:
        raise ValueError("NO_CAPABLE_TOPOLOGY")
    if docker:
        env_nodes = [n for n in capable_nodes if n.get("environments", {}).get(docker)]
        target_pools = {pool_name: {**pool, "nodes": env_nodes}}
        sample = candidates(
            case, target_pools, include_paused=include_paused, limit=limit
        )
        if not sample:
            raise ValueError("CONTAINER_BINDING_MISSING")
    return target_pools, sample


def eligible_topologies(
    case, pools, *, include_paused=False, exclude_resources=(), limit=None
):
    target_pools, sample = _filter_pool_nodes(
        case,
        pools,
        include_paused=include_paused,
        limit=1 if exclude_resources else limit,
    )
    if not exclude_resources:
        return sample
    return candidates(
        case,
        target_pools,
        include_paused=include_paused,
        exclude_resources=exclude_resources,
        limit=limit,
    )


def queue_telemetry(worker, pools, records, quarantine):
    from ci_core.idle_probe import group_id

    zone = parse_worker_identity(worker)["zone"]
    blocked = set()
    if quarantine:
        for record in records.values():
            if record.get("quarantined"):
                blocked.update(resource_keys(record.get("allocation") or []))
    rows = {}
    indexes = {
        name: {
            group_id(name, node["host_id"], group["devices"]): idx
            for idx, (node, group) in enumerate(
                (node, group)
                for node in pool["nodes"]
                for group in node.get("allocation_groups", [])
            )
        }
        for name, pool in pools.items()
        if pool["owner"] == zone
    }
    for key, record in ordered_queued(records):
        item = record["item"]
        pool, kind = item["target_pool"], item["kind"]
        if kind not in {"train", "npu_smoke"}:
            continue
        queue = rows.setdefault((pool, kind), [])
        try:
            case = runtime_case(item, pools, worker)
            options = eligible_topologies(
                case, pools, exclude_resources=blocked, limit=64
            )
        except ValueError:
            options = []
        indices = [
            [
                indexes[pool][group_id(pool, host["host_id"], host["devices"])]
                for host in allocation
            ]
            for allocation in options
        ]
        queue.append(
            {
                "tid": hashlib.sha256(key.encode()).hexdigest()[:12],
                "pos": len(queue),
                "ix": indices,
            }
        )
    return rows


TRAIN_QUEUE_TIMEOUT_SECONDS = 72 * 3600
FRESHNESS_TTL_SECONDS = 60.0
PREWARM_NODE_LIMIT = 4
RESOURCE_EXECUTION_SLOTS = 32
BACKFILL_MAX_BYPASS = 3
BACKFILL_BUFFER_SECONDS = 120
BACKFILL_ESTIMATE_WINDOW = 10
BACKFILL_ESTIMATE_MIN_SAMPLES = 3
BACKFILL_ESTIMATE_PERCENTILE = 0.90
_IN_FLIGHT_PHASES = ("RESERVED", "STAGING", "RUNNING", "CLEANING")


def _set_case_timeout(case, target_seconds):
    if case["execution_timeout_seconds"] == target_seconds:
        return case
    updated = {
        **case,
        "execution_timeout_seconds": target_seconds,
        "timeout_seconds": target_seconds + 780,
    }
    if case.get("kind") == "cli" and isinstance(case.get("cli"), dict):
        updated["cli"] = {**case["cli"], "timeout_minute": max(1, target_seconds // 60)}
    return updated


def queue_timeout(kind):
    return {
        "train": TRAIN_QUEUE_TIMEOUT_SECONDS,
        "cli": TRAIN_QUEUE_TIMEOUT_SECONDS,
        "worker_probe": 3600,
        "test_worker_deploy": 3600,
        "test_worker_cleanup": 3600,
    }.get(kind)


class Router:
    def __init__(
        self,
        root,
        worker,
        client,
        author,
        *,
        deployment_config=None,
        broker_client=None,
    ):
        self.identity = parse_worker_identity(worker)
        self.zone = self.identity["zone"]
        self.is_test = self.identity["is_test"]
        self.broker = broker_client
        self._broker_active = broker_client is not None
        self.control = None
        self.wake = None
        self.idle_probe = None
        self._external_busy_until = {}
        self.coordinator = None
        self._coordinator_active = False
        if not self.is_test and not self._broker_active:
            from ci_core.resources import PhysicalResourceCoordinator

            self.coordinator = PhysicalResourceCoordinator(shared_resource_lock_root())
            self._coordinator_active = True
            self.coordinator.clear_production_waiters_for_owner(worker)
            self.coordinator.clear_drain_state(self.zone)
        self.control_healthy = True
        self.deployment = deployment_config
        self.release_logs = None
        self.next_expiry = 0.0
        if (
            not self.is_test
            and self.zone == "blue"
            and deployment_config
            and deployment_config.get("public_release")
        ):
            from ci_core.github import ReleaseLogs

            self.release_logs = ReleaseLogs(
                self.zone,
                deployment_config,
                token=os.environ.get("LITE_ACTIONS_BLUE_RELEASE_TOKEN"),
            )
        if not author:
            raise ValueError("LITE_ACTIONS_RESULT_AUTHOR is required")
        self.root, self.worker, self.client, self.author = (
            Path(root),
            worker,
            client,
            author,
        )
        self.workers, self.pools, self.pools_revision = load_active_pools(
            self.root, worker
        )
        self.config_lock = threading.Lock()
        self.config_verification = None
        self.config_executor = None
        self.draining = set()
        if deployment_config is not None:
            self.workers[self.zone]["case_environments"] = deployment_config[
                "case_environments"
            ]
        self.release_sha = os.environ.get("LITE_ACTIONS_RELEASE_SHA", "").strip()
        if not self.release_sha and (self.root / ".git").exists():
            try:
                from ci_core.worker_ready import actual_sha

                self.release_sha = actual_sha(self.root)
            except (OSError, ValueError, subprocess.SubprocessError):
                self.release_sha = ""
        if not self.release_sha:
            resolved_name = self.root.resolve().name.strip().lower()
            if re.fullmatch(r"[0-9a-f]{40}", resolved_name):
                self.release_sha = resolved_name
        self.next_discovery = 0.0
        self.state = JobState(self.root)
        self._duration_lock = threading.Lock()
        self._duration_samples = (
            {}
            if self.is_test
            else self.state.read_duration_samples(
                limit_per_key=BACKFILL_ESTIMATE_WINDOW
            )
        )
        self.quarantine_enabled = False
        self.supervisor = None
        self._supervisor_active = False
        if not self.is_test and not self._broker_active:
            from ci_core.test_supervisor import TestSupervisor

            gitcode_repos = tuple(
                filter(
                    None, os.environ.get("LITE_ACTIONS_GITCODE_REPOS", "").split(",")
                )
            )
            repos = (
                tuple(
                    deployment_config.get("repos") or polled_repositories(self.worker)
                )
                if deployment_config
                else polled_repositories(self.worker)
            )
            self.supervisor = TestSupervisor(
                zone=self.zone,
                main_root=self.root,
                state_dir=self.state.path.parent,
                pools=self.pools,
                pools_revision=self.pools_revision,
                workers=self.workers,
                author=self.author,
                address=(
                    deployment_config.get("address", "127.0.0.1")
                    if deployment_config
                    else "127.0.0.1"
                ),
                release_sha=self.release_sha,
                client=self.client,
                coordinator=self.coordinator,
                repos=repos,
                gitcode_repos=gitcode_repos,
                control_provider=lambda: self.control,
                quarantine_enabled=self.quarantine_enabled,
                idle_busy_provider=self._idle_probe_busy_resources,
            )
            self._supervisor_active = True
            if deployment_config is not None:
                self.supervisor.recover()
        active_at_start = self.state.read_active()
        if any(
            r.get("protocol", 3) != 3 and r.get("phase") != "REPORTED"
            for r in active_at_start.values()
        ):
            raise ValueError("legacy nonterminal state requires prior reconciliation")
        if any(
            r.get("run", {}).get("_ci_catalog")
            and r.get("phase") not in {"REPORTED", "PENDING_REPORT"}
            for r in active_at_start.values()
        ):
            raise ValueError(
                "retired JSON pilot has unfinished tasks; drain before upgrade"
            )
        self.training = ThreadPoolExecutor(max_workers=RESOURCE_EXECUTION_SLOTS)
        self.light = ThreadPoolExecutor(max_workers=1)
        self.prep_pool = ThreadPoolExecutor(max_workers=4)
        self.post_pool = ThreadPoolExecutor(max_workers=4)
        self._progress_pool = ThreadPoolExecutor(max_workers=1)
        self.active = {}
        self.preflight = {}
        self.plans = {}
        self._prep_futures = {}
        self._prep_results = {}
        self._prep_retry_at = {}
        self._post_futures = {}
        self._post_lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._prep_lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._pending_cancels = {}
        self._closing = threading.Event()
        self._flush_lock = threading.Lock()
        self._progress_locks_guard = threading.Lock()
        self._progress_locks = {}
        self._prewarm_lock = threading.Lock()
        self._prewarm_inflight = {}
        self._prewarm_done = {}
        self._image_resolver = OffCardImageResolver()
        self.unavailable_runs = set()
        self.admit_new = True
        clear = [
            key for key, record in active_at_start.items() if record.get("quarantined")
        ]
        if clear:
            self.state.update_many(clear, quarantined=False)
        records = self.state.read_active() if clear else active_at_start
        lease_cleanup: dict[str, bool] = {}
        if self._coordinator_active:

            def _infer_agent_task_id(doc: dict) -> str | None:
                rec = records.get(doc.get("task_key", ""))
                if not isinstance(rec, dict):
                    return None
                item = rec.get("item") or {}
                run = rec.get("run") or {}
                if item.get("kind") == "cli" and run.get("id") is not None:
                    return str(run["id"])
                runtime = rec.get("runtime") or {}
                if runtime.get("agent_runtime") and item.get("docker") is None and run:
                    from ci_core.executor import _agent_task_id, remote_task_name

                    subrun = {
                        **run,
                        "_ci_test_id": item.get("test_id"),
                        "_ci_pool": item.get("target_pool") or "",
                    }
                    if rec.get("use_instance_id") or run.get("_ci_dispatch_id"):
                        subrun["_ci_case_id"] = item.get("case_id")
                    try:
                        return _agent_task_id(remote_task_name(subrun))
                    except (KeyError, TypeError, ValueError):
                        return None
                return None

            lease_cleanup = self.coordinator.recover_owner_leases(
                self.worker, infer_agent_task_id=_infer_agent_task_id
            )
            if any(not ok for ok in lease_cleanup.values()):
                self._next_quarantine_reconcile = time.monotonic() + 30.0
        # Record interrupted work as needing recovery without quarantining hardware.
        for key, r in records.items():
            if r.get("phase") in {
                "RESERVED",
                "STAGING",
                "RUNNING",
                "CLEANING",
                "FINALIZING",
            }:
                allocation = r.get("allocation")
                cleanup_verified = lease_cleanup.get(
                    key,
                    r.get("phase") == "FINALIZING"
                    or (r.get("phase") == "RESERVED" and not allocation),
                )
                pool_name = r["item"].get("target_pool")
                assets_group = summarize_allocation_assets_group(
                    allocation,
                    self.pools.get(pool_name) if pool_name else None,
                )
                result = report(
                    r["run"],
                    r["item"],
                    r["digest"],
                    "INFRA_ERROR",
                    125,
                    [
                        "Worker restarted; remote resources released"
                        if cleanup_verified
                        else "Worker restarted; remote cleanup unverified"
                    ],
                    cleanup_verified,
                    assets_group=assets_group,
                    allocation=allocation,
                )
                if self.deployment:
                    path = self.case_folder(key) / "pipeline.log"
                    marker_line = (
                        "INTERRUPTED_CLEANUP_VERIFIED\n"
                        if cleanup_verified
                        else "INTERRUPTED_CLEANUP_UNVERIFIED\n"
                    )
                    with path.open("a", encoding="utf8") as f:
                        f.write(marker_line)
                    self.finalize_report(
                        result, {"host": self.deployment["address"], "path": str(path)}
                    )
                self.state.update(
                    key,
                    phase="PENDING_REPORT",
                    quarantined=False,
                    report=result,
                )

    @staticmethod
    def _zone_name(instance):
        zone = getattr(instance, "zone", None)
        return zone if isinstance(zone, str) else instance.worker

    def control_view(self):
        from ci_core.idle_probe import group_id

        with self.config_lock:
            pools, revision = self.pools, self.pools_revision
        records = self.state.read_for_control()
        probe, probe_time, sampled_pools = (
            self.idle_probe.sample if self.idle_probe else ({}, None, None)
        )
        visibility = self.idle_probe.health if self.idle_probe else {}
        probe_round = self.idle_probe.probe_round if self.idle_probe else 0
        visibility_probe_time = (
            self.idle_probe.visibility_probe_time if self.idle_probe else None
        )
        if sampled_pools is not pools:
            probe, probe_time = {}, None
            visibility_probe_time = None
        blocked = {}
        if self.quarantine_enabled:
            for key, record in records.items():
                if record.get("quarantined"):
                    for resource in resource_keys(record.get("allocation") or []):
                        blocked[resource] = key
        devices = []
        for pool_name, pool in pools.items():
            if pool["owner"] != getattr(self, "zone", self.worker):
                continue
            for node in pool["nodes"]:
                host = node["host_id"]
                for group in node.get("allocation_groups", []):
                    ids = sorted(group["devices"])
                    resources = resource_keys([{"host_id": host, "devices": ids}])
                    state, ts = probe.get(group_id(pool_name, host, ids), (None, None))
                    health = visibility.get(
                        json.dumps([pool_name, host, ids], separators=(",", ":"))
                    )
                    keys = sorted(
                        {
                            blocked[resource]
                            for resource in resources
                            if resource in blocked
                        }
                    )
                    qid = (
                        "t_" + hashlib.sha256(keys[0].encode()).hexdigest()[:32]
                        if keys
                        else None
                    )
                    unavailable = bool(node.get("probe_unavailable"))
                    if unavailable:
                        state = "probe_error"
                        base_health = health or {}
                        health = {
                            "pr": max(int(base_health.get("pr", probe_round)), 1),
                            "v": 2,
                            "mc": max(int(base_health.get("mc", 0)), 1),
                            "lo": base_health.get("lo"),
                        }
                    skipped = state == "leased"
                    entry = {
                        "pool": pool_name,
                        "h": host,
                        "d": ids,
                        "st": None if skipped else state,
                        "ts": ts,
                        "qu": int(bool(keys) or unavailable),
                        "qid": qid,
                    }
                    if skipped:
                        entry["sk"] = 1
                    if health is not None:
                        entry.update(
                            {
                                "pr": health.get("pr", probe_round),
                                "v": health.get("v"),
                                "mc": health.get("mc", 0),
                                "lo": health.get("lo"),
                            }
                        )
                    devices.append(entry)
        telemetry_records = {}
        for key, record in records.items():
            if record.get("run", {}).get("_ci_provider") == CLI_PROVIDER:
                continue
            phase = record.get("phase")
            if phase == "QUEUED" and record.get("ready_at") is None:
                continue
            if phase == "FINALIZING":
                # Keep the task in-flight as RUNNING (no CLEANING timestamp) so
                # snapshot reconciliation never marks it INFRA_ERROR before TF.
                record = {**record, "phase": "RUNNING"}
            telemetry_records[key] = record
        return {
            "records": telemetry_records,
            "sha": self.release_sha or os.environ.get("LITE_ACTIONS_RELEASE_SHA", ""),
            "healthy": self.control_healthy,
            "revision": revision,
            "idle_ts": probe_time,
            "probe_ts": visibility_probe_time,
            "devices": devices,
            "queues": queue_telemetry(
                self.worker, pools, telemetry_records, self.quarantine_enabled
            ),
        }

    def _mark_external_busy(self, allocation, until):
        shared_busy = getattr(self, "_external_busy_until", None)
        if shared_busy is None or not allocation:
            return
        alloc_keys = resource_keys(allocation)
        if not alloc_keys:
            return
        with self.config_lock:
            shared_busy[alloc_keys] = max(
                shared_busy.get(alloc_keys, 0.0), float(until)
            )

    def _notify_wake(self):
        wake = getattr(self, "wake", None)
        if wake is None and getattr(self, "control", None) is not None:
            wake = getattr(self.control, "wake", None)
        if wake is not None:
            wake.set()

    def _idle_probe_busy_resources(self, pool_name, now):
        probe_obj = getattr(self, "idle_probe", None)
        if probe_obj is None:
            return set()
        sample, _, sampled_pools = probe_obj.sample
        if sampled_pools is not self.pools:
            return set()
        busy = set()
        for (p_name, host_id, devices), (state, ts) in sample.items():
            if (
                p_name == pool_name
                and state == "busy"
                and ts is not None
                and now - ts <= 300
            ):
                for dev in devices:
                    busy.add((host_id, dev))
        return busy

    def next_wake_delay(self):
        now = time.time()
        records = self.state.read_active(include_quarantined=False)
        deadlines = []
        has_queued = False
        for r in records.values():
            phase = r.get("phase")
            if phase == "QUEUED":
                has_queued = True
                deadlines.extend(
                    u
                    for row in (r.get("unavailable") or ())
                    if (u := row.get("until") or 0) > now
                )
            elif phase in {"PENDING_REPORT", "VERIFY_REPORT"}:
                if (retry_at := r.get("next_retry_at") or 0) > now:
                    deadlines.append(retry_at)
        if has_queued:
            shared_busy = getattr(self, "_external_busy_until", None)
            if shared_busy:
                with self.config_lock:
                    deadlines.extend(u for u in shared_busy.values() if u > now)
            deadlines.extend(u for u in self._prep_retry_at.values() if u > now)
        earliest = min(deadlines, default=None)
        return None if earliest is None else max(0.5, earliest - now)

    def consume_control(self):
        if not self.control:
            return
        for entry in self.control.commands():
            command = entry["cmd_id"]
            try:
                if entry["cmd_type"] == "SWAP_WORKFLOW":
                    self.control.complete(
                        command,
                        **self.state.swap_workflow(entry["payload"], command),
                    )
                elif entry["cmd_type"] == "SYNC_CONFIG":
                    if not self.sync_pools(entry):
                        break
                else:
                    self.control.complete(command, "FAILED", err="UNSUPPORTED_COMMAND")
            except Exception as exc:
                if entry["cmd_type"] == "SYNC_CONFIG":
                    self.draining = set()
                    self.config_verification = None
                    if getattr(self, "_coordinator_active", False) is True:
                        self.coordinator.clear_drain_state(self.zone)
                logging.warning("control command failed (%s)", type(exc).__name__)
                self.control.complete(
                    command,
                    "FAILED",
                    err=str(exc) if isinstance(exc, ValueError) else type(exc).__name__,
                )

    def sync_pools(self, entry):
        from ci_core.control_client import ACTIVE, write_json
        from ci_core.pools_sync import affected_resources, removed_groups, verify

        payload = entry["payload"]
        target = payload["revision"]
        cmd = entry["cmd_id"]
        path = self.state.path.parent / "pools-active.json"
        if type(target) is not int or target < self.pools_revision:
            raise ValueError("STALE_POOL_REVISION")
        if target == self.pools_revision:
            import json

            saved = json.loads(path.read_text())
            if saved.get("source_sha256", saved["sha256"]) != payload["sha256"]:
                raise ValueError("POOL_REVISION_MISMATCH")
            cancelled = saved.get("drain_pending", [])
            unavailable = saved.get("unavailable_nodes", [])
        else:
            if not self.config_verification:
                if not self.config_executor:
                    self.config_executor = ThreadPoolExecutor(max_workers=1)
                self.config_verification = self.config_executor.submit(
                    verify,
                    self.zone,
                    self.workers,
                    self.pools,
                    entry["config"],
                    payload,
                )
                self.config_verification.add_done_callback(
                    lambda _: self._notify_wake()
                )
                return False
            if not self.config_verification.done():
                return False
            doc = self.config_verification.result()
            next_pools = doc["pools"]
            removed = removed_groups(self.zone, self.pools, next_pools)
            self.draining = affected_resources(removed)
            if getattr(self, "_coordinator_active", False) is True and self.draining:
                self.coordinator.set_drain_state(self.zone, self.draining)
            records = self.state.read_active()
            for record in records.values():
                resources = set(resource_keys(record.get("allocation") or []))
                if resources.intersection(self.draining) and record.get(
                    "phase"
                ) in ACTIVE - {"QUEUED"}:
                    return False
            if getattr(self, "_coordinator_active", False) is True and self.draining:
                try:
                    self.coordinator.check_delete_allowed(self.draining)
                except ValueError as exc:
                    if str(exc) == "ACTIVE_LEASES_REMAINING":
                        return False
                    raise

            cancelled = []
            impacted = {name for name, _, _ in removed}
            for key, record in ordered_queued(records):
                item = record["item"]
                if item["target_pool"] not in impacted or item["kind"] in {
                    "worker_probe",
                    *LIFECYCLE_KINDS,
                }:
                    continue
                try:
                    old_case = runtime_case(item, self.pools, self.worker)
                    eligible_topologies(
                        old_case, self.pools, include_paused=True, limit=1
                    )
                except ValueError:
                    continue
                try:
                    new_case = runtime_case(item, next_pools, self.worker)
                    eligible_topologies(
                        new_case, next_pools, include_paused=True, limit=1
                    )
                except ValueError:
                    cancelled.append(key)
            for key in payload.get("drain_cancel_keys") or []:
                if key in cancelled:
                    continue
                record = records.get(key)
                if not record or record.get("phase") != "QUEUED":
                    continue
                item = record["item"]
                if item.get("kind") in {"worker_probe", *LIFECYCLE_KINDS}:
                    continue
                try:
                    new_case = runtime_case(item, next_pools, self.worker)
                    eligible_topologies(
                        new_case, next_pools, include_paused=False, limit=1
                    )
                except ValueError:
                    cancelled.append(key)
            doc.update(applied_at=int(time.time()), drain_pending=cancelled)
            unavailable = doc.get("unavailable_nodes", [])
            write_json(path, doc)
            with self.config_lock:
                self.pools, self.pools_revision = next_pools, target
            if getattr(self, "_supervisor_active", False) is True:
                self.supervisor.pools = next_pools
                self.supervisor.pools_revision = target
            self.config_verification = None
            self.draining = set()
            if getattr(self, "_coordinator_active", False) is True:
                self.coordinator.clear_drain_state(self.zone)
        current = self.state.read_active(phases={"QUEUED"}, include_quarantined=False)
        cancel_reason = (
            "Resource draining by cluster configuration"
            if payload.get("drain_action") == "DRAIN"
            else "Resource removed by cluster configuration"
        )
        for key in cancelled:
            if current.get(key, {}).get("phase") == "QUEUED":
                self.finish(key, "CANCELLED", 130, [cancel_reason])
        if unavailable:
            summary = "; ".join(
                f"{entry['host_id']}: {entry['reason']}" for entry in unavailable
            )[:200]
            self.control.complete(cmd, "PARTIAL_APPLIED", rev=target, err=summary)
        else:
            self.control.complete(cmd, "APPLIED", rev=target)
        return True

    def client_for(self, run):
        if getattr(self, "_broker_active", False) is True:
            return self.broker
        repo = run.get("_ci_repo", REPO)
        if hasattr(self.client, "for_run"):
            return self.client.for_run(run)
        if hasattr(self.client, "for_repo"):
            return self.client.for_repo(repo)
        if getattr(self.client, "repo", repo) != repo:
            raise ValueError("run belongs to another GitHub repository")
        return self.client

    def eligible(self, run):
        if not str(run.get("name", "")).startswith("lite-ci-") or run.get(
            "status"
        ) not in {"queued", "in_progress"}:
            return False
        if _is_self_smoke(run) and getattr(self, "is_test", False) is True:
            return False
        return True

    def _progress_key_lock(self, key):
        guard = getattr(self, "_progress_locks_guard", None)
        if guard is None:
            return None
        with guard:
            lock = self._progress_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._progress_locks[key] = lock
            return lock

    def _deliver_progress(self, key, phase, *, async_delivery=False):
        lock = self._progress_key_lock(key)
        with lock if lock is not None else ExitStack():
            r = self.state.get(key)
            if not r or r.get("last_sent_phase") == phase:
                return
            if async_delivery and r.get("phase") != phase:
                return
            is_cli = r["run"].get("_ci_provider") == CLI_PROVIDER
            try:
                cli_resp = None
                if getattr(self, "_broker_active", False) is True:
                    ident = self.broker.post_progress(
                        r["run"],
                        r["item"],
                        r["digest"],
                        phase,
                        r.get("progress_id"),
                    )
                elif is_cli:
                    allocation = r.get("allocation")
                    nodes = (
                        [a["host_id"] for a in allocation]
                        if allocation is not None
                        else None
                    )
                    resp = self.client_for(r["run"]).send_progress(
                        str(r["run"]["id"]), phase, allocation=nodes
                    )
                    if resp is None:
                        return
                    ident = r.get("progress_id") or f"cli:{r['run']['id']}"
                    if isinstance(resp, dict):
                        cli_resp = resp
                else:
                    ident = progress(
                        self.client_for(r["run"]),
                        r["run"],
                        r["item"],
                        r["digest"],
                        phase,
                        r.get("progress_id"),
                    )
                latest = self.state.get(key)
                if not latest:
                    return
                updates = {}
                if ident and (not async_delivery or not latest.get("progress_id")):
                    updates["progress_id"] = ident
                if not async_delivery or latest.get("phase") == phase:
                    updates["last_sent_phase"] = phase
                if updates:
                    self.state.update(key, **updates)
                if cli_resp is not None and (
                    not async_delivery or latest.get("phase") == phase
                ):
                    self._sync_cli_timeout_state(
                        key,
                        latest,
                        cli_resp.get("admin_timeout_minute"),
                        cli_resp.get("timeout_minute"),
                        has_admin="admin_timeout_minute" in cli_resp,
                        change_count=cli_resp.get("timeout_change_count"),
                    )
            except urllib.error.HTTPError as exc:
                if is_cli and exc.code == 409 and not async_delivery:
                    raise
                logging.warning("progress pending for %s", key)
            except Exception:
                logging.warning("progress pending for %s", key)

    def transition(self, key, phase, **fields):
        if phase == "RUNNING":
            fields.setdefault("bypass_count", 0)
            fields.setdefault("draining_since", None)
        r = self.state.update(key, phase=phase, **fields)
        is_cli = r["run"].get("_ci_provider") == CLI_PROVIDER
        if Router._zone_name(self) == "yellow" and not is_cli:
            if phase == "QUEUED":
                self.maybe_ack(key, r)
            return
        if is_cli and phase not in {"STAGING", "RUNNING"}:
            return
        if r.get("last_sent_phase") == phase:
            return
        async_ok = (
            phase in {"STAGING", "RUNNING"}
            and getattr(self, "_broker_active", False) is not True
            and not (is_cli and phase == "STAGING")
        )
        if async_ok:
            try:
                self._progress_pool.submit(
                    self._deliver_progress, key, phase, async_delivery=True
                )
                return
            except RuntimeError:
                return
        self._deliver_progress(key, phase, async_delivery=False)

    def maybe_ack(self, key, r):
        """Persist intent before POST. A retry confirms uncertain delivery before writing."""
        if (
            r.get("progress_id")
            or r.get("ack_blocked")
            or r.get("ack_retry_at", 0) > time.time()
        ):
            return
        n = r.get("ack_attempts", 0)
        if n >= 8:
            return
        run = r["run"]
        item = r["item"]
        author = (
            os.environ.get("LITE_ACTIONS_GITCODE_RESULT_AUTHOR", self.author)
            if run.get("_ci_provider") == "gitcode"
            else self.author
        )
        try:
            self.state.update(
                key, ack_attempts=n + 1, ack_retry_at=time.time() + min(900, 30 * 2**n)
            )
            if getattr(self, "_broker_active", False) is True:
                ident = self.broker.post_progress(
                    run,
                    item,
                    r["digest"],
                    "QUEUED",
                    r.get("progress_id"),
                    retry=bool(n),
                )
                self.state.update(key, progress_id=ident, last_sent_phase="QUEUED")
                return
            client = self.client_for(run)
            if n and run.get("_ci_provider") != CLI_PROVIDER:
                target = progress_body(run, item, r["digest"], "QUEUED")
                matches = [
                    c
                    for c in client.commit_comments(
                        result_sha(run), category="ack_retry_lookup"
                    )
                    if c.get("user", {}).get("login") == author
                    and c.get("body") == target
                ]
                if len(matches) > 1:
                    raise ValueError("DUPLICATE_ACK")
                if matches:
                    self.state.update(
                        key, progress_id=matches[0]["id"], last_sent_phase="QUEUED"
                    )
                    return
            ident = progress(client, run, item, r["digest"], "QUEUED", retry=bool(n))
            self.state.update(key, progress_id=ident, last_sent_phase="QUEUED")
        except Exception as exc:
            from email.utils import parsedate_to_datetime
            from urllib.error import HTTPError

            from ci_core.egress_policy import Deferred

            if isinstance(exc, Deferred):
                self.state.update(key, ack_attempts=n)
            elif isinstance(exc, ValueError):
                self.state.update(key, ack_blocked=True)
            elif isinstance(exc, HTTPError) and exc.headers.get("Retry-After"):
                header = exc.headers["Retry-After"]
                try:
                    until = (
                        time.time() + int(header)
                        if header.isdigit()
                        else parsedate_to_datetime(header).timestamp()
                    )
                    self.state.update(
                        key,
                        ack_retry_at=max(self.state.get(key)["ack_retry_at"], until),
                    )
                except (ValueError, TypeError, OverflowError):
                    pass
            logging.warning("ACK not confirmed for %s (%s)", key, type(exc).__name__)

    def _fail_invalid_cli_run(self, run):
        try:
            self.client_for(run).send_progress(str(run["id"]), "FAIL")
        except Exception as report_exc:
            logging.warning(
                "failed to report invalid CLI task %s (%s: %s)",
                run.get("id"),
                type(report_exc).__name__,
                report_exc,
            )

    def receive(self, runs):
        closing = getattr(self, "_closing", None)
        for run in sorted(runs, key=lambda r: (r.get("created_at", ""), str(r["id"]))):
            if isinstance(closing, threading.Event) and closing.is_set():
                return
            try:
                self._receive_one(run)
            except Exception as exc:
                logging.warning(
                    "request unavailable: %s/%s (%s: %s)",
                    run.get("_ci_repo", REPO),
                    run.get("id"),
                    type(exc).__name__,
                    exc,
                )
                ci_task = run.get("_ci_task")
                if (
                    run.get("_ci_provider") == CLI_PROVIDER
                    and isinstance(exc, ValueError)
                    and not isinstance(exc, (json.JSONDecodeError, UnicodeError))
                    and getattr(self, "_broker_active", False) is not True
                    and isinstance(ci_task, dict)
                    and ci_task.get("status") == "queued"
                ):
                    self._fail_invalid_cli_run(run)

    def probe_rule(self, run):
        if (
            getattr(self, "is_test", False)
            or not self.deployment
            or run.get("_ci_provider", "github") != "github"
        ):
            return None
        rules = [
            r
            for r in self.deployment.get("probe_callers", [])
            if r.get("repo") == run.get("_ci_repo")
            and r.get("workflow") == run.get("path")
        ]
        if len(rules) > 1:
            raise ValueError("AMBIGUOUS_INFRA_CALLER")
        return rules[0] if rules else None

    def receive_probe(self, run, rule):
        from ci_core.contract import digest
        from ci_core.worker_probe import fixed_item, github_call

        proof = github_call(self.client_for(run), run, rule)
        run = {**run, "_ci_infra": True, "_ci_dispatch_id": f"os-{proof['job_id']}"}
        item = fixed_item(self.worker)
        key = task_key(run, item)
        now = time.time()
        record = dict(
            phase="QUEUED",
            repo=proof["repo"],
            run=run,
            item=item,
            digest=digest(proof),
            defaults={},
            queued_at=now,
            admitted_at=now,
            ready_at=now,
            use_instance_id=True,
        )
        for admitted in self.state.admit([(key, record)]):
            self.transition(admitted, "QUEUED")

    @staticmethod
    def _valid_cli_timeout_minute(raw) -> int | None:
        return raw if type(raw) is int and 1 <= raw <= CLI_MAX_TIMEOUT_MINUTES else None

    def _sync_cli_timeout_state(
        self,
        key,
        record,
        raw_admin,
        raw_effective=None,
        *,
        has_admin: bool = True,
        change_count=None,
    ):
        if record is None or (record.get("item") or {}).get("kind") != "cli":
            return
        cur_count = record.get("cli_timeout_change_count")
        incoming_count = (
            change_count if type(change_count) is int and change_count >= 0 else None
        )
        if (
            incoming_count is not None
            and type(cur_count) is int
            and incoming_count < cur_count
        ):
            return
        updates = {}
        if incoming_count is not None and incoming_count != cur_count:
            updates["cli_timeout_change_count"] = incoming_count
        if has_admin:
            admin_min = self._valid_cli_timeout_minute(raw_admin)
            if record.get("cli_admin_timeout_minute") != admin_min:
                updates["cli_admin_timeout_minute"] = admin_min
        if record.get("phase") != "QUEUED":
            eff_min = self._valid_cli_timeout_minute(raw_effective)
            if (
                eff_min is not None
                and record.get("cli_effective_timeout_minute") != eff_min
            ):
                updates["cli_effective_timeout_minute"] = eff_min
        if updates:
            self.state.update(key, **updates)
            self._notify_wake()

    def _sync_cli_queue_priority(self, run):
        raw_prio = (run.get("_ci_task") or {}).get("queue_priority")
        if type(raw_prio) is not int:
            return
        self.state.update_cli_priority(str(run["id"]), raw_prio)

    def _admit_plan(self, run, plan, *, generic_source=None):
        owned = [c for c in plan["cases"] if c["worker"] == self.worker]
        if not owned or self.state.has_all([task_key(run, c) for c in owned]):
            return
        if generic_source is not None:
            from ci_core.github_source import read_source

            source = read_source(self.client_for(run), run, plan, source=generic_source)
            if source is None:
                return
            run = {
                **run,
                "_ci_source": source,
                "_ci_execution_sha": source["source_sha"],
            }
        counts = Counter(item["test_id"] for item in plan["cases"])
        entries = []
        for item in owned:
            key = task_key(run, item)
            if self.deployment is not None:
                # Refuse permanently undeployable envelopes before allocating hardware.
                minimal = report(
                    run, item, plan["plan_digest"], "RESOURCE_TIMEOUT", 125, [], False
                )
                self.finalize_report(
                    minimal,
                    {
                        "host": self.deployment["address"],
                        "path": str(self.case_folder(key) / "pipeline.log"),
                    },
                )
                if run.get("_ci_provider") != CLI_PROVIDER:
                    body_for(run, item, minimal, local_worker=self.worker)
            now = time.time()
            is_light = item["kind"] in {"worker_probe", *LIFECYCLE_KINDS}
            entry_record = dict(
                phase="QUEUED",
                repo=run.get("_ci_repo", REPO),
                run=run,
                item=item,
                digest=plan["plan_digest"],
                defaults=plan["defaults"],
                queued_at=now,
                admitted_at=now,
                use_instance_id=counts[item["test_id"]] > 1,
            )
            if is_light or getattr(self, "_broker_active", False) is True:
                entry_record["ready_at"] = now
            if (effective_image := _effective_image(item, plan=plan)) is not None:
                entry_record["plan_image"] = effective_image
            if item.get("kind") == "cli":
                ci_task = run.get("_ci_task") or {}
                raw_prio = ci_task.get("queue_priority")
                if type(raw_prio) is int:
                    entry_record["queue_rank"] = raw_prio
                raw_admin = self._valid_cli_timeout_minute(
                    ci_task.get("admin_timeout_minute")
                )
                if raw_admin is not None:
                    entry_record["cli_admin_timeout_minute"] = raw_admin
                raw_cnt = ci_task.get("timeout_change_count")
                if type(raw_cnt) is int and raw_cnt >= 0:
                    entry_record["cli_timeout_change_count"] = raw_cnt
            entries.append((key, entry_record))
        if (
            run.get("_ci_provider") == "gitcode"
            and run.get("_ci_pr_number")
            and run.get("_ci_execution_sha") != run["head_sha"]
        ):
            # The PR may have moved during source inspection or since a cache hit.
            self.client_for(run).validate_current(run)
        for key in self.state.admit(entries):
            self.transition(key, "QUEUED")
            self._notify_wake()

    def _receive_one(self, run):
        rule = self.probe_rule(run)
        if rule is not None and self.eligible(run):
            try:
                self.receive_probe(run, rule)
            except Exception as exc:
                logging.warning(
                    "fixed probe unavailable: %s (%s)", run["id"], type(exc).__name__
                )
            if rule.get("mode") == "cpu-only":
                return
        identity = (
            run.get("_ci_provider", "github"),
            run.get("_ci_repo", REPO),
            run["id"],
            run.get("run_attempt", 1),
            run["head_sha"],
            run.get("_ci_execution_sha"),
            run.get("_ci_dispatch_id"),
        )
        cached = self.plans.get(identity)
        primary_pending = True
        if cached is not None:
            owned = [c for c in cached["cases"] if c["worker"] == self.worker]
            if not owned or self.state.has_all([task_key(run, c) for c in owned]):
                primary_pending = False

        if run.get("_ci_provider") == CLI_PROVIDER:
            self._sync_cli_queue_priority(run)
            ci_task = run.get("_ci_task")
            if isinstance(ci_task, dict) and cached is not None:
                has_admin = "admin_timeout_minute" in ci_task
                for c in cached["cases"]:
                    if c["worker"] == self.worker:
                        ck = task_key(run, c)
                        self._sync_cli_timeout_state(
                            ck,
                            self.state.get(ck),
                            ci_task.get("admin_timeout_minute"),
                            ci_task.get("timeout_minute"),
                            has_admin=has_admin,
                            change_count=ci_task.get("timeout_change_count"),
                        )
        if primary_pending:
            if getattr(self, "_broker_active", False) is True:
                if not self.eligible(run):
                    return
                fetched = self.broker.fetch_plan(run)
                if fetched is None:
                    return
                run, plan = fetched
                parse_plan(
                    plan,
                    run,
                    run["path"].rsplit("/", 1)[-1],
                    repo=run.get("_ci_repo", REPO),
                )
                self.plans[identity] = plan
                self._admit_plan(run, plan)
            else:
                if not self.eligible(run):
                    return
                generic_source = None
                if (
                    run.get("_ci_provider") not in {"gitcode", CLI_PROVIDER}
                    and not _is_self_smoke(run)
                    and not _is_pr_smoke(run)
                ):
                    from ci_core.github_source import (
                        bind_request_source,
                        read_source_artifact,
                    )

                    client = self.client_for(run)
                    generic_source = read_source_artifact(client, run)
                    if generic_source is None:
                        return
                    run = bind_request_source(client, run, generic_source)
                if cached is None:
                    plan = self.client_for(run).ci_request(run)
                    if plan is None:
                        return
                    parse_plan(
                        plan,
                        run,
                        run["path"].rsplit("/", 1)[-1],
                        repo=run.get("_ci_repo", REPO),
                    )
                    self.plans[identity] = plan
                else:
                    plan = cached
                self._admit_plan(run, plan, generic_source=generic_source)

        if _is_pr_smoke(run) and getattr(self, "is_test", False) is not True:
            if not self.eligible(run):
                return
            cleanup_identity = (identity, "cleanup")
            cleanup_plan = self.plans.get(cleanup_identity)
            if cleanup_plan is None:
                cleanup_plan = self.client_for(run).ci_cleanup_request(run)
                if cleanup_plan is None:
                    return
                parse_plan(
                    cleanup_plan,
                    run,
                    run["path"].rsplit("/", 1)[-1],
                    repo=run.get("_ci_repo", REPO),
                )
                if any(
                    c.get("kind") != "test_worker_cleanup"
                    for c in cleanup_plan["cases"]
                ):
                    raise ValueError("cleanup artifact must contain only cleanup cases")
                self.plans[cleanup_identity] = cleanup_plan
            self._admit_plan({**run, "_ci_plan_stage": "cleanup"}, cleanup_plan)

    def _iter_active_leases(self, records, *, phases=_IN_FLIGHT_PHASES, pool_name=None):
        """Yield deduplicated (allocation, record_or_None) across local records and coordinator."""
        seen_ids: set[str] = set()
        for rec_key, r in records.items():
            if r.get("phase") not in phases:
                continue
            if (
                pool_name is not None
                and r.get("item", {}).get("target_pool") != pool_name
            ):
                continue
            alloc = r.get("allocation") or []
            if not alloc:
                continue
            lease_id = (r.get("runtime") or {}).get("lease_id")
            if lease_id:
                seen_ids.add(f"lease:{lease_id}")
            seen_ids.add(f"task:{rec_key}")
            yield alloc, r
        if getattr(self, "_coordinator_active", False) is True:
            for doc in self.coordinator.all_active_leases():
                if pool_name is not None and doc.get("pool") != pool_name:
                    continue
                alloc = doc.get("allocation") or []
                if not alloc:
                    continue
                lid, tkey = doc.get("lease_id"), doc.get("task_key")
                if (lid and f"lease:{lid}" in seen_ids) or (
                    tkey and f"task:{tkey}" in seen_ids
                ):
                    continue
                yield alloc, None

    def _snapshot_busy(self, pool, records, blocked, *, phases=_IN_FLIGHT_PHASES):
        draining = set(self.draining)
        if getattr(self, "_coordinator_active", False) is True:
            draining.update(self.coordinator.all_draining_resources())
        active_allocs = [
            alloc for alloc, _ in self._iter_active_leases(records, phases=phases)
        ]
        return draining, busy_resources_for_pool(
            pool, active_allocs, extra_busy=draining | blocked
        )

    def _quarantined_resources(self, records):
        if not self.quarantine_enabled:
            return set()
        return {
            res
            for r in records.values()
            if r.get("quarantined")
            for res in resource_keys(r.get("allocation") or [])
        }

    def _effective_execution_timeout_seconds(self, case, pool_cfg, now, *, record=None):
        raw = int(case["execution_timeout_seconds"])
        if case.get("kind") != "cli":
            return raw
        admin_timeout = self._valid_cli_timeout_minute(
            (record or {}).get("cli_admin_timeout_minute")
        )
        if admin_timeout is not None:
            return admin_timeout * 60
        requested_min = max(1, raw // 60)
        cc_timeout = self._valid_cli_timeout_minute(
            (record or {}).get("cli_effective_timeout_minute")
        )
        if cc_timeout is not None:
            return min(requested_min, cc_timeout) * 60
        limit_min = effective_timeout_limit_minutes(
            (pool_cfg or {}).get("qrun_policy"), now=now
        )
        return min(requested_min, limit_min) * 60

    def _cli_run_deadline(self, key) -> tuple[float, int, str] | None:
        rec = self.state.get(key)
        if not rec:
            return None
        item = rec.get("item") or {}
        if item.get("kind") != "cli":
            return None
        pts = rec.get("phase_timestamps") or {}
        start = pts.get("RUNNING")
        if start is None:
            return None
        admin = self._valid_cli_timeout_minute(rec.get("cli_admin_timeout_minute"))
        if admin is not None:
            return float(start) + admin * 60, admin, "admin"
        pool_name = (
            item.get("target_pool") or (rec.get("runtime") or {}).get("pool") or ""
        )
        with self.config_lock:
            pool_cfg = self.pools.get(pool_name)
        eff_sec = self._effective_execution_timeout_seconds(
            item, pool_cfg, float(start), record=rec
        )
        return float(start) + eff_sec, max(1, eff_sec // 60), "policy"

    def _record_duration_sample(self, record):
        samples_map = getattr(self, "_duration_samples", None)
        if getattr(self, "is_test", False) or samples_map is None:
            return
        extracted = extract_pass_duration(record)
        if extracted is None:
            return
        sample_key, duration = extracted
        with getattr(self, "_duration_lock", None) or nullcontext():
            samples_map.setdefault(
                sample_key, deque(maxlen=BACKFILL_ESTIMATE_WINDOW)
            ).append(duration)

    def _historical_duration_seconds(self, item, *, record=None):
        samples_map = getattr(self, "_duration_samples", None)
        if not samples_map:
            return None
        sample_key = duration_sample_key(
            item,
            record.get("run") if isinstance(record, dict) else None,
            repo=str(record.get("repo") or "") if isinstance(record, dict) else "",
        )
        if sample_key is None:
            return None
        with getattr(self, "_duration_lock", None) or nullcontext():
            vals = list(samples_map.get(sample_key) or ())
        if len(vals) < BACKFILL_ESTIMATE_MIN_SAMPLES:
            return None
        vals.sort()
        return int(vals[math.ceil(BACKFILL_ESTIMATE_PERCENTILE * len(vals)) - 1])

    def _record_end_time(self, record, pool_cfg, now):
        phase = record.get("phase")
        if phase == "CLEANING":
            return now + BACKFILL_BUFFER_SECONDS
        runtime = record.get("runtime") or {}
        item = record["item"]
        exec_sec = int(
            runtime.get("execution_timeout_seconds")
            or item["execution_timeout_seconds"]
        )
        pts = record.get("phase_timestamps") or {}
        if item.get("kind") == "cli":
            if phase in {"RESERVED", "STAGING", "RUNNING"}:
                exec_sec = self._effective_execution_timeout_seconds(
                    item,
                    pool_cfg,
                    float(pts.get("RUNNING") or now) if phase == "RUNNING" else now,
                    record=record,
                )
        else:
            est = self._historical_duration_seconds(item, record=record)
            if est is not None:
                exec_sec = min(est, exec_sec)
        start = (
            pts.get(phase)
            or (pts.get("STAGING") if phase == "RUNNING" else None)
            or pts.get("RESERVED")
            or now
        )
        slack = 0 if phase == "RUNNING" else BACKFILL_BUFFER_SECONDS
        end = float(start) + exec_sec + slack
        return end if end > now else now + BACKFILL_BUFFER_SECONDS

    def _plan_head_reservation(self, case, records, now, *, blocked_resources=()):
        target_pools, _ = _filter_pool_nodes(
            case, self.pools, include_paused=True, limit=1
        )
        pool_name = case["pool"]
        pool_cfg = self.pools[pool_name]
        static = set(self.draining) | self._quarantined_resources(records)
        if getattr(self, "_coordinator_active", False) is True:
            static.update(self.coordinator.all_draining_resources())
        leases = [
            (
                tuple(alloc),
                self._record_end_time(rec, pool_cfg, now) if rec is not None else None,
            )
            for alloc, rec in self._iter_active_leases(records, pool_name=pool_name)
        ]
        return plan_head_reservation(
            case,
            target_pools,
            leases,
            static_excluded=static,
            blocked_resources=blocked_resources,
        )

    @staticmethod
    def _cross_drain_exclude(pool, queue, head_reservations, records):
        excluded = set()
        for q, (h_key, _, res) in head_reservations.items():
            if (
                q[0] == pool
                and q != queue
                and int((records.get(h_key) or {}).get("bypass_count") or 0)
                >= BACKFILL_MAX_BYPASS
            ):
                excluded.update(res.shield_keys)
        return excluded

    def _backfill_plan(
        self, case, record, queue, pool_cfg, head_reservations, records, now
    ):
        """Return (exclude_keys, clamp_timeout_or_None, counted_same) or None."""
        cross = self._cross_drain_exclude(
            case["pool"], queue, head_reservations, records
        )
        same_entry = head_reservations.get(queue)
        if same_entry is None:
            return cross, None, False
        h_key, _, same = same_entry
        if same.atomic_release:
            return cross | same.shield_keys, None, False
        if (
            same.shadow_time is None
            or int((records.get(h_key) or {}).get("bypass_count") or 0)
            >= BACKFILL_MAX_BYPASS
        ):
            return None
        t_eff = self._effective_execution_timeout_seconds(
            case, pool_cfg, now, record=record
        )
        is_cli = case.get("kind") == "cli"
        est = (
            None
            if is_cli
            else self._historical_duration_seconds(
                record["item"]
                if isinstance(record, dict) and "item" in record
                else case,
                record=record,
            )
        )
        t_est = min(est, t_eff) if est is not None else t_eff
        if now + t_est + BACKFILL_BUFFER_SECONDS > same.shadow_time:
            return None
        return cross, (t_est if is_cli else None), True

    def _record_backfill_launch(
        self,
        launched_key,
        queue,
        pool,
        alloc,
        counted_same_bypass,
        head_reservations,
        records,
        now,
    ):
        if not alloc or pool not in self.pools:
            return
        alloc_keys = set(resource_keys(alloc))
        for hq in [q for q in head_reservations if q[0] == pool]:
            h_key, h_case, res = head_reservations[hq]
            h_rec = records.get(h_key)
            if h_rec is None:
                head_reservations.pop(hq, None)
                continue
            cur = int(h_rec.get("bypass_count") or 0)
            if cur < BACKFILL_MAX_BYPASS:
                counted = (
                    counted_same_bypass
                    if hq == queue
                    else (
                        res.shadow_time is not None
                        and not alloc_keys.isdisjoint(res.shield_keys)
                    )
                )
                if counted:
                    new_count = cur + 1
                    entered = new_count >= BACKFILL_MAX_BYPASS
                    new_ds = now if entered else h_rec.get("draining_since")
                    records[h_key] = self.state.update(
                        h_key, bypass_count=new_count, draining_since=new_ds
                    )
                    logging.info(
                        "%s head=%s by=%s pool=%s bypass=%d/%d",
                        "BACKFILL_DRAIN_ENTERED" if entered else "BACKFILL_BYPASS",
                        h_key,
                        launched_key,
                        pool,
                        new_count,
                        BACKFILL_MAX_BYPASS,
                    )
            if res.shadow_time is not None:
                cross = self._cross_drain_exclude(pool, hq, head_reservations, records)
                updated = self._plan_head_reservation(
                    h_case, records, now, blocked_resources=cross
                )
                if updated is None:
                    head_reservations.pop(hq, None)
                else:
                    head_reservations[hq] = (h_key, h_case, updated)

    def _pool_has_free_slot(self, case, records, *, exclude_resources=None):
        pool_name = case["pool"]
        pool = self.pools.get(pool_name)
        if not pool:
            return False
        try:
            target_pools, _ = _filter_pool_nodes(
                case, {pool_name: pool}, include_paused=False, limit=1
            )
        except ValueError:
            return False
        blocked = self._quarantined_resources(records)
        _, busy = self._snapshot_busy(target_pools[pool_name], records, blocked)
        if exclude_resources:
            busy |= set(exclude_resources)
        return bool(candidates(case, target_pools, exclude_resources=busy, limit=1))

    def claim(
        self,
        case,
        *,
        key=None,
        preferred_hosts=None,
        exclude_resources=None,
        register_waiter=True,
    ):
        target_pools, _ = _filter_pool_nodes(
            case, self.pools, include_paused=True, limit=1
        )
        pool = target_pools[case["pool"]]
        coord_active = getattr(self, "_coordinator_active", False) is True
        records = self.state.read_active()
        blocked = self._quarantined_resources(records)
        extra_exclude = set(exclude_resources or ())

        def snapshot_busy():
            return self._snapshot_busy(pool, records, blocked)

        now = time.time()
        temp_unavailable = {
            resource_keys(x["allocation"])
            for x in case.get("_temporarily_unavailable", [])
            if x["until"] > now
        }
        shared_busy = getattr(self, "_external_busy_until", None)
        if shared_busy:
            with self.config_lock:
                for alloc_keys, until in list(shared_busy.items()):
                    if until <= now:
                        shared_busy.pop(alloc_keys, None)
                    else:
                        temp_unavailable.add(alloc_keys)
        idle_busy_resources = self._idle_probe_busy_resources(case["pool"], now)
        draining, attempt_busy = snapshot_busy()
        attempt_busy |= extra_exclude
        preferred = set(preferred_hosts or ())
        for _ in range(4):
            options = candidates(
                case, target_pools, exclude_resources=attempt_busy, limit=32
            )
            if (idle_busy_resources or preferred) and len(options) > 1:
                options.sort(
                    key=lambda alloc: (
                        any(r in idle_busy_resources for r in resource_keys(alloc)),
                        not all(entry["host_id"] in preferred for entry in alloc)
                        if preferred
                        else False,
                    )
                )
            had_busy = False
            for allocation in options:
                if resource_keys(allocation) in temp_unavailable:
                    continue
                if coord_active:
                    try:
                        lease = self.coordinator.acquire(
                            allocation,
                            owner_worker=self.worker,
                            owner_zone=self.zone,
                            pool=case["pool"],
                            is_production=getattr(self, "is_test", False) is not True,
                            task_key=key or "",
                            max_jobs_per_host=pool.get("max_jobs_per_host", 1),
                            docker=case.get("docker"),
                            wait_key=key,
                            enforce_quarantine=self.quarantine_enabled,
                        )
                        return lease, {
                            **case,
                            "allocation": allocation,
                            "host_budget_slots": lease.host_budget_slots,
                            "lease_id": lease.lease_id,
                            **lease.ports,
                        }
                    except ResourceBusy:
                        had_busy = True
                        continue
                stack = ExitStack()
                try:
                    root = shared_resource_lock_root()
                    stack.enter_context(reserve(root / "devices", allocation))
                    budget = stack.enter_context(
                        reserve_host_budget(
                            root / "host-budget",
                            allocation,
                            max_jobs_per_host=pool.get("max_jobs_per_host", 1),
                        )
                    )
                    ports = stack.enter_context(
                        reserve_ports(root / "ports", allocation)
                    )
                    return stack, {
                        **case,
                        "allocation": allocation,
                        "host_budget_slots": budget,
                        **ports,
                    }
                except ResourceBusy:
                    stack.close()
                    had_busy = True
                except BaseException:
                    stack.close()
                    raise
            if not had_busy:
                break
            draining, refreshed_busy = snapshot_busy()
            if refreshed_busy.issubset(attempt_busy):
                break
            attempt_busy |= refreshed_busy
        if (
            register_waiter
            and coord_active
            and getattr(self, "is_test", False) is not True
            and key
        ):
            wait_exclude = draining | blocked
            has_non_temp = not temp_unavailable or any(
                resource_keys(alloc) not in temp_unavailable
                for alloc in candidates(
                    case,
                    target_pools,
                    exclude_resources=wait_exclude,
                    limit=len(temp_unavailable) + 1,
                )
            )
            candidate_wait_resources = (
                eligible_resource_keys(
                    case, target_pools, exclude_resources=wait_exclude
                )
                if has_non_temp
                else set()
            )
            if candidate_wait_resources:
                self.coordinator.register_production_waiter(
                    key,
                    owner_worker=self.worker,
                    pool=case["pool"],
                    resources=candidate_wait_resources,
                )
        return None

    def case_folder(self, key):
        import hashlib

        # Broker-backed execution writes its own transcript as the Main Worker.
        log_dir = (
            "worker-logs" if getattr(self, "_broker_active", False) is True else "logs"
        )
        folder = (
            Path(self.deployment["state_dir"])
            / log_dir
            / "runs"
            / hashlib.sha256(key.encode()).hexdigest()
        )
        folder.mkdir(mode=DIAGNOSTIC_DIR_MODE, parents=True, exist_ok=True)
        os.chmod(folder, DIAGNOSTIC_DIR_MODE)
        return folder

    def finalize_report(self, result, locator, *, finished_at=None):
        from ci_core.contract import digest

        result["log_locator"] = locator
        result["finished_at"] = (
            int(finished_at) if finished_at is not None else int(time.time())
        )
        if "native_source" in result:
            result["source_digest"] = digest(result.pop("native_source"))

    def finish(
        self,
        key,
        status,
        rc,
        lines,
        clean=True,
        *,
        locator=None,
        diagnostic=None,
        allocation=None,
        published_by_broker=False,
        cli_result=None,
        finished_at=None,
    ):
        prep_lock = getattr(self, "_prep_lock", None)
        with prep_lock if prep_lock is not None else ExitStack():
            if hasattr(self, "_prep_results"):
                self._prep_results.pop(key, None)
            if hasattr(self, "_prep_retry_at"):
                self._prep_retry_at.pop(key, None)
        guard = getattr(self, "_progress_locks_guard", None)
        if guard is not None:
            with guard:
                self._progress_locks.pop(key, None)
        if getattr(self, "_coordinator_active", False) is True:
            self.coordinator.clear_production_waiter(key)
        r = (
            self.state.get(key)
            if hasattr(self.state, "get")
            else self.state.read()[key]
        )
        final_allocation = allocation if allocation is not None else r.get("allocation")
        pool_name = r["item"].get("target_pool")
        assets_group = summarize_allocation_assets_group(
            final_allocation,
            getattr(self, "pools", {}).get(pool_name) if pool_name else None,
        )
        if published_by_broker:
            result = report(
                r["run"],
                r["item"],
                r["digest"],
                status,
                rc,
                lines,
                clean,
                cli_result=cli_result,
                assets_group=assets_group,
                allocation=final_allocation,
            )
            if locator is not None:
                self.finalize_report(result, locator, finished_at=finished_at)
            self.state.update(
                key,
                phase="REPORTED",
                published_at=time.time(),
                allocation=final_allocation,
                quarantined=False,
                report=result,
                finished_at=finished_at,
            )
            return
        if status == "PASS" and r["run"].get("_ci_source"):
            from ci_core.github_source import check_current

            try:
                check_current(
                    self.client_for(r["run"]), r["run"]["_ci_source"], check_run=True
                )
            except ValueError:
                status, rc, lines = (
                    "CANCELLED",
                    130,
                    ["PR source or run changed before publication"],
                )
            except Exception:
                status, rc, lines = (
                    "INFRA_ERROR",
                    125,
                    ["PR source authority unavailable before publication"],
                )
        if status == "PASS" and r["run"].get("_ci_provider") == "gitcode":
            try:
                self.client_for(r["run"]).validate_current(r["run"])
            except RunChanged:
                status, rc, lines = (
                    "CANCELLED",
                    130,
                    ["GitCode run ended or changed before result publication"],
                )
            except Exception:
                status, rc, lines = (
                    "INFRA_ERROR",
                    125,
                    ["GitCode run identity could not be verified"],
                )
        if status == "PASS" and r["run"].get("_ci_infra") is True:
            from ci_core.contract import digest
            from ci_core.worker_probe import github_call

            try:
                if (
                    digest(
                        github_call(
                            self.client_for(r["run"]),
                            r["run"],
                            self.probe_rule(r["run"]),
                        )
                    )
                    != r["digest"]
                ):
                    raise ValueError
            except Exception:
                status, rc, lines = "INFRA_ERROR", 125, ["INFRA_PUBLICATION_UNVERIFIED"]
        result = report(
            r["run"],
            r["item"],
            r["digest"],
            status,
            rc,
            lines,
            clean,
            cli_result=cli_result,
            assets_group=assets_group,
            allocation=final_allocation,
        )
        if self.deployment is not None:
            if locator is None:
                path = self.case_folder(key) / "pipeline.log"
                with path.open("a", encoding="utf-8") as f:
                    f.write(f"{status} rc={rc}\n")
                locator = {"host": self.deployment["address"], "path": str(path)}
            self.finalize_report(result, locator, finished_at=finished_at)
            if getattr(self, "zone", self.worker) == "yellow":
                # Yellow zone never exports raw execution diagnostics in production.
                result["last_20_lines"] = []
                result.pop("diagnostics", None)
            elif (
                getattr(self, "zone", self.worker) == "blue" and diagnostic is not None
            ):
                data, truncated = diagnostic
                preserved_excerpt = list(result.get("last_20_lines") or [])
                result["last_20_lines"] = []
                if len(data) <= 2048 and not truncated:
                    result["diagnostics"] = data.decode().splitlines()
                else:
                    result["attachment_status"] = "unavailable"
                    # A private repository never publishes the log of a case.
                    if (
                        self.release_logs
                        and r["run"].get("_ci_repo") not in PRIVATE_REPOS
                    ):
                        try:
                            result["attachment_ref"] = self.release_logs.deliver(
                                key, data, truncated
                            )
                            result["attachment_status"] = "available"
                        except Exception as exc:
                            logging.warning(
                                "Blue log delivery unavailable (%s)", type(exc).__name__
                            )
                    if (
                        status != "PASS"
                        and result["attachment_status"] != "available"
                        and r["run"].get("_ci_repo") not in PRIVATE_REPOS
                        and preserved_excerpt
                    ):
                        result["last_20_lines"] = preserved_excerpt

        extra_fields = (
            {"allocation": final_allocation} if allocation is not None else {}
        )
        if finished_at is not None:
            extra_fields["finished_at"] = finished_at
        updated = self.state.update(
            key,
            phase="PENDING_REPORT",
            quarantined=False,
            report=result,
            **extra_fields,
        )
        if status == "PASS":
            self._record_duration_sample(updated)

    def _approved_env(self, run, item, r, case, *, archive=None, validated=False):
        if "env_vars" in item:
            raw_env = item["env_vars"]
            if not validated and run.get("_ci_provider") == "gitcode":
                self.client_for(run).validate_current(run)
        else:
            source_repo = run.get("_ci_repo", REPO)
            if archive is not None:
                definition = verify_definition(
                    archive, item, r["defaults"], repo=source_repo
                )
            else:
                with tempfile.TemporaryDirectory(prefix="lite-definition-") as tmp:
                    resolved = resolve_run_archive(
                        run, Path(tmp), default_repo=REPO, archive_fn=model_archive
                    )
                    definition = verify_definition(
                        resolved, item, r["defaults"], repo=source_repo
                    )
            if not validated and run.get("_ci_provider") == "gitcode":
                self.client_for(run).validate_current(run)
            raw_env = definition["env_vars"]
        from ci_core.registry import approve_case_environment

        # The model selects values; the deployment decides what the container of the case accepts.
        return approve_case_environment(
            raw_env,
            self.workers[getattr(self, "zone", self.worker)].get("case_environments"),
            case["docker"],
            kind=item["kind"],
            pool_name=case["pool"],
        )

    def _candidate_nodes_for_prewarm(
        self, case, pool_snapshot, *, limit=PREWARM_NODE_LIMIT
    ):
        try:
            target_pools, _ = _filter_pool_nodes(
                case, {case["pool"]: pool_snapshot}, include_paused=False, limit=1
            )
        except ValueError:
            return []
        options = candidates(case, target_pools, limit=16)
        idle_busy = self._idle_probe_busy_resources(case["pool"], time.time())
        if idle_busy and len(options) > 1:
            options.sort(
                key=lambda alloc: any(rk in idle_busy for rk in resource_keys(alloc))
            )
        by_host = {n["host_id"]: n for n in target_pools[case["pool"]]["nodes"]}
        nodes, seen = [], set()
        for alloc in options:
            for entry in alloc:
                hid = entry["host_id"]
                if hid in seen or hid not in by_host:
                    continue
                seen.add(hid)
                nodes.append(by_host[hid])
                if len(nodes) >= limit:
                    return nodes
        return nodes

    def _prewarm_once(self, dedup_key, fn):
        """Coalesce concurrent prewarms of the same artifact/image on the same node."""
        now = time.monotonic()
        with self._prewarm_lock:
            cached = self._prewarm_done.get(dedup_key)
            if cached is not None and now - cached[0] < 300.0:
                return cached[1]
            inflight = self._prewarm_inflight.get(dedup_key)
            if inflight is None:
                inflight = threading.Event()
                self._prewarm_inflight[dedup_key] = inflight
                owner = True
            else:
                owner = False
        if not owner:
            inflight.wait(timeout=300.0)
            with self._prewarm_lock:
                cached = self._prewarm_done.get(dedup_key)
                return cached[1] if cached is not None else False
        ok = False
        try:
            ok = bool(fn())
            return ok
        finally:
            with self._prewarm_lock:
                if ok:
                    self._prewarm_done[dedup_key] = (time.monotonic(), True)
                self._prewarm_inflight.pop(dedup_key, None)
            inflight.set()

    def _prewarm_nodes(
        self, case, pool_snapshot, *, image_ref=None, archive=None, sha=None
    ):
        nodes = self._candidate_nodes_for_prewarm(case, pool_snapshot)
        if not nodes or (not image_ref and archive is None):
            return set()
        checksum = (
            hashlib.sha256(archive.read_bytes()).hexdigest()
            if archive is not None and sha
            else None
        )

        def _warm_one(node):
            ok = True
            try:
                if archive is not None and sha:
                    sroot = stage_root_for(pool_snapshot, node)
                    target = node
                    if case.get("docker"):
                        cid = (
                            (node.get("environments") or {})
                            .get(case["docker"], {})
                            .get("container_id")
                        )
                        if not cid:
                            return None
                        target = {**node, "ssh": f"{node['ssh']}/{cid}"}
                    ok = (
                        self._prewarm_once(
                            ("archive", target["ssh"], sroot, sha, checksum),
                            lambda: prewarm_archive_cache(
                                target, sroot, archive, sha, checksum=checksum
                            ),
                        )
                        and ok
                    )
                if image_ref:
                    ok = (
                        self._prewarm_once(
                            ("image", node["ssh"], image_ref),
                            lambda: agent_prewarm(node, image_ref),
                        )
                        and ok
                    )
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
                return None
            return node["host_id"] if ok else None

        if len(nodes) == 1:
            hit = _warm_one(nodes[0])
            return {hit} if hit else set()
        with ThreadPoolExecutor(max_workers=len(nodes)) as pool:
            return {hid for hid in pool.map(_warm_one, nodes) if hid}

    def _check_source_freshness(self, run):
        if run.get("_ci_provider") == "gitcode":
            self.client_for(run).validate_current(run)
        if run.get("_ci_source"):
            from ci_core.github_source import check_current

            try:
                check_current(self.client_for(run), run["_ci_source"], check_run=True)
            except ValueError as exc:
                raise RunChanged(str(exc)) from exc

    def _prepare_off_card(self, key, r, case, pool_snapshot):
        item, run = r["item"], r["run"]
        res = {"checked_at": time.monotonic(), "prewarmed_hosts": set()}
        if item["kind"] == "cli":
            image_ref = (case.get("cli") or {}).get("image_ref")
            if image_ref:
                res["prewarmed_hosts"] = self._prewarm_nodes(
                    case, pool_snapshot, image_ref=image_ref
                )
            return res

        self._check_source_freshness(run)
        res["checked_at"] = time.monotonic()
        if case.get("agent_runtime") and case.get("docker") is None:
            bkey = (
                r["repo"],
                r["digest"],
                case["pool"],
                run.get("_ci_execution_sha", run["head_sha"]),
            )
            resolved = self._image_resolver.resolve(
                bkey,
                run,
                pool_snapshot,
                _effective_image(item, r) or case.get("plan_image"),
                default_repo=REPO,
            )
            res["resolved_image_ref"] = resolved["image_ref"]
        if "env_vars" in item:
            res["verified_env"] = self._approved_env(run, item, r, case, validated=True)
        sha = run.get("_ci_execution_sha", run["head_sha"])
        with tempfile.TemporaryDirectory(prefix="lite-offcard-prep-") as tmp:
            archive = resolve_run_archive(
                run, Path(tmp), case=case, default_repo=REPO, archive_fn=model_archive
            )
            if "verified_env" not in res:
                res["verified_env"] = self._approved_env(
                    run, item, r, case, archive=archive, validated=True
                )
            tmp_resolved = Path(tmp).resolve()
            arc_resolved = Path(archive).resolve()
            if arc_resolved.is_file() and tmp_resolved not in arc_resolved.parents:
                res["archive_path"] = str(arc_resolved)
            res["prewarmed_hosts"] = self._prewarm_nodes(
                case,
                pool_snapshot,
                image_ref=res.get("resolved_image_ref"),
                archive=archive,
                sha=sha,
            )
        return res

    def _refresh_freshness(self, r, prev):
        self._check_source_freshness(r["run"])
        return {**prev, "checked_at": time.monotonic()}

    def _reap_preparations(self):
        queued_records = None
        for key, fut in list(self._prep_futures.items()):
            if not fut.done():
                continue
            self._prep_futures.pop(key, None)
            current = self.state.get(key)
            if not current or current.get("phase") != "QUEUED":
                with self._prep_lock:
                    self._prep_results.pop(key, None)
                    self._prep_retry_at.pop(key, None)
                continue
            try:
                res = fut.result()
            except RunChanged:
                self.finish(
                    key,
                    "CANCELLED",
                    130,
                    ["CI Run ended or source changed before launch"],
                )
                continue
            except urllib.error.HTTPError as exc:
                if exc.code == 429 or exc.code >= 500:
                    with self._prep_lock:
                        self._prep_retry_at[key] = time.time() + 15
                    continue
                self.finish(
                    key,
                    "INFRA_ERROR",
                    125,
                    [f"HTTPError: {exc.code}"],
                    True,
                )
                continue
            except (urllib.error.URLError, OSError):
                with self._prep_lock:
                    self._prep_retry_at[key] = time.time() + 15
                continue
            except Exception as exc:
                if (
                    isinstance(exc, RuntimeError)
                    and "temporarily unavailable" in str(exc).lower()
                ):
                    with self._prep_lock:
                        self._prep_retry_at[key] = time.time() + 15
                    continue
                if not isinstance(exc, RuntimeError):
                    logging.exception("off-card preparation failed %s", key)
                self.finish(
                    key,
                    "INFRA_ERROR",
                    125,
                    [f"{type(exc).__name__}: {str(exc)[:240]}"],
                    True,
                )
                continue
            checked_at = res.get("checked_at")
            siblings = ()
            if checked_at and _needs_source_freshness(current["run"]):
                if queued_records is None:
                    queued_records = self.state.read_active(
                        phases={"QUEUED"}, include_quarantined=False
                    )
                ident = run_key(current["run"])
                siblings = [
                    k
                    for k, rec in queued_records.items()
                    if k != key and run_key(rec["run"]) == ident
                ]
            with self._prep_lock:
                self._prep_results[key] = res
                self._prep_retry_at.pop(key, None)
                for sib in siblings:
                    sib_res = self._prep_results.get(sib)
                    if sib_res and sib_res.get("checked_at", 0.0) < checked_at:
                        self._prep_results[sib] = {
                            **sib_res,
                            "checked_at": checked_at,
                        }
            if current.get("ready_at") is None:
                now = time.time()
                self.state.update(key, ready_at=now, queued_at=now)

    def _reap_post_tasks(self):
        with self._post_lock:
            done = [
                (key, self._post_futures.pop(key))
                for key, fut in list(self._post_futures.items())
                if fut.done()
            ]
        for key, fut in done:
            try:
                fut.result()
            except Exception:
                logging.exception("post-finalize failed for %s", key)

    def _finish_execution(self, key, item, execution, cancelled):
        is_cli = item["kind"] == "cli"
        if is_cli:
            valid = True
        else:
            from ci_core.reporting import case_passed

            valid = case_passed(execution.log, item["test_id"])
        status = (
            "CANCELLED"
            if cancelled or execution.exit_code == 130
            else "TIMED_OUT"
            if execution.exit_code == 124
            else "INFRA_ERROR"
            if execution.infra_error or not execution.release_verified
            else "PASS"
            if execution.exit_code == 0 and valid
            else "FAIL"
        )
        self.finish(
            key,
            status,
            130 if status == "CANCELLED" else execution.exit_code,
            execution.tail,
            execution.release_verified,
            locator=execution.locator,
            diagnostic=execution.diagnostic,
            cli_result=execution.cli_result,
            finished_at=execution.npu_finished_at,
        )

    def _apply_cli_dispatch_timeout(self, key, case, run):
        rec = self.state.get(key)
        item = (rec or {}).get("item") or case
        requested_min = max(1, int(item["execution_timeout_seconds"]) // 60)
        with self.config_lock:
            pool_cfg = self.pools.get(case["pool"])
        effective_seconds = self._effective_execution_timeout_seconds(
            item, pool_cfg, time.time(), record=rec
        )
        if effective_seconds == case["execution_timeout_seconds"]:
            return case
        effective_min = effective_seconds // 60
        logging.info(
            "adjusted CLI task %s timeout %dm -> %dm at dispatch",
            run["id"],
            requested_min,
            effective_min,
        )
        updated = _set_case_timeout(case, effective_seconds)
        self.state.update(key, runtime=updated)
        return updated

    def work(self, key, case, lease, cancel, preflight):
        r = self.state.get(key)
        item = r["item"]
        run = r["run"]
        launched = False
        try:
            if getattr(self, "_broker_active", False) is True:
                self.transition(key, "STAGING")
                if cancel.is_set():
                    self.finish(key, "CANCELLED", 130, ["Cancelled before launch"])
                    return

                def broker_phase(phase):
                    nonlocal launched
                    if phase == "LAUNCHING":
                        launched = True
                        preflight.set()
                        self._notify_wake()
                    else:
                        self.transition(key, phase)

                def broker_allocation(allocation):
                    if allocation is not None:
                        self.state.update(key, allocation=allocation)

                outcome = self.broker.request_run(
                    key=key,
                    run=run,
                    item=item,
                    digest=r["digest"],
                    defaults=r["defaults"],
                    plan_image=_effective_image(item, r),
                    use_instance_id=bool(
                        r.get("use_instance_id") or run.get("_ci_dispatch_id")
                    ),
                    cancel_event=cancel,
                    on_phase=broker_phase,
                    on_allocation=broker_allocation,
                )
                if outcome.get("retry_busy"):
                    return {
                        "allocation": outcome.get("allocation") or [],
                        "until": time.time() + float(outcome.get("retry_after", 15)),
                    }
                if outcome.get("run_changed"):
                    if outcome.get("allocation") is not None:
                        self.state.update(key, allocation=outcome["allocation"])
                    raise RunChanged()
                if outcome.get("allocation") is not None:
                    self.state.update(key, allocation=outcome["allocation"])
                self.transition(key, "CLEANING")
                self.finish(
                    key,
                    outcome["status"],
                    outcome["exit_code"],
                    outcome.get("tail") or [],
                    outcome.get("release_verified", False),
                    locator=outcome.get("locator"),
                    allocation=outcome.get("allocation"),
                    published_by_broker=bool(outcome.get("published_by_broker")),
                )
                return
            if not (case and case.get("_offcard_checked")):
                self._check_source_freshness(run)
            self.transition(key, "STAGING")
            if cancel.is_set():
                self.finish(key, "CANCELLED", 130, ["Cancelled before launch"])
                return
            if item["kind"] == "test_worker_deploy":
                self.transition(key, "RUNNING")
                outcome = self.supervisor.handle_deploy(self.client_for(run), run, item)
                self.finish(
                    key,
                    outcome["status"],
                    outcome["exit_code"],
                    outcome.get("tail") or [],
                    outcome.get("release_verified", True),
                )
                return
            if item["kind"] == "test_worker_cleanup":
                self.transition(key, "RUNNING")
                outcome = self.supervisor.handle_cleanup(
                    self.client_for(run), run, item
                )
                self.finish(
                    key,
                    outcome["status"],
                    outcome["exit_code"],
                    outcome.get("tail") or [],
                    outcome.get("release_verified", True),
                )
                return
            if item["kind"] == "worker_probe":
                # Recheck persisted tasks: a pre-upgrade queue is not an authorization.
                if run.get("_ci_infra") is True:
                    from ci_core.contract import digest
                    from ci_core.worker_probe import fixed_item, github_call

                    rule = self.probe_rule(run)
                    if rule is None or item != fixed_item(self.worker):
                        raise ValueError("INFRA_CALLER_NOT_APPROVED")
                    proof = github_call(self.client_for(run), run, rule)
                    if (
                        digest(proof) != r["digest"]
                        or run.get("_ci_dispatch_id") != f"os-{proof['job_id']}"
                    ):
                        raise ValueError("INFRA_STALE_PROBE")
                else:
                    if (
                        "env_vars" in item
                        or item.get("target_pool") is not None
                        or item.get("docker") is not None
                        or item.get("resources") != {"nodes": 0, "devices_per_node": 0}
                    ):
                        raise ValueError("INVALID_WORKER_PROBE_ITEM")
                self.transition(key, "RUNNING")
                p = probe_worker()
                locator = None
                if self.deployment is not None:
                    path = self.case_folder(key) / "probe.log"
                    path.write_text(p.stdout + p.stderr, encoding="utf-8")
                    os.chmod(path, DIAGNOSTIC_FILE_MODE)
                    locator = {"host": self.deployment["address"], "path": str(path)}
                if cancel.is_set():
                    self.finish(
                        key, "CANCELLED", 130, ["Cancelled during worker probe"]
                    )
                    return
                expected = self.workers[getattr(self, "zone", self.worker)].get(
                    "expected_hostname"
                )
                if (
                    expected
                    and f"WORKER_HOSTNAME={expected}" not in p.stdout.splitlines()
                ):
                    raise ValueError("worker identity mismatch")
                self.finish(
                    key,
                    "PASS" if p.returncode == 0 else "INFRA_ERROR",
                    p.returncode,
                    (p.stdout + p.stderr).splitlines(),
                    locator=locator,
                )
                return
            if item["kind"] == "cli":
                case = self._apply_cli_dispatch_timeout(key, case, run)
            elif "verified_env" not in case:
                case = {**case, "verified_env": self._approved_env(run, item, r, case)}
            if (
                effective_image := _effective_image(item, r)
            ) and "plan_image" not in case:
                case = {**case, "plan_image": effective_image}
            if run.get("_ci_source"):
                case = {**case, "native_source": run["_ci_source"]}
            subrun = {
                **run,
                "_ci_test_id": item["test_id"],
                "_ci_cancel_event": cancel,
                "_ci_async_finalize": True,
                "_ci_pool": case.get("pool") or item.get("target_pool") or "",
            }
            if r.get("use_instance_id") or run.get("_ci_dispatch_id"):
                subrun["_ci_case_id"] = item["case_id"]

            def on_phase(phase):
                nonlocal launched
                if phase == "LAUNCHING":
                    launched = True
                    preflight.set()
                    self._notify_wake()
                else:
                    self.transition(key, phase)

            subrun["_ci_phase_callback"] = on_phase
            subrun["_ci_runtime_callback"] = lambda runtime: self.state.update(
                key, runtime=runtime
            )
            if item["kind"] == "cli":
                subrun["_ci_deadline_fn"] = lambda: self._cli_run_deadline(key)
            if self.deployment is not None:
                subrun["_ci_pipeline_folder"] = self.case_folder(key)
                subrun["_ci_zone"] = getattr(self, "zone", self.worker)
                subrun["_ci_worker_address"] = self.deployment["address"]
            if lease is not None:
                subrun["_ci_lease"] = lease
            execution = execute(case, subrun, root=self.root)
            if (
                execution.prelaunch_busy
                and execution.release_verified
                and not cancel.is_set()
            ):
                launched = False
                raise ExternalNpuOccupancy("New occupancy before rank dispatch")
            if execution.post_finalize is not None:
                # NPU release is already verified; free the physical lease immediately
                # and run log collection / finalize off-card in post_pool.
                if lease:
                    lease.close()
                    lease = None
                self.state.update(key, phase="FINALIZING")
                post_fn = execution.post_finalize
                was_cancelled = cancel.is_set() or execution.exit_code == 130

                def _run_post():
                    try:
                        final_exec = post_fn()
                        self._finish_execution(key, item, final_exec, was_cancelled)
                    except Exception as exc:
                        logging.exception("async finalize failed for %s", key)
                        self.finish(
                            key,
                            "INFRA_ERROR",
                            125,
                            [f"Finalize error: {type(exc).__name__}"],
                            True,
                            finished_at=execution.npu_finished_at,
                        )

                with self._post_lock:
                    post_fut = self.post_pool.submit(_run_post)
                    self._post_futures[key] = post_fut
                post_fut.add_done_callback(lambda _: self._notify_wake())
                self._notify_wake()
                return
            self.transition(key, "CLEANING")
            self._finish_execution(key, item, execution, cancel.is_set())
        except (ExternalNpuOccupancy, StageDiskLow) as exc:
            if launched:
                self.finish(
                    key,
                    "INFRA_ERROR",
                    125,
                    [f"{type(exc).__name__} after launch: {str(exc)[:160]}"],
                    False,
                )
            else:
                until = time.time() + 60
                self._mark_external_busy(case["allocation"], until)
                # The pump requeues only after the lease is released.
                return {"allocation": case["allocation"], "until": until}
        except urllib.error.HTTPError as exc:
            if exc.code == 409 and not launched:
                until = time.time() + 60
                self._mark_external_busy(case["allocation"], until)
                return {"allocation": case["allocation"], "until": until}
            self.finish(
                key,
                "INFRA_ERROR",
                125,
                [f"Worker HTTP error: {exc.code}"],
                not launched,
            )
        except subprocess.TimeoutExpired:
            self.finish(
                key, "TIMED_OUT", 124, ["Worker operation timed out"], not launched
            )
        except RunChanged:
            self.finish(
                key, "CANCELLED", 130, ["GitCode run or PR changed"], not launched
            )
        except Exception as exc:
            logging.exception("case failure %s", key)
            self.finish(
                key,
                "INFRA_ERROR",
                125,
                [f"Infrastructure error: {type(exc).__name__}"],
                not launched,
            )
        finally:
            if lease:
                lease.close()

    def _run_after_handoff(self, handoff, *args):
        # SIGTERM can interrupt set_result after completion but before it wakes
        # waiters. A bounded wait rechecks the completed handoff in that case.
        while True:
            try:
                accepted = handoff.result(timeout=1)
                break
            except FutureTimeout:
                continue
        if accepted:
            return self.work(*args)

    def _complete_active(self):
        with self._active_lock:
            items = list(self.active.items())
        for key, (future, event, runid) in items:
            if future.done():
                retry = future.result()
                if retry:
                    if event.is_set():
                        self.finish(key, "CANCELLED", 130, ["Cancelled before launch"])
                    else:
                        current = self.state.get(key)
                        self.state.update(
                            key,
                            phase="QUEUED",
                            allocation=[],
                            quarantined=False,
                            last_sent_phase=None,
                            cli_effective_timeout_minute=None,
                            unavailable=[
                                row
                                for row in current.get("unavailable", [])
                                if row["until"] > time.time()
                            ]
                            + [retry],
                        )
                with self._active_lock:
                    self.active.pop(key, None)
                self.preflight.pop(key, None)

    def _build_runtime_case(self, item, record):
        case = runtime_case(item, self.pools, self.worker)
        if (effective_image := _effective_image(item, record)) is not None:
            case["plan_image"] = effective_image
        return case

    def _apply_pending_cancels(self):
        if not isinstance(getattr(self, "_pending_cancels", None), dict):
            return
        with self._cancel_lock:
            pending_cancels = list(self._pending_cancels.items())
            self._pending_cancels.clear()
        for key, reason in pending_cancels:
            with self._active_lock:
                entry = self.active.get(key)
            if entry is not None:
                entry[1].set()
                continue
            current = self.state.get(key)
            if current and current.get("phase") == "QUEUED":
                self.finish(key, "CANCELLED", 130, [reason])

    def pump(self):
        self._complete_active()
        self._reap_preparations()
        self._reap_post_tasks()
        self._apply_pending_cancels()
        records = self.state.read_active()
        queued = ordered_queued(records)
        if not getattr(self, "admit_new", True):
            if getattr(self, "_coordinator_active", False) is True:
                self.coordinator.clear_production_waiters_for_owner(self.worker)
            queued = [
                (k, r) for k, r in queued if r["item"]["kind"] == "test_worker_cleanup"
            ]
            if not queued:
                return
        blocked_pools = set()
        # Before launch, a leased Smoke can still return to the head of its pool.
        for key in self.active:
            rec = records.get(key)
            if rec is None:
                continue
            item = rec["item"]
            if (
                item["kind"] == "npu_smoke"
                and item["target_pool"]
                and not self.preflight[key].is_set()
            ):
                blocked_pools.add((item["target_pool"], True))
        active_or_queued = {
            k
            for k, r in records.items()
            if r.get("phase") in {"QUEUED", "RESERVED", "STAGING", "RUNNING"}
        }
        with self._prep_lock:
            for stale_key in list(self._prep_results):
                if stale_key not in active_or_queued:
                    self._prep_results.pop(stale_key, None)
            for stale_key in list(self._prep_retry_at):
                if stale_key not in active_or_queued:
                    self._prep_retry_at.pop(stale_key, None)
            ready_prep_keys = set(self._prep_results)
            prep_retry_snapshot = dict(self._prep_retry_at)
        now = time.time()
        broker_active = getattr(self, "_broker_active", False) is True
        if not broker_active:
            seen_queues, promoted = set(), []
            for idx, (k, rec) in enumerate(queued):
                it = rec["item"]
                q = (it["target_pool"], it["kind"] == "npu_smoke")
                if (
                    it["kind"] in {"worker_probe", *LIFECYCLE_KINDS}
                    or not q[0]
                    or q in seen_queues
                    or k in self.active
                ):
                    continue
                seen_queues.add(q)
                if q in blocked_pools:
                    continue
                draining_head = int(rec.get("bypass_count") or 0) >= BACKFILL_MAX_BYPASS
                if k in self._prep_futures:
                    if rec.get("ready_at") is not None:
                        blocked_pools.add(q)
                        if draining_head:
                            blocked_pools.add((q[0], not q[1]))
                    continue
                if (
                    not draining_head
                    or run_key(rec["run"]) in self.unavailable_runs
                    or k not in ready_prep_keys
                    or prep_retry_snapshot.get(k, 0) > now
                ):
                    continue
                ds = rec.get("draining_since")
                tie = float(
                    ds
                    if ds is not None
                    else (rec.get("ready_at") or rec.get("queued_at") or 0.0)
                )
                promoted.append((tie, idx))
            if promoted:
                promoted.sort()
                p_set = {idx for _, idx in promoted}
                queued = [queued[idx] for _, idx in promoted] + [
                    entry for idx, entry in enumerate(queued) if idx not in p_set
                ]
        head_reservations = {}

        def _register_head(h_key, h_case, h_queue, h_now):
            if broker_active or h_queue in head_reservations:
                return
            cross = self._cross_drain_exclude(
                h_case["pool"], h_queue, head_reservations, records
            )
            res = self._plan_head_reservation(
                h_case, records, h_now, blocked_resources=cross
            )
            if res is not None:
                head_reservations[h_queue] = (h_key, h_case, res)

        for key, r in queued:
            item = r["item"]
            pool = item["target_pool"]
            is_smoke = item["kind"] == "npu_smoke"
            queue = (pool, is_smoke)
            ident = run_key(r["run"])
            if ident in self.unavailable_runs:
                if pool and is_smoke:
                    blocked_pools.add(queue)
                continue
            if key in self.active:
                continue
            # Smoke waits for capacity while its originating run remains active.
            timeout = queue_timeout(item["kind"])
            if (
                timeout is not None
                and time.time() - r.get("admitted_at", r["queued_at"]) > timeout
            ):
                self.finish(
                    key,
                    "RESOURCE_TIMEOUT",
                    124,
                    [f"Resource wait exceeded {timeout} seconds"],
                )
                continue
            light = item["kind"] in {"worker_probe", *LIFECYCLE_KINDS}
            # Off-card CPU preparation runs asynchronously even when the pool is
            # currently busy, and never adds to blocked_pools.
            prep = None
            if not light and not broker_active:
                if key in self._prep_futures:
                    if pool:
                        if key in ready_prep_keys:
                            blocked_pools.update((queue, (pool, not is_smoke)))
                        elif (
                            r.get("ready_at") is not None
                            and queue not in head_reservations
                        ):
                            blocked_pools.add(queue)
                    continue
                with self._prep_lock:
                    retry_until = self._prep_retry_at.get(key, 0)
                    prep = self._prep_results.get(key)
                if retry_until > time.time():
                    continue
                if prep is None:
                    try:
                        prep_case = self._build_runtime_case(item, r)
                        pool_snapshot = deepcopy(self.pools[prep_case["pool"]])
                    except Exception as exc:
                        self.finish(
                            key,
                            "INFRA_ERROR",
                            125,
                            [
                                f"Capacity check failed: {exc if isinstance(exc, PoolDefaultError) else type(exc).__name__}"
                            ],
                            True,
                        )
                        continue
                    fut = self.prep_pool.submit(
                        self._prepare_off_card,
                        key,
                        deepcopy(r),
                        prep_case,
                        pool_snapshot,
                    )
                    self._prep_futures[key] = fut
                    fut.add_done_callback(lambda _: self._notify_wake())
                    continue
            if queue in blocked_pools:
                continue
            count = sum(
                (records[k]["item"]["kind"] in {"worker_probe", *LIFECYCLE_KINDS})
                == light
                for k in self.active
                if k in records
            )
            if count >= (1 if light else RESOURCE_EXECUTION_SLOTS):
                if pool:
                    blocked_pools.add(queue)
                continue
            # submit() can enqueue work before raising; do not run it until the
            # scheduler has recorded ownership of the full lease.
            lease, handoff = None, Future()
            counted_same_bypass = False
            try:
                case = None
                if not light:
                    case = self._build_runtime_case(item, r)
                    pool_cfg = self.pools[pool]
                    now = time.time()
                    if prep is not None:
                        if (
                            _needs_source_freshness(r["run"])
                            and time.monotonic() - prep["checked_at"]
                            > FRESHNESS_TTL_SECONDS
                        ):
                            plan = self._backfill_plan(
                                case,
                                r,
                                queue,
                                pool_cfg,
                                head_reservations,
                                records,
                                now,
                            )
                            if plan is None:
                                continue
                            if not self._pool_has_free_slot(
                                case, records, exclude_resources=plan[0]
                            ):
                                _register_head(key, case, queue, now)
                                continue
                            fut = self.prep_pool.submit(
                                self._refresh_freshness, deepcopy(r), dict(prep)
                            )
                            self._prep_futures[key] = fut
                            fut.add_done_callback(lambda _: self._notify_wake())
                            if pool:
                                blocked_pools.update((queue, (pool, not is_smoke)))
                            continue
                        if prep.get("resolved_image_ref"):
                            case["resolved_image_ref"] = prep["resolved_image_ref"]
                        if "verified_env" in prep:
                            case["verified_env"] = prep["verified_env"]
                        if (
                            prep.get("archive_path")
                            and Path(prep["archive_path"]).is_file()
                        ):
                            case["_ci_stage_archive"] = prep["archive_path"]
                        case["_offcard_checked"] = True
                    case["_temporarily_unavailable"] = [
                        x for x in r.get("unavailable", []) if x["until"] > now
                    ]
                    if not broker_active:
                        plan = self._backfill_plan(
                            case, r, queue, pool_cfg, head_reservations, records, now
                        )
                        if plan is None:
                            continue
                        exclude, clamp_sec, counted_same_bypass = plan
                        target_case = (
                            _set_case_timeout(case, clamp_sec)
                            if clamp_sec is not None
                            else case
                        )
                        claim = self.claim(
                            target_case,
                            key=key,
                            preferred_hosts=prep.get("prewarmed_hosts")
                            if prep
                            else None,
                            exclude_resources=exclude,
                            register_waiter=queue not in head_reservations,
                        )
                        if claim is None:
                            _register_head(key, case, queue, now)
                            continue
                        lease, case = claim
                        case["pools_snapshot"] = {pool: deepcopy(pool_cfg)}
                    else:
                        if case["_temporarily_unavailable"]:
                            continue
                        case["allocation"] = []
                        case["pools_snapshot"] = {pool: deepcopy(pool_cfg)}
                updated_rec = self.state.update(
                    key,
                    phase="RESERVED",
                    allocation=case["allocation"] if case else [],
                    runtime=case,
                )
                event, preflight = threading.Event(), threading.Event()
                future = (self.light if light else self.training).submit(
                    self._run_after_handoff, handoff, key, case, lease, event, preflight
                )
                with self._active_lock:
                    self.active[key] = (future, event, r["run"]["id"])
                self.preflight[key] = preflight
                future.add_done_callback(lambda _: self._notify_wake())
                handoff.set_result(True)
                if is_smoke:
                    blocked_pools.add(queue)
                if not light:
                    records[key] = updated_rec
                    if not broker_active:
                        try:
                            self._record_backfill_launch(
                                key,
                                queue,
                                pool,
                                case["allocation"],
                                counted_same_bypass,
                                head_reservations,
                                records,
                                now,
                            )
                        except Exception:
                            logging.exception("backfill bookkeeping failed for %s", key)
            except BaseException as exc:
                if handoff.done():
                    raise
                with self._active_lock:
                    self.active.pop(key, None)
                self.preflight.pop(key, None)
                handoff.set_result(False)
                clean = True
                if lease:
                    try:
                        lease.close()
                    except Exception:
                        clean = False
                        logging.exception("lease release failed after submission error")
                if not isinstance(exc, Exception):
                    if clean:
                        self.state.update(
                            key, phase="QUEUED", allocation=[], quarantined=False
                        )
                    raise
                self.finish(
                    key,
                    "INFRA_ERROR",
                    125,
                    [
                        f"Capacity check failed: {exc if isinstance(exc, PoolDefaultError) else type(exc).__name__}"
                    ],
                    clean,
                )

    def has_pending_reports(self):
        return self.state.has_pending_reports()

    def has_queued_work(self):
        return self.state.has_queued()

    def flush(self):
        import random
        from email.utils import parsedate_to_datetime
        from urllib.error import HTTPError

        from ci_core.egress_policy import Deferred

        lock = getattr(self, "_flush_lock", None)
        with lock if lock is not None else ExitStack():
            cache = {}
            pending = self.state.read_active(
                phases={"PENDING_REPORT", "VERIFY_REPORT"}, include_quarantined=False
            )
            for key, r in pending.items():
                if (
                    r.get("phase") not in {"PENDING_REPORT", "VERIFY_REPORT"}
                    or r.get("next_retry_at", 0) > time.time()
                ):
                    continue
                try:
                    if getattr(self, "_broker_active", False) is True:
                        self.broker.post_terminal_report(
                            r["run"],
                            r["item"],
                            r["digest"],
                            r["report"],
                            verify_only=r.get("phase") == "VERIFY_REPORT",
                            retry=bool(r.get("send_attempts")),
                        )
                    else:
                        post(
                            self.client_for(r["run"]),
                            r["run"],
                            r["item"],
                            r["report"],
                            os.environ.get(
                                "LITE_ACTIONS_GITCODE_RESULT_AUTHOR", self.author
                            )
                            if r["run"].get("_ci_provider") == "gitcode"
                            else self.author,
                            local_worker=self.worker,
                            cache=cache,
                            verify_only=r.get("phase") == "VERIFY_REPORT",
                            retry=bool(r.get("send_attempts")),
                        )
                    self.state.update(key, phase="REPORTED", published_at=time.time())
                except Deferred:
                    self.state.update(key, next_retry_at=time.time() + 30)
                except Exception as exc:
                    n = r.get("send_attempts", 0) + 1
                    permanent = isinstance(exc, ValueError)
                    delay = random.uniform(0.85, 1) * min(900, 30 * 2 ** min(n - 1, 5))
                    if isinstance(exc, HTTPError):
                        header = exc.headers.get("Retry-After", "")
                        permanent = exc.code in (400, 401, 404, 422)
                        if header.isdigit():
                            delay = max(delay, int(header))
                        elif header:
                            try:
                                delay = max(
                                    delay,
                                    parsedate_to_datetime(header).timestamp()
                                    - time.time(),
                                )
                            except (ValueError, TypeError, OverflowError):
                                pass
                    self.state.update(
                        key,
                        phase="REPORT_BLOCKED"
                        if permanent or r.get("phase") == "VERIFY_REPORT"
                        else ("VERIFY_REPORT" if n >= 8 else "PENDING_REPORT"),
                        send_attempts=n,
                        next_retry_at=time.time() + delay,
                    )
                    logging.warning("result remains pending: %s", key)

    def poll_external(self):
        """Run external platform polling/discovery off the low-latency pump() path."""
        if self.release_logs and time.monotonic() >= self.next_expiry:
            self.next_expiry = time.monotonic() + 3600
            try:
                self.release_logs.expire()
            except Exception as exc:
                logging.warning("Blue log retention deferred (%s)", type(exc).__name__)
        active_phases = {"QUEUED", "RESERVED", "STAGING", "RUNNING", "CLEANING"}
        active_records = list(
            self.state.read_active(
                phases=active_phases, include_quarantined=False
            ).items()
        )
        unique_runs = {}
        for _, r in active_records:
            run = r["run"]
            ident = run_key(run)
            if ident not in unique_runs:
                unique_runs[ident] = run

        def _check_one(run):
            try:
                if getattr(self, "_broker_active", False) is True:
                    return self.broker.check_run_status(run), True
                client = self.client_for(run)
                if run.get("_ci_provider") == "gitcode" and (
                    run.get("_ci_pr_number") or run.get("_ci_dispatch_id")
                ):
                    try:
                        client.validate_current(run)
                    except RunChanged:
                        return {"status": "completed"}, True
                    return {"status": "in_progress"}, True
                status = client.workflow_status(run["id"])
                if run.get("_ci_source"):
                    from ci_core.github_source import check_current

                    try:
                        check_current(client, run["_ci_source"])
                    except ValueError:
                        return {"status": "completed"}, True
                return status, True
            except Exception as exc:
                logging.warning(
                    "run status unavailable: %s (%s)", run["id"], type(exc).__name__
                )
                return None, False

        statuses = {}
        new_unavailable = set()
        if len(unique_runs) == 1:
            ident, run = next(iter(unique_runs.items()))
            current, ok = _check_one(run)
            statuses[ident] = current
            if not ok:
                new_unavailable.add(ident)
        elif len(unique_runs) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(unique_runs))) as pool:
                futures = {
                    ident: pool.submit(_check_one, run)
                    for ident, run in unique_runs.items()
                }
                for ident, future in futures.items():
                    current, ok = future.result()
                    statuses[ident] = current
                    if not ok:
                        new_unavailable.add(ident)
        self.unavailable_runs = new_unavailable

        for key, r in active_records:
            run = r["run"]
            ident = run_key(run)
            current = statuses[ident]
            if current is None:
                continue
            if run.get("_ci_provider") == CLI_PROVIDER:
                self._sync_cli_timeout_state(
                    key,
                    r,
                    current.get("admin_timeout_minute"),
                    current.get("timeout_minute"),
                    has_admin="admin_timeout_minute" in current,
                    change_count=current.get("timeout_change_count"),
                )
            superseded = current.get("run_attempt", r["run"].get("run_attempt", 1)) > r[
                "run"
            ].get("run_attempt", 1)
            if current.get("status") == "completed" or superseded:
                active_lock = getattr(self, "_active_lock", None)
                with (
                    active_lock
                    if isinstance(active_lock, type(threading.Lock()))
                    else ExitStack()
                ):
                    entry = self.active.get(key)
                if entry is not None:
                    entry[1].set()
                elif r["phase"] == "QUEUED":
                    if isinstance(getattr(self, "_pending_cancels", None), dict):
                        with self._cancel_lock:
                            self._pending_cancels[key] = (
                                "CI Run ended or source changed before launch"
                            )
                    else:
                        self.finish(
                            key,
                            "CANCELLED",
                            130,
                            ["CI Run ended or source changed before launch"],
                        )
                    self._notify_wake()
            elif (
                Router._zone_name(self) == "yellow"
                and run.get("_ci_provider") != CLI_PROVIDER
                and not r.get("progress_id")
                and (
                    r["item"]["kind"] != "worker_probe"
                    or _is_self_smoke(run)
                    or _is_pr_smoke(run)
                    or run.get("_ci_infra") is True
                )
            ):
                self.maybe_ack(key, r)
        # Limit only external discovery on Yellow. Broker-backed Test Workers read
        # the Main Worker's in-memory run cache over Unix socket with zero HTTP calls.
        now = time.monotonic()
        closing = getattr(self, "_closing", None)
        if isinstance(closing, threading.Event) and closing.is_set():
            return
        if (
            Router._zone_name(self) != "yellow"
            or getattr(self, "_broker_active", False) is True
            or now >= self.next_discovery
        ):
            self.next_discovery = now + 60
            discovered = self.client.running_workflows()
            if isinstance(closing, threading.Event) and closing.is_set():
                return
            if getattr(self, "_supervisor_active", False) is True:
                self.supervisor.update_cached_runs(discovered)
            self.receive(discovered)
        if getattr(self, "_supervisor_active", False) is True:
            self.supervisor.tick_watchdog(
                self.client,
                check_remote_every=300.0
                if Router._zone_name(self) == "yellow"
                else 60.0,
            )
        if (
            getattr(self, "_coordinator_active", False) is True
            and getattr(self, "is_test", False) is not True
            and now >= getattr(self, "_next_quarantine_reconcile", 0.0)
        ):
            self._next_quarantine_reconcile = now + 30.0
            try:
                if any(
                    doc.get("state") == "REVOKE_FAILED"
                    for doc in self.coordinator.all_active_leases()
                ):
                    self.coordinator.reconcile_quarantined_leases()
            except Exception:
                logging.warning("lease reconciliation tick failed", exc_info=True)

    def tick(self):
        # Outbox survives completed GitHub Runs; never depend on an active-run listing.
        self.flush()
        Router.poll_external(self)
        Router._apply_pending_cancels(self)
        self.consume_control()
        self.pump()
        self.flush()

    def has_active_work(self):
        with self._post_lock:
            has_post = bool(self._post_futures)
        with self._active_lock:
            has_active = bool(self.active)
        return bool(
            has_active
            or has_post
            or (self.supervisor and self.supervisor.has_test_workers())
        )

    def close(self):
        self._closing.set()
        if self.config_executor:
            self.config_executor.shutdown(wait=False, cancel_futures=True)
        self._complete_active()
        with self._active_lock:
            entries = list(self.active.values())
        for future, event, _ in entries:
            if not future.done():
                event.set()
        self.prep_pool.shutdown(wait=False, cancel_futures=True)
        self.training.shutdown(wait=True)
        self.light.shutdown(wait=True)
        self.post_pool.shutdown(wait=True)
        self._progress_pool.shutdown(wait=True)
        self._complete_active()
        self._reap_post_tasks()
        self.flush()
        if hasattr(self.state, "close"):
            self.state.close()
