"""End-to-end failure-mode STs for Control Center CLI task dispatch, rollback, and cancel."""

from __future__ import annotations

import copy
import io
import json
import math
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from ci_core.contract import CLI_PROVIDER, digest, parse_plan
from ci_core.control_client import TARGET_BYTES, ControlClient
from ci_core.control_tasks import ControlCenterTaskClient
from ci_core.egress_policy import Egress, estimate_http1_request_bytes
from ci_core.gitcode import MultiPlatformClient
from ci_core.reporting import cli_result_payload, report
from ci_core.router import Router
from ci_core.ssh_runner import agent_cancel_all, agent_finalize_all
from tests.scenarios import write_workspace

SHA = "a" * 40
DIGEST = "b" * 64
VERSION_ID = "7c1e9a0b42d3"
CONTROL_TOKEN = "control-machine-token-123456"

# Exact Control Center (PR #95) wire validators.
RANK_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,32}\Z")
STAGE_KEY = re.compile(r"^[A-Za-z0-9_.-]{1,64}\Z")
NO_CTRL = re.compile(r"^[^\x00-\x1f\x7f]+\Z")
RUNNING_STATUSES = frozenset({"staging", "running", "cancelling"})
TERMINAL_STATUSES = frozenset({"passed", "failed", "timed_out", "cancelled"})
WORKER_REPORT_STATUSES = frozenset(
    {"queued", "staging", "running", "passed", "failed", "timed_out", "cancelled"}
)
MAX_RUNNING_PER_USER = 2
REPORT_BODY_LIMIT = 1999


def _parse_agent_invocation(script: str) -> tuple[str, dict]:
    tokens = shlex.split(script)
    assert len(tokens) == 4, f"unexpected agent command: {script!r}"
    assert tokens[0] == "lite-actions-agent"
    assert tokens[2] == "--payload"
    return tokens[1], json.loads(tokens[3])


def _sample_cli_task(
    task_id: str = "20261211-093015-a00888888",
    *,
    worker: str | None = "blue",
    pool: str = "pool_blue",
    nnodes: int = 2,
    ngpus: int = 8,
    submit_ms: int = 450,
    user: str = "a00888888",
    status: str = "queued",
    queue_priority: int = 1,
    created_at: str = "2026-12-11T01:30:15Z",
) -> dict:
    task = {
        "task_id": task_id,
        "task_name": "base-accuracy",
        "user": user,
        "user_id": user,
        "uid": 1001,
        "pool": pool,
        "status": status,
        "queue_priority": queue_priority,
        "created_at": created_at,
        "image_ref": f"10.200.0.209:5000/{user}/vllm-ascend@sha256:{DIGEST}",
        "gitea_repo": f"{user}/vllm-ascend",
        "git_ref": f"refs/runs/{task_id}",
        "git_commit": SHA,
        "nnodes": nnodes,
        "ngpus_per_node": ngpus,
        "commands": {
            "0": "benchmarks/kimi_k3/start_prefill.sh",
            "1": "benchmarks/kimi_k3/start_decode.sh",
        }
        if nnodes == 2
        else {"0": "python -c 'print(1)'"},
        "env": {
            "MODEL_PATH": "/mnt/share_assets/models/Kimi-K3",
            "LD_LIBRARY_PATH": f"/mnt/share/{user}/lib:${{LD_LIBRARY_PATH:-}}",
        },
        "node_env": {"0": {"ROLE": "prefill"}, "1": {"ROLE": "decode"}}
        if nnodes == 2
        else {},
        "timeout_minute": 30,
        "version_id": VERSION_ID,
        "submit_ms": submit_ms,
    }
    if worker is not None:
        task["worker"] = worker
    return task


def _configure_two_node_pool(
    root: Path,
    *,
    assets_groups: tuple[str, str],
    include_yellow_pool: bool = False,
) -> list[dict]:
    write_workspace(root)
    pool_path = root / "config/pools.json"
    pools = json.loads(pool_path.read_text())
    pool = pools["pool_blue"]
    pool["type"] = "ascend-a5"
    pool["process_indexing"] = "card"
    for idx, node in enumerate(pool["nodes"]):
        node["device_ids"] = list(range(8))
        node["allocation_groups"] = [{"devices": list(range(8)), "verified": True}]
        node["capabilities"] = ["train", "npu_smoke", "cli"]
        node["assets_group"] = assets_groups[idx]
    pool["verified_multinode_allocations"] = [
        [
            {"host_id": node["host_id"], "devices": list(range(8))}
            for node in pool["nodes"]
        ]
    ]
    if include_yellow_pool:
        yellow_node = {
            "host_id": "192.0.2.20:22",
            "ssh": "192.0.2.20:22",
            "node_ip": "192.0.2.20",
            "device_ids": list(range(8)),
            "allocation_groups": [{"devices": list(range(8)), "verified": True}],
            "capabilities": ["train", "npu_smoke", "cli"],
            "assets_group": "211",
            "environments": pool["nodes"][0]["environments"],
        }
        pools["pool_yellow"] = {
            "owner": "yellow",
            "enabled": True,
            "type": "ascend-a5",
            "process_indexing": "card",
            "max_jobs_per_host": 1,
            "nodes": [yellow_node],
            "verified_multinode_allocations": [],
        }
    pool_path.write_text(json.dumps(pools))
    return pool["nodes"]


