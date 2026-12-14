"""End-to-end failure-mode STs for Control Center CLI task dispatch, rollback, and cancel."""

from __future__ import annotations

import copy
import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ci_core.control_tasks import ControlCenterTaskClient
from ci_core.egress_policy import Egress
from ci_core.gitcode import MultiPlatformClient
from ci_core.router import Router
from tests.scenarios import write_workspace

SHA = "a" * 40
DIGEST = "b" * 64
VERSION_ID = "7c1e9a0b42d3"
CONTROL_TOKEN = "control-machine-token-123456"
CC_REPORT_FIELDS = frozenset(
    {
        "status",
        "allocated_nodes",
        "exit_codes",
        "result_dir",
        "assets_group",
        "stage_timings",
        "started_at",
        "finished_at",
    }
)


def _parse_agent_cmd(script: str) -> tuple[str, dict]:
    tokens = shlex.split(script)
    assert len(tokens) == 4 and tokens[0] == "lite-actions-agent"
    assert tokens[2] == "--payload"
    return tokens[1], json.loads(tokens[3])


def _ssh_json(data: dict | None = None, rc: int = 0) -> subprocess.CompletedProcess:
    stdout = json.dumps(data) + "\n" if data is not None else ""
    return subprocess.CompletedProcess(["ssh"], rc, stdout=stdout, stderr="")


def _sample_cli_task(
    task_id: str = "20261211-093015-a00888888",
    *,
    pool: str = "pool_blue",
    nnodes: int = 2,
    submit_ms: int = 450,
    status: str = "queued",
) -> dict:
    return {
        "task_id": task_id,
        "task_name": "base-accuracy",
        "user_id": "a00888888",
        "pool": pool,
        "worker": "blue",
        "status": status,
        "queue_priority": 1,
        "can_start": True,
        "cancel_requested": False,
        "created_at": 1796982000,
        "image_ref": f"10.200.0.209:5000/a00888888/vllm-ascend@sha256:{DIGEST}",
        "gitea_repo": "a00888888/vllm-ascend",
        "git_ref": f"refs/runs/{task_id}",
        "git_commit": SHA,
        "nnodes": nnodes,
        "ngpus_per_node": 8,
        "commands": {
            "0": "benchmarks/kimi_k3/start_prefill.sh",
            "1": "benchmarks/kimi_k3/start_decode.sh",
        },
        "env": {
            "global": {"MODEL_PATH": "/mnt/share_assets/models/Kimi-K3"},
            "nodes": {"0": {"ROLE": "prefill"}, "1": {"ROLE": "decode"}},
        },
        "stage_timings": {"submit_ms": submit_ms},
        "timeout_minute": 30,
        "version_id": VERSION_ID,
    }


def _configure_pools(
    root: Path, *, assets_groups: tuple[str, str], runtime_env: dict | None = None
) -> list[dict]:
    write_workspace(root)
    pool_path = root / "config/pools.json"
    pools = json.loads(pool_path.read_text())
    pool = pools["pool_blue"]
    pool.update(type="ascend-a5", process_indexing="card")
    if runtime_env:
        pool["runtime_env"] = runtime_env
    for idx, node in enumerate(pool["nodes"]):
        node.update(
            device_ids=list(range(8)),
            allocation_groups=[{"devices": list(range(8)), "verified": True}],
            capabilities=["train", "npu_smoke", "cli"],
            assets_group=assets_groups[idx],
        )
    pool["verified_multinode_allocations"] = [
        [{"host_id": n["host_id"], "devices": list(range(8))} for n in pool["nodes"]]
    ]
    pool_path.write_text(json.dumps(pools))
    return pool["nodes"]


class FakeControlServer:
    """Minimal contract-recording stub for Control Center /api/v1/worker/tasks*."""

    def __init__(self, tasks: list[dict]):
        self.lock = threading.Lock()
        self.tasks = {t["task_id"]: copy.deepcopy(t) for t in tasks}
        self.reports: list[tuple[str, dict]] = []

    def request_cancel(self, task_id: str) -> None:
        with self.lock:
            self.tasks[task_id]["cancel_requested"] = True
            self.tasks[task_id]["status"] = "cancelling"

    def handle(self, method: str, path: str, body: dict | None = None) -> dict:
        with self.lock:
            if method == "GET" and path == "/api/v1/worker/tasks":
                return {"tasks": [copy.deepcopy(t) for t in self.tasks.values()]}
            if method == "GET" and path.startswith("/api/v1/worker/tasks/"):
                tid = path.rsplit("/", 1)[-1]
                return copy.deepcopy(self.tasks[tid])
            if method == "POST" and path.endswith("/report"):
                tid = path.split("/")[-2]
                payload = copy.deepcopy(body or {})
                assert set(payload) <= CC_REPORT_FIELDS, (
                    f"unread keys: {set(payload) - CC_REPORT_FIELDS}"
                )
                self.reports.append((tid, payload))
                task = self.tasks[tid]
                if "status" in payload and task["status"] != "cancelling":
                    task["status"] = payload["status"]
                elif payload.get("status") in {
                    "passed",
                    "failed",
                    "timed_out",
                    "cancelled",
                }:
                    task["status"] = payload["status"]
                return {
                    "ok": True,
                    "status": task["status"],
                    "cancel_requested": task["cancel_requested"],
                }
        raise AssertionError(f"unexpected request: {method} {path}")


def _make_router(root: Path, server: FakeControlServer) -> Router:
    cfg = {
        "state_dir": str(root / "state"),
        "control_center": {"url": "https://control.example.test"},
    }
    policy = Egress("blue", cfg)
    task_client = ControlCenterTaskClient("blue", cfg, CONTROL_TOKEN, policy)
    task_client.request = lambda method, path, data=None, *, timeout=15: server.handle(
        method, path, data
    )
    return Router(
        root,
        "blue",
        MultiPlatformClient(None, {}, control_tasks=task_client),
        "blue-bot",
    )