class FakeControlServer:
    """In-process Control Center enforcing PR #95 wire validators."""

    def __init__(
        self,
        tasks: list[dict],
        *,
        pool_owners: dict[str, str] | None = None,
        retry_after_409: str = "0.05",
    ):
        self.lock = threading.Lock()
        self.tasks = {t["task_id"]: copy.deepcopy(t) for t in tasks}
        self.pool_owners = dict(pool_owners or {})
        self.retry_after_409 = retry_after_409
        self.results: dict[str, dict] = {}
        self.statuses: list[dict] = []
        self.rejected_409: list[str] = []
        self.last_request_bytes: dict[str, int] = {}

    def _validate_report_payload(self, data: dict) -> None:
        encoded = json.dumps(
            data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(encoded) > REPORT_BODY_LIMIT:
            raise ValueError(
                f"BODY_TOO_LARGE: {len(encoded)} > {REPORT_BODY_LIMIT} bytes"
            )
        status = data.get("status")
        if status is not None and status not in WORKER_REPORT_STATUSES:
            raise ValueError(f"invalid report status: {status!r}")
        if "exit_codes" in data and data["exit_codes"] is not None:
            exit_codes = data["exit_codes"]
            if not isinstance(exit_codes, dict) or len(exit_codes) > 256:
                raise ValueError("invalid exit_codes")
            for key, value in exit_codes.items():
                if not isinstance(key, str) or not RANK_KEY.fullmatch(key):
                    raise ValueError(f"invalid exit_codes key (RANK_KEY): {key!r}")
                if type(value) is not int or not -255 <= value <= 65535:
                    raise ValueError(f"invalid exit_code value: {value!r}")
        if "stage_timings" in data and data["stage_timings"] is not None:
            timings = data["stage_timings"]
            if not isinstance(timings, dict) or len(timings) > 64:
                raise ValueError("invalid stage_timings")
            for key, value in timings.items():
                if not isinstance(key, str) or not STAGE_KEY.fullmatch(key):
                    raise ValueError(f"invalid stage_timings key: {key!r}")
                if (
                    type(value) not in (int, float)
                    or not math.isfinite(value)
                    or value < 0
                ):
                    raise ValueError(f"invalid stage_timings value: {value!r}")
        if "allocated_nodes" in data and data["allocated_nodes"] is not None:
            nodes = data["allocated_nodes"]
            if not isinstance(nodes, list) or len(nodes) > 256:
                raise ValueError("invalid allocated_nodes")
            for item in nodes:
                if isinstance(item, str):
                    if not item or len(item) > 128 or not NO_CTRL.fullmatch(item):
                        raise ValueError(f"invalid allocated_node: {item!r}")
                elif not isinstance(item, dict):
                    raise ValueError(f"invalid allocated_node entry: {item!r}")

    def handle(
        self,
        method: str,
        path: str,
        data=None,
        *,
        timeout: int = 15,
        caller_worker: str | None = None,
    ):
        with self.lock:
            if method == "GET" and path == "/api/v1/worker/tasks":
                return {"tasks": [copy.deepcopy(t) for t in self.tasks.values()]}
            parts = path.strip("/").split("/")
            if len(parts) == 5 and parts[:4] == ["api", "v1", "worker", "tasks"]:
                task_id = parts[4]
                if method == "GET":
                    task = self.tasks[task_id]
                    owner = self.pool_owners.get(task["pool"])
                    if caller_worker and owner and owner != caller_worker:
                        raise urllib.error.HTTPError(
                            f"https://control.example.test{path}",
                            403,
                            "Forbidden",
                            {},
                            io.BytesIO(b'{"error":"POOL_OWNER_MISMATCH"}'),
                        )
                    return {"task": copy.deepcopy(task)}
            if len(parts) == 6 and parts[:4] == ["api", "v1", "worker", "tasks"]:
                task_id, sub = parts[4], parts[5]
                if method == "POST" and sub == "report":
                    self._validate_report_payload(data)
                    task = self.tasks[task_id]
                    owner = self.pool_owners.get(task["pool"])
                    if caller_worker and owner and owner != caller_worker:
                        raise urllib.error.HTTPError(
                            f"https://control.example.test{path}",
                            403,
                            "Forbidden",
                            {},
                            io.BytesIO(b'{"error":"POOL_OWNER_MISMATCH"}'),
                        )
                    current_status = str(task.get("status") or "queued").lower()
                    requested_status = str(data.get("status") or "").lower()
                    if (
                        current_status == "queued"
                        and requested_status in RUNNING_STATUSES
                    ):
                        user_id = task.get("user_id") or task.get("user")
                        running_count = sum(
                            1
                            for other_id, other in self.tasks.items()
                            if other_id != task_id
                            and (other.get("user_id") or other.get("user")) == user_id
                            and str(other.get("status") or "").lower()
                            in RUNNING_STATUSES
                        )
                        if running_count >= MAX_RUNNING_PER_USER:
                            self.rejected_409.append(task_id)
                            raise urllib.error.HTTPError(
                                f"https://control.example.test{path}",
                                409,
                                "Conflict",
                                {"Retry-After": self.retry_after_409},
                                io.BytesIO(
                                    json.dumps({"error": "USER_RUNNING_LIMIT"}).encode()
                                ),
                            )
                    if current_status == "cancelling":
                        if requested_status in TERMINAL_STATUSES:
                            next_status = requested_status
                        else:
                            next_status = "cancelling"
                    else:
                        next_status = requested_status or current_status
                    task["status"] = next_status
                    if "allocated_nodes" in data:
                        task["allocated_nodes"] = copy.deepcopy(data["allocated_nodes"])
                    if next_status in TERMINAL_STATUSES:
                        self.results[task_id] = copy.deepcopy(data)
                    else:
                        self.statuses.append(copy.deepcopy(data))
                    return {
                        "ok": True,
                        "cancel_requested": next_status == "cancelling",
                    }
            raise ValueError(f"unexpected Control Center call: {method} {path}")

    def request_cancel(self, task_id: str) -> None:
        with self.lock:
            self.tasks[task_id]["status"] = "cancelling"
            self.tasks[task_id]["cancel_requested"] = True

    def mark_finished(self, task_id: str, status: str = "passed") -> None:
        with self.lock:
            self.tasks[task_id]["status"] = status

    def move_up(self, task_id: str) -> None:
        """Swap queue_priority with the immediate queued predecessor in the same pool."""
        with self.lock:
            target = self.tasks[task_id]
            queued = sorted(
                (
                    t
                    for t in self.tasks.values()
                    if str(t.get("status") or "").lower() == "queued"
                    and t["pool"] == target["pool"]
                ),
                key=lambda t: (
                    t.get("queue_priority", 10**12),
                    t.get("created_at", ""),
                    t["task_id"],
                ),
            )
            idx = next(i for i, t in enumerate(queued) if t["task_id"] == task_id)
            assert idx > 0, f"{task_id} is already at head of queue"
            pred = queued[idx - 1]
            pred_prio = pred["queue_priority"]
            pred["queue_priority"] = target["queue_priority"]
            target["queue_priority"] = pred_prio


def _make_client(
    state_dir: Path,
    server: FakeControlServer,
    *,
    worker: str = "blue",
    url: str = "https://control.example.test",
    token: str = CONTROL_TOKEN,
    owned_pools=None,
    clock=None,
) -> tuple[ControlCenterTaskClient, MultiPlatformClient]:
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "state_dir": str(state_dir),
        "daily_upload_bytes": 10 * 1024 * 1024,
        "control_center": {"url": url, "ci_reserve_bytes": 0},
    }
    policy = Egress(worker, cfg, clock=clock or time.time)
    task_client = ControlCenterTaskClient(
        worker, cfg, token, policy=policy, owned_pools=owned_pools
    )

    def routed_request(method: str, path: str, data=None, *, timeout: int = 15):
        req = task_client._build_request(method, path, data)
        policy.before(req, repo="", provider="control")
        size = estimate_http1_request_bytes(req)
        server.last_request_bytes[path] = size
        return server.handle(method, path, data, timeout=timeout, caller_worker=worker)

    task_client.request = routed_request
    return task_client, MultiPlatformClient(None, {}, control_tasks=task_client)