def _drive_until_reported(router: Router, *, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        router.tick()
        records = router.state.read()
        if records and all(r["phase"] == "REPORTED" for r in records.values()):
            return next(iter(records.values()))
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for REPORTED: {router.state.read()}")


class CliTaskDispatchST(unittest.TestCase):
    def test_egress_policy_is_required_for_control_task_client(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "state_dir": tmp,
                "control_center": {"url": "https://control.example.test"},
            }
            with self.assertRaisesRegex(ValueError, "EGRESS_POLICY_REQUIRED"):
                ControlCenterTaskClient("blue", cfg, CONTROL_TOKEN, None)

    def test_e06_multinode_prepare_failure_rolls_back_all_nodes_and_fails_closed(
        self,
    ) -> None:
        for lease_confirmed, expected_verified in ((True, True), (False, False)):
            with (
                self.subTest(lease_confirmed=lease_confirmed),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp)
                nodes = _configure_pools(root, assets_groups=("209", "209"))
                hosts = [n["ssh"] for n in nodes]
                server = FakeControlServer([_sample_cli_task()])
                calls: list[tuple[str, str, dict]] = []

                def fake_run(host, script, timeout=90, check=True, stdin=None):
                    action, payload = _parse_agent_cmd(script)
                    calls.append((host, action, payload))
                    if action == "prepare":
                        if host == hosts[1]:
                            raise RuntimeError("disk I/O error during prepare")
                        return _ssh_json({"stage_a_ms": 1100})
                    if action == "cancel":
                        return _ssh_json({"lease_released": lease_confirmed})
                    raise AssertionError(f"unexpected action {action}")

                with (
                    patch.dict(
                        os.environ,
                        {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                    ),
                    patch("ci_core.transport.run", side_effect=fake_run),
                ):
                    router = _make_router(root, server)
                    rec = _drive_until_reported(router)

                self.assertEqual(rec["report"]["status"], "INFRA_ERROR")
                self.assertEqual(rec["report"]["cleanup_verified"], expected_verified)
                cancel_hosts = {
                    h
                    for h, a, p in calls
                    if a == "cancel" and p["reason"] == "prepare_rollback"
                }
                self.assertEqual(cancel_hosts, set(hosts))
                if lease_confirmed:
                    self.assertEqual(list((root / "locks/leases").glob("*.json")), [])
                self.assertEqual(server.reports[-1][1]["status"], "failed")

    def test_e07_cancel_while_running_stops_all_nodes_and_reports_cancelled(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_pools(root, assets_groups=("209", "209"))
            hosts = [n["ssh"] for n in nodes]
            task = _sample_cli_task()
            server = FakeControlServer([task])
            running_started = threading.Event()
            cancel_sent = threading.Event()
            actions_by_host: dict[str, list[str]] = {h: [] for h in hosts}

            def fake_run(host, script, timeout=90, check=True, stdin=None):
                action, _payload = _parse_agent_cmd(script)
                actions_by_host[host].append(action)
                if action == "prepare":
                    return _ssh_json({"stage_a_ms": 800})
                if action == "run":
                    running_started.set()
                    cancel_sent.wait(5)
                    return _ssh_json({"stage_b_ms": 2000}, rc=130)
                if action in {"cancel", "finalize"}:
                    if action == "cancel":
                        cancel_sent.set()
                    return _ssh_json({"lease_released": True, "stage_c_ms": 300})
                raise AssertionError(f"unexpected action {action}")

            with (
                patch.dict(
                    os.environ,
                    {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                ),
                patch("ci_core.transport.run", side_effect=fake_run),
            ):
                router = _make_router(root, server)
                router.tick()
                self.assertTrue(running_started.wait(3))
                server.request_cancel(task["task_id"])
                rec = _drive_until_reported(router)

            self.assertEqual(rec["report"]["status"], "CANCELLED")
            for h in hosts:
                self.assertIn("cancel", actions_by_host[h])
                self.assertIn("finalize", actions_by_host[h])
            self.assertEqual(server.reports[-1][1]["status"], "cancelled")
            self.assertEqual(list((root / "locks/leases").glob("*.json")), [])

    def test_pass_path_reports_exact_cc_contract_timings_and_skips_legacy_telemetry(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_pools(
                root,
                assets_groups=("209", "211"),
                runtime_env={"ASCEND_CACHE_PATH": "/local_cache/ascend"},
            )
            task = _sample_cli_task(submit_ms=520)
            server = FakeControlServer([task])
            run_envs: dict[int, dict] = {}
            result_dir = f"/mnt/share/results/a00888888/{task['task_id']}/"

            def fake_run(host, script, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                if action == "prepare":
                    return _ssh_json({"stage_a_ms": 1400})
                if action == "run":
                    run_envs[payload["rank"]] = payload["env"]
                    return _ssh_json({"stage_b_ms": 4800})
                if action == "finalize":
                    return _ssh_json(
                        {
                            "lease_released": True,
                            "stage_c_ms": 900,
                            "result_dir": result_dir,
                        }
                    )
                raise AssertionError(f"unexpected action {action}")

            with (
                patch.dict(
                    os.environ,
                    {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                ),
                patch("ci_core.transport.run", side_effect=fake_run),
            ):
                router = _make_router(root, server)
                rec = _drive_until_reported(router)

            self.assertEqual(rec["report"]["status"], "PASS")
            # CLI tasks use cli_tasks as single source of truth and never leak into legacy telemetry.
            self.assertEqual(router.control_view()["records"], {})
            self.assertEqual(
                run_envs[0],
                {
                    "ASCEND_CACHE_PATH": "/local_cache/ascend",
                    "MODEL_PATH": "/mnt/share_assets/models/Kimi-K3",
                    "ROLE": "prefill",
                },
            )
            self.assertEqual(run_envs[1]["ROLE"], "decode")
            final_body = server.reports[-1][1]
            self.assertLessEqual(set(final_body), CC_REPORT_FIELDS)
            self.assertEqual(final_body["status"], "passed")
            self.assertEqual(
                final_body["allocated_nodes"], [n["host_id"] for n in nodes]
            )
            self.assertEqual(final_body["exit_codes"], {"0": 0, "1": 0})
            self.assertEqual(final_body["result_dir"], result_dir)
            self.assertEqual(final_body["assets_group"], "mixed")
            self.assertEqual(
                final_body["stage_timings"],
                {
                    "submit_ms": 520,
                    "stage_a_ms": 1400,
                    "stage_b_ms": 4800,
                    "stage_c_ms": 900,
                },
            )