class CliTaskDispatchEndToEndST(unittest.TestCase):
    def test_st1_multinode_cli_prepare_failure_rolls_back_all_nodes_and_releases_lease(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_two_node_pool(root, assets_groups=("209", "209"))
            host0, host1 = nodes[0]["host_id"], nodes[1]["host_id"]
            ssh_to_host = {n["ssh"]: n["host_id"] for n in nodes}
            task = _sample_cli_task(submit_ms=450)
            task_id = task["task_id"]
            server = FakeControlServer([task], pool_owners={"pool_blue": "blue"})
            _, client = _make_client(root / "state", server)

            calls_lock = threading.Lock()
            calls: list[tuple[str, str, dict]] = []

            def fake_transport_run(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_invocation(script)
                host_id = ssh_to_host[host]
                with calls_lock:
                    calls.append((host_id, action, payload))
                if action == "prepare":
                    if host_id == host1:
                        return subprocess.CompletedProcess(
                            ["ssh"],
                            1,
                            stdout=json.dumps(
                                {"error": "docker pull failed: 401 unauthorized"}
                            )
                            + "\n",
                            stderr="",
                        )
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"staged_at": 1700000000, "stage_a_ms": 1200})
                        + "\n",
                        stderr="",
                    )
                if action == "cancel":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"cancelled": True, "lease_released": True})
                        + "\n",
                        stderr="",
                    )
                raise AssertionError(
                    f"unexpected action after prepare failure: {action}"
                )

            env = {
                "LITE_ACTIONS_STATE_DIR": str(root / "state"),
                "LITE_ACTIONS_SHARED_LOCK_ROOT": str(root / "locks"),
            }
            with (
                patch.dict(os.environ, env, clear=False),
                patch("ci_core.transport.run", side_effect=fake_transport_run),
            ):
                router = Router(root, "blue", client, "bot")
                try:
                    router.tick()
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and task_id not in server.results:
                        router.tick()
                        time.sleep(0.05)
                finally:
                    router.close()

            self.assertIn(task_id, server.results)
            reported = server.results[task_id]
            self.assertEqual(reported["status"], "failed")
            self.assertEqual(reported["result_status"], "INFRA_ERROR")
            self.assertTrue(reported["cleanup_verified"])
            self.assertEqual(reported["version_id"], VERSION_ID)
            # Rank-keyed exit_codes matching Control Center RANK_KEY.
            self.assertEqual(reported["exit_codes"], {"0": 0, "1": 1})
            self.assertEqual(reported["allocated_nodes"], [host0, host1])
            self.assertEqual(reported["assets_group"], "209")
            self.assertEqual(reported["assets_groups"], {host0: "209", host1: "209"})
            self.assertEqual(reported["stage_timings"]["submit_ms"], 450)
            self.assertEqual(reported["stage_timings"]["stage_a_ms"], 1200)
            self.assertTrue(
                any(host1 in line for line in reported["last_20_lines"]),
                f"failing host {host1} missing from {reported['last_20_lines']}",
            )
            staging_updates = [
                s
                for s in server.statuses
                if s.get("task_id") == task_id and s.get("status") == "staging"
            ]
            self.assertEqual(len(staging_updates), 1)
            self.assertEqual(staging_updates[0]["allocated_nodes"], [host0, host1])

            actions_by_host = {}
            for host_id, action, payload in calls:
                actions_by_host.setdefault(host_id, []).append((action, payload))
            self.assertEqual(
                [a for a, _ in actions_by_host[host0]], ["prepare", "cancel"]
            )
            self.assertEqual(
                [a for a, _ in actions_by_host[host1]], ["prepare", "cancel"]
            )
            self.assertEqual(actions_by_host[host0][1][1]["reason"], "prepare_rollback")
            self.assertEqual(actions_by_host[host1][1][1]["reason"], "prepare_rollback")
            self.assertEqual(router.coordinator.all_active_leases(), [])

    def test_st2_running_cli_task_cancelled_via_control_center_propagates_to_all_nodes(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_two_node_pool(root, assets_groups=("209", "211"))
            host0, host1 = nodes[0]["host_id"], nodes[1]["host_id"]
            ssh_to_host = {n["ssh"]: n["host_id"] for n in nodes}
            task = _sample_cli_task(task_id="20261211-094420-a00888888", submit_ms=300)
            task_id = task["task_id"]
            expected_result_dir = (
                f"/mnt/share/lite-actions/results/a00888888/{task_id}/"
            )
            server = FakeControlServer([task], pool_owners={"pool_blue": "blue"})
            _, client = _make_client(root / "state", server)

            run_started = {host0: threading.Event(), host1: threading.Event()}
            stop_run = {host0: threading.Event(), host1: threading.Event()}
            calls_lock = threading.Lock()
            calls: list[tuple[str, str, dict]] = []

            def fake_transport_run(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_invocation(script)
                host_id = ssh_to_host[host]
                with calls_lock:
                    calls.append((host_id, action, payload))
                if action == "prepare":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps(
                            {
                                "staged_at": 1700000100,
                                "stage_a_ms": 800 if host_id == host0 else 950,
                            }
                        )
                        + "\n",
                        stderr="",
                    )
                if action == "run":
                    run_started[host_id].set()
                    stop_run[host_id].wait(timeout=10.0)
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        130,
                        stdout=json.dumps(
                            {"exit_code": 130, "tail": [f"{host_id} stopped"]}
                        )
                        + "\n",
                        stderr="",
                    )
                if action == "cancel":
                    stop_run[host_id].set()
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"cancelled": True, "lease_released": True})
                        + "\n",
                        stderr="",
                    )
                if action == "finalize":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps(
                            {
                                "result_dir": expected_result_dir,
                                "lease_released": True,
                                "stage_b_ms": 1400,
                                "stage_c_ms": 2100,
                            }
                        )
                        + "\n",
                        stderr="",
                    )
                raise AssertionError(f"unexpected action: {action}")

            env = {
                "LITE_ACTIONS_STATE_DIR": str(root / "state"),
                "LITE_ACTIONS_SHARED_LOCK_ROOT": str(root / "locks"),
            }
            with (
                patch.dict(os.environ, env, clear=False),
                patch("ci_core.transport.run", side_effect=fake_transport_run),
            ):
                router = Router(root, "blue", client, "bot")
                try:
                    router.tick()
                    self.assertTrue(run_started[host0].wait(timeout=5.0))
                    self.assertTrue(run_started[host1].wait(timeout=5.0))
                    server.request_cancel(task_id)
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and task_id not in server.results:
                        router.tick()
                        time.sleep(0.05)
                finally:
                    router.close()

            self.assertIn(task_id, server.results)
            reported = server.results[task_id]
            self.assertEqual(reported["status"], "cancelled")
            self.assertEqual(reported["result_status"], "CANCELLED")
            self.assertEqual(reported["exit_code"], 130)
            self.assertEqual(reported["result_dir"], expected_result_dir)
            self.assertEqual(reported["version_id"], VERSION_ID)
            self.assertEqual(reported["exit_codes"], {"0": 130, "1": 130})
            self.assertEqual(reported["allocated_nodes"], [host0, host1])
            self.assertTrue(reported["cleanup_verified"])
            self.assertEqual(reported["assets_group"], "mixed")
            self.assertEqual(reported["assets_groups"], {host0: "209", host1: "211"})
            self.assertEqual(
                reported["stage_timings"],
                {
                    "submit_ms": 300,
                    "stage_a_ms": 950,
                    "stage_b_ms": 1400,
                    "stage_c_ms": 2100,
                },
            )
            reported_phases = [
                (s.get("status"), s.get("allocated_nodes"))
                for s in server.statuses
                if s.get("task_id") == task_id
            ]
            self.assertEqual(
                reported_phases,
                [("staging", [host0, host1]), ("running", [host0, host1])],
            )

            cancelled_hosts = {
                host_id
                for host_id, action, payload in calls
                if action == "cancel" and payload.get("reason") == "cancelled"
            }
            finalized_hosts = {
                host_id for host_id, action, _ in calls if action == "finalize"
            }
            self.assertEqual(cancelled_hosts, {host0, host1})
            self.assertEqual(finalized_hosts, {host0, host1})
            self.assertEqual(router.coordinator.all_active_leases(), [])

    def test_st3_parse_plan_rejects_unsafe_cli_plans(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = FakeControlServer([_sample_cli_task()])
            task_client, _ = _make_client(Path(tmp), server, owned_pools={"pool_blue"})
            runs = task_client.running_workflows()
            self.assertEqual(len(runs), 1)
            run = runs[0]
            valid_plan = task_client.ci_request(run)
            self.assertIsNotNone(valid_plan)
            # Baseline canonical plan must pass.
            parse_plan(valid_plan, run, CLI_PROVIDER, repo=run["_ci_repo"])

            def redigest(plan: dict) -> dict:
                updated = copy.deepcopy(plan)
                updated.pop("plan_digest", None)
                updated["plan_digest"] = digest(updated)
                return updated

            # 1. Mutable image_ref without @sha256: digest.
            no_digest = copy.deepcopy(valid_plan)
            no_digest["cases"][0]["cli"]["image_ref"] = (
                "10.200.0.209:5000/a00888888/vllm-ascend:latest"
            )
            with self.assertRaisesRegex(ValueError, "image_ref"):
                parse_plan(redigest(no_digest), run, CLI_PROVIDER, repo=run["_ci_repo"])

            # 2. Shell injection in image_ref, git_ref, env value, and newline in command.
            bad_image = copy.deepcopy(valid_plan)
            bad_image["cases"][0]["cli"]["image_ref"] = (
                f"10.200.0.209:5000/a/b;rm -rf /@sha256:{DIGEST}"
            )
            with self.assertRaisesRegex(ValueError, "image_ref"):
                parse_plan(redigest(bad_image), run, CLI_PROVIDER, repo=run["_ci_repo"])

            bad_ref = copy.deepcopy(valid_plan)
            bad_ref["cases"][0]["cli"]["git_ref"] = "refs/heads/main"
            with self.assertRaisesRegex(ValueError, "git_ref"):
                parse_plan(redigest(bad_ref), run, CLI_PROVIDER, repo=run["_ci_repo"])

            bad_env = copy.deepcopy(valid_plan)
            bad_env["cases"][0]["cli"]["env"]["MODEL_PATH"] = "$(id)"
            with self.assertRaisesRegex(ValueError, "env"):
                parse_plan(redigest(bad_env), run, CLI_PROVIDER, repo=run["_ci_repo"])

            bad_cmd = copy.deepcopy(valid_plan)
            bad_cmd["cases"][0]["cli"]["commands"]["0"] = "echo ok\nrm -rf /"
            with self.assertRaisesRegex(ValueError, "command"):
                parse_plan(redigest(bad_cmd), run, CLI_PROVIDER, repo=run["_ci_repo"])

            # 3. Invalid rank in commands and node_env.
            bad_rank = copy.deepcopy(valid_plan)
            bad_rank["cases"][0]["cli"]["commands"] = {
                "0": "echo 0",
                "2": "echo out-of-range",
            }
            with self.assertRaisesRegex(ValueError, "rank"):
                parse_plan(redigest(bad_rank), run, CLI_PROVIDER, repo=run["_ci_repo"])

            bad_node_env = copy.deepcopy(valid_plan)
            bad_node_env["cases"][0]["cli"]["node_env"] = {"9": {"FOO": "bar"}}
            with self.assertRaisesRegex(ValueError, "node_env"):
                parse_plan(
                    redigest(bad_node_env), run, CLI_PROVIDER, repo=run["_ci_repo"]
                )

            # 4. Oversized resource topology (nnodes / ngpus_per_node) and timeout.
            too_many_nodes = copy.deepcopy(valid_plan)
            too_many_nodes["cases"][0]["resources"]["nodes"] = 32
            too_many_nodes["cases"][0]["cli"]["nnodes"] = 32
            too_many_nodes["cases"][0]["cli"]["commands"] = {
                str(i): "echo ok" for i in range(32)
            }
            with self.assertRaisesRegex(ValueError, "resource|topology"):
                parse_plan(
                    redigest(too_many_nodes), run, CLI_PROVIDER, repo=run["_ci_repo"]
                )

            too_many_gpus = copy.deepcopy(valid_plan)
            too_many_gpus["cases"][0]["resources"]["devices_per_node"] = 32
            too_many_gpus["cases"][0]["cli"]["ngpus_per_node"] = 32
            with self.assertRaisesRegex(ValueError, "resource|topology"):
                parse_plan(
                    redigest(too_many_gpus), run, CLI_PROVIDER, repo=run["_ci_repo"]
                )

            oversized_timeout = copy.deepcopy(valid_plan)
            oversized_timeout["cases"][0]["execution_timeout_seconds"] = 300 * 60
            oversized_timeout["cases"][0]["cli"]["timeout_minute"] = 300
            with self.assertRaisesRegex(ValueError, "timeout"):
                parse_plan(
                    redigest(oversized_timeout), run, CLI_PROVIDER, repo=run["_ci_repo"]
                )

    def test_st4_yellow_cross_zone_isolation_409_cap_and_queue_priority_reorder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _configure_two_node_pool(
                root, assets_groups=("209", "209"), include_yellow_pool=True
            )
            # Two cross-zone Blue tasks (explicit worker="blue" and omitted worker on pool_blue)
            # must NEVER be admitted or failed by the Yellow worker.
            blue_explicit = _sample_cli_task(
                task_id="20261211-100001-a00888888",
                worker="blue",
                pool="pool_blue",
                nnodes=1,
            )
            blue_implicit = _sample_cli_task(
                task_id="20261211-100002-a00888888",
                worker=None,
                pool="pool_blue",
                nnodes=1,
            )
            # Two already-running tasks for the same user saturate MAX_RUNNING_PER_USER=2.
            running_1 = _sample_cli_task(
                task_id="20261211-090001-a00888888",
                worker="blue",
                pool="pool_blue",
                nnodes=1,
                status="running",
            )
            running_2 = _sample_cli_task(
                task_id="20261211-090002-a00888888",
                worker="blue",
                pool="pool_blue",
                nnodes=1,
                status="running",
            )
            # Two queued Yellow tasks: task_a initially ahead of task_b.
            task_a = _sample_cli_task(
                task_id="20261211-100010-a00888888",
                worker="yellow",
                pool="pool_yellow",
                nnodes=1,
                queue_priority=1,
                created_at="2026-12-11T02:00:10Z",
            )
            task_b = _sample_cli_task(
                task_id="20261211-100011-a00888888",
                worker="yellow",
                pool="pool_yellow",
                nnodes=1,
                queue_priority=2,
                created_at="2026-12-11T02:00:11Z",
            )
            server = FakeControlServer(
                [blue_explicit, blue_implicit, running_1, running_2, task_a, task_b],
                pool_owners={"pool_blue": "blue", "pool_yellow": "yellow"},
                retry_after_409="0.05",
            )
            virtual_now = [time.time()]

            def advancing_clock():
                virtual_now[0] += 10.0
                return virtual_now[0]

            _, client = _make_client(
                root / "state",
                server,
                worker="yellow",
                clock=advancing_clock,
            )

            launch_order: list[str] = []
            launch_lock = threading.Lock()

            def fake_transport_run(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_invocation(script)
                if action == "prepare":
                    with launch_lock:
                        launch_order.append(payload["task_id"])
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"staged_at": 1700000200, "stage_a_ms": 250})
                        + "\n",
                        stderr="",
                    )
                if action == "run":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps(
                            {
                                "exit_code": 0,
                                "stage_b_ms": 400,
                                "tail": [f"ok {payload['task_id']}"],
                            }
                        )
                        + "\n",
                        stderr="",
                    )
                if action == "finalize":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps(
                            {
                                "result_dir": f"/mnt/share/lite-actions/results/a00888888/{payload['task_id']}/",
                                "lease_released": True,
                                "stage_c_ms": 120,
                            }
                        )
                        + "\n",
                        stderr="",
                    )
                raise AssertionError(f"unexpected action: {action}")

            env = {
                "LITE_ACTIONS_STATE_DIR": str(root / "state"),
                "LITE_ACTIONS_SHARED_LOCK_ROOT": str(root / "locks"),
            }
            with (
                patch.dict(os.environ, env, clear=False),
                patch("ci_core.transport.run", side_effect=fake_transport_run),
            ):
                router = Router(root, "yellow", client, "bot")
                try:
                    # Tick 1: Yellow discovers task_a & task_b, ignores both Blue tasks,
                    # attempts STAGING for task_a -> gets 409 USER_RUNNING_LIMIT,
                    # releases lease and stays QUEUED without invoking SSH agent!
                    router.tick()
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and not server.rejected_409:
                        router.pump()
                        time.sleep(0.02)
                    # Drain _complete_active so deferred task returns to QUEUED and lease is freed.
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and router.active:
                        router.pump()
                        time.sleep(0.02)

                    self.assertIn(task_a["task_id"], server.rejected_409)
                    self.assertEqual(launch_order, [])
                    self.assertEqual(router.coordinator.all_active_leases(), [])
                    admitted_ids = {
                        rec["run"]["id"] for rec in router.state.read().values()
                    }
                    self.assertEqual(
                        admitted_ids, {task_a["task_id"], task_b["task_id"]}
                    )
                    self.assertNotIn(blue_explicit["task_id"], server.results)
                    self.assertNotIn(blue_implicit["task_id"], server.results)

                    # Admin calls move-up on task_b, and user's existing running tasks finish.
                    server.move_up(task_b["task_id"])
                    server.mark_finished(running_1["task_id"], "passed")
                    server.mark_finished(running_2["task_id"], "passed")
                    # Allow yellow discovery + 409 backoff to expire.
                    router.next_discovery = 0.0
                    time.sleep(0.08)

                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and not (
                        task_a["task_id"] in server.results
                        and task_b["task_id"] in server.results
                    ):
                        router.tick()
                        time.sleep(0.05)
                finally:
                    router.close()

            # Control Center move-up reordered dispatch: task_b ran BEFORE task_a!
            self.assertEqual(launch_order, [task_b["task_id"], task_a["task_id"]])
            # Yellow reported BOTH staging AND running with allocated_nodes!
            for tid in (task_b["task_id"], task_a["task_id"]):
                phases = [
                    (s.get("status"), s.get("allocated_nodes"))
                    for s in server.statuses
                    if s.get("task_id") == tid
                ]
                self.assertEqual(
                    phases,
                    [("staging", ["192.0.2.20:22"]), ("running", ["192.0.2.20:22"])],
                )
                self.assertEqual(server.results[tid]["status"], "passed")
                self.assertEqual(server.results[tid]["exit_codes"], {"0": 0})
                self.assertEqual(
                    server.results[tid]["allocated_nodes"], ["192.0.2.20:22"]
                )
            # Cross-zone tasks were never touched or reported as failures.
            self.assertEqual(server.tasks[blue_explicit["task_id"]]["status"], "queued")
            self.assertEqual(server.tasks[blue_implicit["task_id"]]["status"], "queued")
            self.assertNotIn(blue_explicit["task_id"], server.results)
            self.assertNotIn(blue_implicit["task_id"], server.results)

    def test_st5_worst_case_2000b_report_trimming_and_compact_tf_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            worst_host = "a" * 67 + ".example.test"  # 80 chars (max control_origin)
            self.assertEqual(len(worst_host), 80)
            worst_token = "T" * 64  # 64 chars (max control token)
            worst_task_id = "20261211-093015-" + ("u" * 112)  # 128 chars (max task_id)
            self.assertEqual(len(worst_task_id), 128)

            task = _sample_cli_task(
                task_id=worst_task_id,
                worker="yellow",
                pool="pool_yellow",
                nnodes=2,
                submit_ms=450,
            )
            server = FakeControlServer([task], pool_owners={"pool_yellow": "yellow"})
            task_client, _ = _make_client(
                state_dir,
                server,
                worker="yellow",
                url=f"https://{worst_host}",
                token=worst_token,
                owned_pools={"pool_yellow"},
            )

            full_20_lines = [f"line-{i:02d}-" + ("x" * 170) for i in range(20)]
            allocation = [
                {"host_id": "192.0.2.10:22", "devices": list(range(8))},
                {"host_id": "192.0.2.11:22", "devices": list(range(8))},
            ]
            run = task_client.running_workflows()[0]
            plan = task_client.ci_request(run)
            item = plan["cases"][0]
            res = report(
                run,
                item,
                plan["plan_digest"],
                "INFRA_ERROR",
                125,
                full_20_lines,
                True,
                cli_result={
                    "version_id": "a" * 64,
                    "exit_codes": {"0": 0, "1": 1},
                    "result_dir": f"/mnt/share/lite-actions/results/a00888888/{worst_task_id}/",
                    "timings": {
                        "submit_ms": 450,
                        "stage_a_ms": 1200,
                        "stage_b_ms": 3400,
                        "stage_c_ms": 500,
                    },
                },
                assets_groups={"192.0.2.10:22": "209", "192.0.2.11:22": "211"},
                allocation=allocation,
            )
            # Even if caller hands an untrimmed 20-line payload directly to send_result,
            # wire shaping + trimming must guarantee < 2000B HTTP/1.1 request size.
            untrimmed = cli_result_payload(
                run, item, res, local_worker="yellow", max_bytes=10000
            )
            task_client.send_result(worst_task_id, untrimmed)

            report_path = f"/api/v1/worker/tasks/{worst_task_id}/report"
            self.assertIn(report_path, server.last_request_bytes)
            self.assertLess(server.last_request_bytes[report_path], 2000)
            reported = server.results[worst_task_id]
            self.assertEqual(reported["status"], "failed")
            self.assertEqual(reported["exit_codes"], {"0": 0, "1": 1})
            self.assertEqual(
                reported["allocated_nodes"], ["192.0.2.10:22", "192.0.2.11:22"]
            )
            self.assertEqual(
                reported["stage_timings"],
                {
                    "submit_ms": 450,
                    "stage_a_ms": 1200,
                    "stage_b_ms": 3400,
                    "stage_c_ms": 500,
                },
            )

            # Verify ControlClient TF telemetry event omits unbounded ecs/tms and stays < TARGET_BYTES.
            cfg = {
                "state_dir": str(state_dir),
                "daily_upload_bytes": 10 * 1024 * 1024,
                "control_center": {"url": f"https://{worst_host}"},
            }
            control = ControlClient(
                "yellow",
                cfg,
                worst_token,
                Egress("yellow", cfg),
                threading.Event(),
                lambda: {"records": {}, "devices": [], "queues": {}},
            )
            record = {
                "phase": "PENDING_REPORT",
                "run": run,
                "item": item,
                "allocation": allocation,
                "queued_at": int(time.time()) - 10,
                "phase_timestamps": {
                    "QUEUED": int(time.time()) - 10,
                    "FINISHED": int(time.time()),
                },
                "report": res,
            }
            control._capture({"k1": record})
            tf_events = [
                e for e in control.outbox.view()["events"] if e.get("t") == "TF"
            ]
            self.assertEqual(len(tf_events), 1)
            tf = tf_events[0]
            self.assertNotIn("ecs", tf)
            self.assertNotIn("tms", tf)
            self.assertEqual(tf["vid"], "a" * 64)
            self.assertEqual(tf["ag"], "mixed")
            packet_req = control._request(
                "events",
                {"w": "yellow", "i": control.outbox.view()["instance"], "ev": [tf]},
            )
            self.assertLess(estimate_http1_request_bytes(packet_req), TARGET_BYTES)

    def test_st6_prepare_exception_rollback_hung_grace_cancel_and_explicit_lease_release(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_two_node_pool(root, assets_groups=("209", "209"))
            host0, host1 = nodes[0]["host_id"], nodes[1]["host_id"]
            ssh_to_host = {n["ssh"]: n["host_id"] for n in nodes}

            # Part A: Unexpected exception during prepare triggers prepare_rollback across
            # all sibling nodes and releases coordinator leases with zero quarantine.
            task_a = _sample_cli_task(task_id="20261211-110001-a00888888")
            server_a = FakeControlServer([task_a], pool_owners={"pool_blue": "blue"})
            _, client_a = _make_client(root / "state_a", server_a)
            calls_a: list[tuple[str, str, dict]] = []
            calls_lock = threading.Lock()

            def prepare_boom_transport(
                host, script, *, timeout=90, check=True, stdin=None
            ):
                action, payload = _parse_agent_invocation(script)
                host_id = ssh_to_host[host]
                with calls_lock:
                    calls_a.append((host_id, action, payload))
                if action == "prepare":
                    if host_id == host1:
                        raise ValueError("unexpected prepare serializer crash")
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"staged_at": 1700000300, "stage_a_ms": 500})
                        + "\n",
                        stderr="",
                    )
                if action == "cancel":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"cancelled": True, "lease_released": True})
                        + "\n",
                        stderr="",
                    )
                raise AssertionError(f"unexpected action: {action}")

            env_a = {
                "LITE_ACTIONS_STATE_DIR": str(root / "state_a"),
                "LITE_ACTIONS_SHARED_LOCK_ROOT": str(root / "locks_a"),
            }
            with (
                patch.dict(os.environ, env_a, clear=False),
                patch("ci_core.transport.run", side_effect=prepare_boom_transport),
            ):
                router_a = Router(root, "blue", client_a, "bot")
                try:
                    router_a.tick()
                    deadline = time.monotonic() + 10.0
                    while (
                        time.monotonic() < deadline
                        and task_a["task_id"] not in server_a.results
                    ):
                        router_a.tick()
                        time.sleep(0.05)
                finally:
                    router_a.close()

            rep_a = server_a.results[task_a["task_id"]]
            self.assertEqual(rep_a["status"], "failed")
            self.assertEqual(rep_a["result_status"], "INFRA_ERROR")
            self.assertTrue(rep_a["cleanup_verified"])
            self.assertEqual(set(rep_a["exit_codes"]), {"0", "1"})
            self.assertEqual(router_a.coordinator.all_active_leases(), [])
            rolled_back = {
                h
                for h, action, payload in calls_a
                if action == "cancel" and payload.get("reason") == "prepare_rollback"
            }
            self.assertEqual(rolled_back, {host0, host1})

            # Part B: Explicit lease_released / lease_removed confirmation required
            # (empty / non-JSON stdout with rc=0 MUST NOT confirm release).
            node0 = {**nodes[0], "devices": list(range(8)), "position": 0}
            node1 = {**nodes[1], "devices": list(range(8)), "position": 1}

            def empty_stdout_runner(host, cmd, *, timeout=60, check=False):
                return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")

            revoked_empty, errors_empty, _ = agent_cancel_all(
                [node0],
                "20261211-110002-a00888888",
                "lease-x",
                reason="cleanup",
                runner=empty_stdout_runner,
            )
            self.assertEqual(revoked_empty, set())
            self.assertIn(host0, errors_empty)

            _, fin_revoked_empty, fin_errors_empty = agent_finalize_all(
                [node0],
                {"cli": {"version_id": VERSION_ID}},
                "20261211-110002-a00888888",
                "lease-x",
                exit_codes={"0": 0},
                status="PASS",
                runner=empty_stdout_runner,
            )
            self.assertEqual(fin_revoked_empty, set())
            self.assertIn(host0, fin_errors_empty)

            def explicit_removed_runner(host, cmd, *, timeout=60, check=False):
                return subprocess.CompletedProcess(
                    ["ssh"],
                    0,
                    stdout=json.dumps({"ok": True, "lease_removed": True}) + "\n",
                    stderr="",
                )

            revoked_ok, errors_ok, _ = agent_cancel_all(
                [node1],
                "20261211-110002-a00888888",
                "lease-x",
                reason="cleanup",
                runner=explicit_removed_runner,
            )
            self.assertEqual(revoked_ok, {node1["ssh"]})
            self.assertEqual(errors_ok, {})

            # Part C: Hung run future past grace_deadline triggers agent_cancel_all
            # before agent_finalize_all and still releases coordinator leases cleanly.
            task_c = _sample_cli_task(task_id="20261211-110003-a00888888")
            server_c = FakeControlServer([task_c], pool_owners={"pool_blue": "blue"})
            _, client_c = _make_client(root / "state_c", server_c)
            release_hung = threading.Event()
            event_seq: list[tuple[str, str]] = []
            seq_lock = threading.Lock()

            def hung_run_transport(host, script, *, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_invocation(script)
                host_id = ssh_to_host[host]
                with seq_lock:
                    event_seq.append((host_id, action))
                if action == "prepare":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"staged_at": 1700000400, "stage_a_ms": 200})
                        + "\n",
                        stderr="",
                    )
                if action == "run":
                    if host_id == host0:
                        return subprocess.CompletedProcess(
                            ["ssh"],
                            2,
                            stdout=json.dumps(
                                {"exit_code": 2, "tail": ["rank0 failed"]}
                            )
                            + "\n",
                            stderr="",
                        )
                    # Simulate a hung SSH run process on host1 that ignores initial cancel.
                    release_hung.wait(timeout=5.0)
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        137,
                        stdout=json.dumps({"exit_code": 137}) + "\n",
                        stderr="",
                    )
                if action == "cancel":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps({"cancelled": True, "lease_released": True})
                        + "\n",
                        stderr="",
                    )
                if action == "finalize":
                    return subprocess.CompletedProcess(
                        ["ssh"],
                        0,
                        stdout=json.dumps(
                            {
                                "result_dir": f"/mnt/share/lite-actions/results/a00888888/{task_c['task_id']}/",
                                "lease_released": True,
                                "stage_c_ms": 100,
                            }
                        )
                        + "\n",
                        stderr="",
                    )
                raise AssertionError(f"unexpected action: {action}")

            env_c = {
                "LITE_ACTIONS_STATE_DIR": str(root / "state_c"),
                "LITE_ACTIONS_SHARED_LOCK_ROOT": str(root / "locks_c"),
            }
            try:
                with (
                    patch.dict(os.environ, env_c, clear=False),
                    patch("ci_core.executor._CLI_RUN_GRACE_SECONDS", 0.15),
                    patch("ci_core.transport.run", side_effect=hung_run_transport),
                ):
                    router_c = Router(root, "blue", client_c, "bot")
                    try:
                        router_c.tick()
                        deadline = time.monotonic() + 10.0
                        while (
                            time.monotonic() < deadline
                            and task_c["task_id"] not in server_c.results
                        ):
                            router_c.tick()
                            time.sleep(0.05)
                    finally:
                        router_c.close()
            finally:
                release_hung.set()

            rep_c = server_c.results[task_c["task_id"]]
            self.assertEqual(rep_c["status"], "failed")
            self.assertEqual(rep_c["exit_codes"], {"0": 2, "1": 125})
            self.assertTrue(rep_c["cleanup_verified"])
            self.assertEqual(router_c.coordinator.all_active_leases(), [])
            host1_actions = [action for h, action in event_seq if h == host1]
            # Initial sibling_failed cancel + grace-expiry cancel both occur BEFORE finalize.
            self.assertGreaterEqual(host1_actions.count("cancel"), 2)
            last_cancel_idx = (
                len(host1_actions) - 1 - host1_actions[::-1].index("cancel")
            )
            first_finalize_idx = host1_actions.index("finalize")
            self.assertLess(last_cancel_idx, first_finalize_idx)


if __name__ == "__main__":
    unittest.main()
