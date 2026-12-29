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
from types import SimpleNamespace
from unittest.mock import patch

from ci_core.contract import CLI_MAX_TIMEOUT_MINUTES, validate_cli_payload
from ci_core.control_tasks import ControlCenterTaskClient
from ci_core.egress_policy import Egress
from ci_core.gitcode import MultiPlatformClient
from ci_core.router import Router
from tests.scenarios import pump_ready, write_workspace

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
    root: Path,
    *,
    assets_groups: tuple[str, str],
    runtime_env: dict | None = None,
    qrun_policy: dict | None = None,
) -> list[dict]:
    write_workspace(root)
    pool_path = root / "config/pools.json"
    pools = json.loads(pool_path.read_text())
    pool = pools["pool_blue"]
    pool.update(type="ascend-a5", process_indexing="card")
    if runtime_env:
        pool["runtime_env"] = runtime_env
    if qrun_policy is not None:
        pool["qrun_policy"] = qrun_policy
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

    def __init__(
        self,
        tasks: list[dict],
        *,
        staging_timeout_minute: int | None = None,
    ):
        self.lock = threading.Lock()
        self.tasks = {t["task_id"]: copy.deepcopy(t) for t in tasks}
        self.reports: list[tuple[str, dict]] = []
        self.staging_timeout_minute = staging_timeout_minute

    def request_cancel(self, task_id: str) -> None:
        with self.lock:
            self.tasks[task_id]["cancel_requested"] = True
            self.tasks[task_id]["status"] = "cancelling"

    def set_admin_timeout(self, task_id: str, timeout_minute: int | None) -> None:
        with self.lock:
            task = self.tasks[task_id]
            task["admin_timeout_minute"] = timeout_minute
            if timeout_minute is not None and task["status"] in {
                "staging",
                "running",
                "cancelling",
            }:
                task["timeout_minute"] = timeout_minute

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
                resp = {
                    "ok": True,
                    "status": task["status"],
                    "cancel_requested": task["cancel_requested"],
                }
                if "admin_timeout_minute" in task:
                    resp["admin_timeout_minute"] = task["admin_timeout_minute"]
                if payload.get("status") == "staging":
                    if task.get("admin_timeout_minute") is not None:
                        resp["timeout_minute"] = task["admin_timeout_minute"]
                    elif self.staging_timeout_minute is not None:
                        resp["timeout_minute"] = self.staging_timeout_minute
                return resp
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
                    if action == "prewarm":
                        return _ssh_json({"ok": True})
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
                if action == "prewarm":
                    return _ssh_json({"ok": True})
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
                pump_ready(router)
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
            prepare_payloads: dict[int, dict] = {}
            run_payloads: dict[int, dict] = {}
            result_dir = f"/mnt/share/results/a00888888/{task['task_id']}/"

            def fake_run(host, script, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                if action == "prewarm":
                    return _ssh_json({"ok": True})
                if action == "prepare":
                    prepare_payloads[payload["rank"]] = payload
                    return _ssh_json({"stage_a_ms": 1400})
                if action == "run":
                    run_payloads[payload["rank"]] = payload
                    return _ssh_json({"stage_b_ms": 4800})
                if action == "finalize":
                    return _ssh_json(
                        {
                            "lease_released": True,
                            "stage_c_ms": 900,
                            "result_dir": f"{result_dir.rstrip('/')}/node{payload['rank']}",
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
            # Prepare/run use the 1440m ceiling on the host agent so Router can
            # dynamically extend or shorten live deadlines; effective timeout stays in runtime.
            self.assertEqual(prepare_payloads[0]["user"], task["user_id"])
            self.assertNotIn("uid", prepare_payloads[0])
            self.assertEqual(
                prepare_payloads[0]["timeout_seconds"],
                CLI_MAX_TIMEOUT_MINUTES * 60 + 780,
            )
            self.assertEqual(
                run_payloads[0]["timeout_seconds"], CLI_MAX_TIMEOUT_MINUTES * 60
            )
            self.assertEqual(
                run_payloads[0]["env"],
                {
                    "ASCEND_CACHE_PATH": "/local_cache/ascend",
                    "MODEL_PATH": "/mnt/share_assets/models/Kimi-K3",
                    "ROLE": "prefill",
                },
            )
            self.assertEqual(run_payloads[1]["env"]["ROLE"], "decode")
            final_body = server.reports[-1][1]
            self.assertLessEqual(set(final_body), CC_REPORT_FIELDS)
            self.assertEqual(final_body["status"], "passed")
            self.assertEqual(
                final_body["allocated_nodes"], [n["host_id"] for n in nodes]
            )
            self.assertEqual(final_body["exit_codes"], {"0": 0, "1": 0})
            self.assertEqual(final_body["result_dir"], result_dir.rstrip("/"))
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

    def test_cli_user_required_in_contract_and_task_to_run(self) -> None:
        task = _sample_cli_task()
        cli_payload = {
            "image_ref": task["image_ref"],
            "gitea_repo": task["gitea_repo"],
            "git_ref": task["git_ref"],
            "git_commit": task["git_commit"],
            "nnodes": task["nnodes"],
            "ngpus_per_node": task["ngpus_per_node"],
            "commands": task["commands"],
            "env": task["env"],
            "timeout_minute": task["timeout_minute"],
            "version_id": task["version_id"],
        }
        with self.assertRaisesRegex(ValueError, "invalid cli payload fields"):
            validate_cli_payload(cli_payload, nodes=2, ngpu=8, timeout_seconds=1800)
        cli_payload["user"] = "a00888888"
        validated = validate_cli_payload(
            cli_payload, nodes=2, ngpu=8, timeout_seconds=1800
        )
        self.assertEqual(validated["user"], "a00888888")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "state_dir": tmp,
                "control_center": {"url": "https://control.example.test"},
            }
            client = ControlCenterTaskClient(
                "blue", cfg, CONTROL_TOKEN, Egress("blue", cfg)
            )
            missing_user = {k: v for k, v in task.items() if k != "user_id"}
            self.assertIsNone(client._task_to_run(missing_user))
            self.assertIsNotNone(client._task_to_run(task))

            # CLI tasks accept timeouts > 240m up to 1440m (matching qrun_policy range).
            long_task = {**task, "timeout_minute": 360}
            long_run = client._task_to_run(long_task)
            self.assertIsNotNone(long_run)
            plan = client.ci_request(long_run)
            self.assertEqual(plan["cases"][0]["execution_timeout_seconds"], 360 * 60)

    def test_run_stage_exception_fills_nonzero_exit_codes_after_prepare_succeeds(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _configure_pools(root, assets_groups=("209", "209"))
            server = FakeControlServer([_sample_cli_task()])

            def fake_run(host, script, timeout=90, check=True, stdin=None):
                action, _payload = _parse_agent_cmd(script)
                if action == "prewarm":
                    return _ssh_json({"ok": True})
                if action == "prepare":
                    return _ssh_json({"stage_a_ms": 500})
                if action == "cancel":
                    return _ssh_json({"lease_released": True})
                raise AssertionError(f"unexpected action {action}")

            with (
                patch.dict(
                    os.environ,
                    {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                ),
                patch("ci_core.transport.run", side_effect=fake_run),
                patch(
                    "ci_core.ssh_runner.agent_run_payload",
                    side_effect=RuntimeError("boom in run stage"),
                ),
            ):
                router = _make_router(root, server)
                rec = _drive_until_reported(router)

            self.assertEqual(rec["report"]["status"], "INFRA_ERROR")
            final_body = server.reports[-1][1]
            self.assertEqual(final_body["status"], "failed")
            self.assertEqual(final_body["exit_codes"], {"0": 125, "1": 125})

    def test_cli_task_timeout_clamped_at_dispatch_time_not_submit_time(self) -> None:
        """Task queued with 118m during idle must be clamped at dispatch (CC authoritative + local fallback)."""
        policy = {
            "day_timeout_min": 15,
            "night_timeout_min": 120,
            "night_start_hour": 22,
            "night_end_hour": 9,
        }
        # 2026-12-17 09:22 +08:00 (Thursday busy hour -> local 15m ceiling).
        busy_ts = 1797470520.0
        for label, cc_timeout, expected_min in (
            ("cc_authoritative", 20, 20),
            ("local_policy_fallback", None, 15),
        ):
            with self.subTest(path=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                _configure_pools(root, assets_groups=("209", "209"), qrun_policy=policy)
                task = {
                    **_sample_cli_task(task_id="20261217-034746-a00888888"),
                    "timeout_minute": 118,
                }
                server = FakeControlServer([task], staging_timeout_minute=cc_timeout)
                seen_prepare_timeouts: list[int] = []
                seen_run_timeouts: list[int] = []
                seen_deadlines: list[tuple[float, int, str] | None] = []
                router_ref: list[Router] = []

                def fake_run(host, script, timeout=90, check=True, stdin=None):
                    action, payload = _parse_agent_cmd(script)
                    if action == "prewarm":
                        return _ssh_json({"ok": True})
                    if action == "prepare":
                        seen_prepare_timeouts.append(payload["timeout_seconds"])
                        return _ssh_json({"stage_a_ms": 100})
                    if action == "run":
                        seen_run_timeouts.append(payload["timeout_seconds"])
                        if router_ref and payload.get("rank") == 0:
                            r = router_ref[0]
                            k = next(iter(r.state.read()))
                            seen_deadlines.append(r._cli_run_deadline(k))
                        return _ssh_json({"stage_b_ms": 100})
                    if action == "finalize":
                        return _ssh_json(
                            {
                                "lease_released": True,
                                "stage_c_ms": 100,
                                "result_dir": f"/tmp/out/node{payload['rank']}",
                            }
                        )
                    raise AssertionError(f"unexpected action {action}")

                with (
                    patch.dict(
                        os.environ,
                        {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                    ),
                    patch("ci_core.transport.run", side_effect=fake_run),
                    patch("ci_core.config.time.time", return_value=busy_ts),
                    patch("ci_core.router.time.time", return_value=busy_ts),
                ):
                    router = _make_router(root, server)
                    router_ref.append(router)
                    rec = _drive_until_reported(router)

                self.assertEqual(rec["report"]["status"], "PASS")
                self.assertEqual(len(seen_deadlines), 1)
                self.assertIsNotNone(seen_deadlines[0])
                self.assertEqual(seen_deadlines[0][1], expected_min)
                self.assertEqual(
                    seen_prepare_timeouts,
                    [
                        CLI_MAX_TIMEOUT_MINUTES * 60 + 780,
                        CLI_MAX_TIMEOUT_MINUTES * 60 + 780,
                    ],
                )
                self.assertEqual(
                    seen_run_timeouts,
                    [CLI_MAX_TIMEOUT_MINUTES * 60, CLI_MAX_TIMEOUT_MINUTES * 60],
                )

    def test_worker_restart_cancels_orphaned_cli_task_releases_lease_and_preserves_nodes(
        self,
    ) -> None:
        """Worker crash during RUNNING must cancel remote containers, release lease, and keep allocated_nodes."""
        from ci_core.resources import PhysicalResourceCoordinator

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_pools(root, assets_groups=("209", "211"))
            hosts = [n["ssh"] for n in nodes]
            host_ids = [n["host_id"] for n in nodes]
            lock_root = root / "locks"
            task1 = _sample_cli_task(task_id="20261217-050530-a00888888")
            task2 = _sample_cli_task(task_id="20261217-050531-a00888888")
            server = FakeControlServer([task1])
            in_run = threading.Event()
            release_old_run = threading.Event()
            cancel_calls: list[tuple[str, dict]] = []

            def phase1_run(host, script, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                if action == "prepare":
                    return _ssh_json({"stage_a_ms": 100})
                if action == "run":
                    in_run.set()
                    release_old_run.wait(timeout=5)
                    return _ssh_json({"stage_b_ms": 100})
                return _ssh_json({"lease_released": True})

            with (
                patch.dict(
                    os.environ, {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(lock_root)}
                ),
                patch("ci_core.transport.run", side_effect=phase1_run),
            ):
                old_router = _make_router(root, server)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    old_router.tick()
                    recs = old_router.state.read()
                    if (
                        in_run.is_set()
                        and recs
                        and next(iter(recs.values())).get("phase") == "RUNNING"
                    ):
                        break
                    time.sleep(0.02)
                else:
                    raise AssertionError("task never reached RUNNING")

                # Snapshot state and active lease before simulating hard SIGKILL (no close()).
                coord = PhysicalResourceCoordinator(lock_root)
                active_leases = coord.all_active_leases()
                self.assertEqual(len(active_leases), 1)
                lease_id = active_leases[0]["lease_id"]
                self.assertEqual(active_leases[0]["state"], "ACTIVE")
                self.assertEqual(active_leases[0]["agent_task_id"], task1["task_id"])
                saved_lease = copy.deepcopy(active_leases[0])
                saved_db = root / "saved-unified-jobs.sqlite"
                import sqlite3

                with (
                    sqlite3.connect(str(old_router.state.path)) as src_conn,
                    sqlite3.connect(str(saved_db)) as dst_conn,
                ):
                    src_conn.backup(dst_conn)

                release_old_run.set()
                old_router.close()

            # Restore crashed on-disk state (RUNNING job + ACTIVE lease, locks released as after SIGKILL).
            for suffix in ("", "-wal", "-shm"):
                Path(f"{root / 'state/unified-jobs.sqlite'}{suffix}").unlink(
                    missing_ok=True
                )
            (root / "state/unified-jobs.sqlite").write_bytes(saved_db.read_bytes())
            (lock_root / "active-leases").mkdir(parents=True, exist_ok=True)
            (lock_root / "active-leases" / f"{lease_id}.json").write_text(
                json.dumps(saved_lease)
            )
            server.tasks[task1["task_id"]]["status"] = "running"
            server.tasks[task2["task_id"]] = copy.deepcopy(task2)
            server.reports.clear()

            def phase2_run(host, script, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                if action == "prewarm":
                    return _ssh_json({"ok": True})
                if action == "cancel":
                    cancel_calls.append((host, payload))
                    return _ssh_json({"lease_released": True})
                if action == "prepare":
                    return _ssh_json({"stage_a_ms": 100})
                if action == "run":
                    return _ssh_json({"stage_b_ms": 100})
                if action == "finalize":
                    return _ssh_json(
                        {
                            "lease_released": True,
                            "stage_c_ms": 50,
                            "result_dir": f"/tmp/out/node{payload['rank']}",
                        }
                    )
                raise AssertionError(f"unexpected action {action}")

            with (
                patch.dict(
                    os.environ, {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(lock_root)}
                ),
                patch("ci_core.transport.run", side_effect=phase2_run),
            ):
                new_router = _make_router(root, server)
                self.assertEqual(coord.all_active_leases(), [])
                self.assertEqual(len(cancel_calls), 2)
                by_host = {h: pl for h, pl in cancel_calls}
                self.assertEqual(set(by_host), set(hosts))
                self.assertEqual(by_host[hosts[0]]["task_id"], task1["task_id"])
                self.assertEqual(by_host[hosts[0]]["lease_id"], lease_id)
                self.assertEqual(by_host[hosts[0]]["rank"], 0)
                self.assertEqual(by_host[hosts[1]]["rank"], 1)
                self.assertEqual(by_host[hosts[0]]["reason"], "worker_restart_recovery")

                # Drive until both the crashed task report and the next queued task complete.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    new_router.tick()
                    recs = new_router.state.read()
                    if len(recs) == 2 and all(
                        r["phase"] == "REPORTED" for r in recs.values()
                    ):
                        break
                    time.sleep(0.02)
                else:
                    raise AssertionError(f"timed out: {new_router.state.read()}")
                new_router.close()

            t1_reports = [
                body for tid, body in server.reports if tid == task1["task_id"]
            ]
            self.assertTrue(t1_reports)
            self.assertEqual(t1_reports[-1]["status"], "failed")
            self.assertEqual(t1_reports[-1]["allocated_nodes"], host_ids)
            self.assertEqual(t1_reports[-1]["assets_group"], "mixed")
            t1_rec = next(
                r for k, r in new_router.state.read().items() if task1["task_id"] in k
            )
            self.assertTrue(t1_rec["report"]["cleanup_verified"])
            t2_rec = next(
                r for k, r in new_router.state.read().items() if task2["task_id"] in k
            )
            self.assertEqual(t2_rec["report"]["status"], "PASS")

    def test_worker_restart_defers_unreachable_node_and_heals_legacy_lease(
        self,
    ) -> None:
        """Unreachable node during restart recovery transitions legacy ACTIVE lease to REVOKE_FAILED and self-heals."""
        from ci_core.resources import PhysicalResourceCoordinator

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_pools(root, assets_groups=("209", "211"))
            hosts = [n["ssh"] for n in nodes]
            host_ids = [n["host_id"] for n in nodes]
            lock_root = root / "locks"
            task = _sample_cli_task(task_id="20261217-050530-a00888888")
            server = FakeControlServer([task])

            # Seed state with an in-flight RUNNING record + pre-upgrade ACTIVE lease (no agent_task_id / position).
            with patch.dict(
                os.environ, {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(lock_root)}
            ):
                bootstrap = _make_router(root, server)
                bootstrap.receive(bootstrap.client.running_workflows())
                key = next(iter(bootstrap.state.read()))
                alloc = [
                    {"host_id": hid, "devices": list(range(8))} for hid in host_ids
                ]
                bootstrap.state.update(key, phase="RUNNING", allocation=alloc)
                bootstrap.close()

            lease_id = "b251c32afb2642e8816650fe"
            legacy_lease = {
                "lease_id": lease_id,
                "owner_worker": "blue",
                "owner_zone": "blue",
                "is_production": True,
                "task_key": key,
                "pool": "pool_blue",
                "docker": None,
                "allocation": alloc,
                "host_budget_slots": {hid: 0 for hid in host_ids},
                "ports": {"master_port": 16000, "port_slot": 0},
                "state": "ACTIVE",
                "remote_hosts": list(hosts),
                "remote_nodes": [
                    {
                        "host_id": n["host_id"],
                        "ssh": n["ssh"],
                        "devices": list(range(8)),
                        "indexing": "card",
                    }
                    for n in nodes
                ],
                "created_at": 1797472909.0,
                "updated_at": 1797472957.0,
            }
            (lock_root / "active-leases").mkdir(parents=True, exist_ok=True)
            (lock_root / "active-leases" / f"{lease_id}.json").write_text(
                json.dumps(legacy_lease)
            )
            server.tasks[task["task_id"]]["status"] = "running"

            node1_reachable = False
            cancel_calls: list[tuple[str, dict]] = []

            def flaky_run(host, script, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                self.assertEqual(action, "cancel")
                cancel_calls.append((host, payload))
                if host == hosts[1] and not node1_reachable:
                    raise RuntimeError("SSH connect timed out")
                return _ssh_json({"lease_released": True})

            with (
                patch.dict(
                    os.environ, {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(lock_root)}
                ),
                patch("ci_core.transport.run", side_effect=flaky_run),
            ):
                router = _make_router(root, server)
                coord = PhysicalResourceCoordinator(lock_root)
                remaining = coord.all_active_leases()
                self.assertEqual(len(remaining), 1)
                self.assertEqual(remaining[0]["state"], "REVOKE_FAILED")
                self.assertEqual(remaining[0]["missing_revoked_hosts"], [hosts[1]])
                self.assertEqual(remaining[0]["agent_task_id"], task["task_id"])
                self.assertEqual(
                    [n["position"] for n in remaining[0]["remote_nodes"]], [0, 1]
                )

                rec = router.state.read()[key]
                self.assertEqual(rec["phase"], "PENDING_REPORT")
                self.assertFalse(rec["report"]["cleanup_verified"])
                self.assertEqual(rec["report"]["allocated_nodes"], host_ids)

                # Once node 1 comes back, periodic reconciliation retries ONLY node 1 with rank=1 and clears the lease.
                cancel_calls.clear()
                node1_reachable = True
                router._next_quarantine_reconcile = 0.0
                router.tick()
                self.assertEqual(coord.all_active_leases(), [])
                self.assertEqual(len(cancel_calls), 1)
                self.assertEqual(cancel_calls[0][0], hosts[1])
                self.assertEqual(cancel_calls[0][1]["task_id"], task["task_id"])
                self.assertEqual(cancel_calls[0][1]["rank"], 1)
                router.close()

    def test_multiline_command_dispatches_and_invalid_cli_task_fails_closed(
        self,
    ) -> None:
        """ST: multi-line CLI commands execute normally, while invalid queued tasks fail back instead of hanging."""
        multiline_cmd = "set -euo pipefail\n\techo line1\n\techo line2"
        ok_task = _sample_cli_task("20261219-193031-a00888888-ok01", nnodes=1)
        ok_task["commands"] = {"0": multiline_cmd}
        ok_task["env"] = {"global": {"MODEL_PATH": "/mnt/share/m"}, "nodes": {}}

        bad_cmd_task = _sample_cli_task("20261219-193031-a00888888-bad1", nnodes=1)
        bad_cmd_task["commands"] = {"0": "echo bad\x00cmd"}
        bad_cmd_task["env"] = {"global": {}, "nodes": {}}

        bad_env_task = _sample_cli_task("20261219-193031-a00888888-bad2", nnodes=1)
        bad_env_task["commands"] = {"0": "echo ok"}
        bad_env_task["env"] = {"global": {"BASH_ENV": "/tmp/x"}, "nodes": {}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _configure_pools(root, assets_groups=("209", "209"))
            server = FakeControlServer([ok_task, bad_cmd_task, bad_env_task])
            run_commands: list[str] = []

            def fake_run(host, script, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                if action == "run":
                    run_commands.append(payload["command"])
                    return _ssh_json(
                        {"exit_code": 0, "stage_b_ms": 100, "lease_released": True}
                    )
                if action == "prepare":
                    return _ssh_json({"stage_a_ms": 50})
                if action == "finalize":
                    return _ssh_json(
                        {
                            "sync_status": "synced",
                            "result_dir": "/mnt/share/results/ok01",
                            "stage_c_ms": 50,
                        }
                    )
                return _ssh_json({"ok": True})

            with (
                patch.dict(
                    os.environ,
                    {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                ),
                patch("ci_core.transport.run", side_effect=fake_run),
            ):
                router = _make_router(root, server)
                try:
                    router.tick()
                    deadline = time.monotonic() + 10.0
                    while (
                        server.tasks[ok_task["task_id"]]["status"] != "passed"
                        and time.monotonic() < deadline
                    ):
                        router.tick()
                        time.sleep(0.05)
                finally:
                    router.close()

            self.assertEqual(run_commands, [multiline_cmd])
            self.assertEqual(server.tasks[ok_task["task_id"]]["status"], "passed")
            self.assertEqual(server.tasks[bad_cmd_task["task_id"]]["status"], "failed")
            self.assertEqual(server.tasks[bad_env_task["task_id"]]["status"], "failed")

    def test_partial_revoke_failed_releases_verified_node_for_followup_task(
        self,
    ) -> None:
        """ST: 2-node REVOKE_FAILED on one unreachable node unlocks the verified node so 1-node jobs still schedule."""
        from ci_core.resources import PhysicalResourceCoordinator, ResourceBusy

        task_2n = _sample_cli_task("20261220-001120-a00888888-2n01", nnodes=2)
        task_1n = _sample_cli_task("20261220-080036-a00888888-1n02", nnodes=1)
        task_1n["commands"] = {"0": "echo followup_ok"}
        task_1n["env"] = {"global": {}, "nodes": {}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nodes = _configure_pools(root, assets_groups=("209", "211"))
            hosts = [n["ssh"] for n in nodes]
            host_ids = [n["host_id"] for n in nodes]
            lock_root = root / "locks"
            server = FakeControlServer([task_2n])

            node0_reachable = True
            followup_hosts: list[str] = []
            reconcile_cancel_hosts: list[str] = []

            def fake_run(host, script, timeout=90, check=True, stdin=None):
                nonlocal node0_reachable
                action, payload = _parse_agent_cmd(script)
                if action == "prepare":
                    return _ssh_json({"stage_a_ms": 20})
                if action == "run":
                    if payload["task_id"] == task_2n["task_id"]:
                        # Simulate node0 dropping off the network mid-run.
                        node0_reachable = False
                        if host == hosts[0]:
                            return _ssh_json(None, rc=255)
                        return _ssh_json(
                            {"exit_code": 255, "stage_b_ms": 30, "lease_released": True}
                        )
                    followup_hosts.append(host)
                    return _ssh_json(
                        {"exit_code": 0, "stage_b_ms": 25, "lease_released": True}
                    )
                if action == "cancel":
                    if host == hosts[0] and not node0_reachable:
                        raise RuntimeError("SSH connect timed out")
                    if payload["task_id"] == task_2n["task_id"]:
                        reconcile_cancel_hosts.append(host)
                    return _ssh_json({"lease_released": True})
                if action == "finalize":
                    if host == hosts[0] and not node0_reachable:
                        raise RuntimeError("SSH connect timed out")
                    return _ssh_json(
                        {
                            "sync_status": "synced",
                            "result_dir": f"/mnt/share/results/{payload['task_id']}",
                            "stage_c_ms": 20,
                        }
                    )
                return _ssh_json({"ok": True})

            with (
                patch.dict(
                    os.environ, {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(lock_root)}
                ),
                patch("ci_core.transport.run", side_effect=fake_run),
            ):
                router = _make_router(root, server)
                coord = PhysicalResourceCoordinator(lock_root)
                try:
                    deadline = time.monotonic() + 10.0
                    while (
                        server.tasks[task_2n["task_id"]]["status"] != "failed"
                        and time.monotonic() < deadline
                    ):
                        router.tick()
                        time.sleep(0.05)
                    self.assertEqual(
                        server.tasks[task_2n["task_id"]]["status"], "failed"
                    )

                    # node0 failed revoke and stays locked; verified node1 is pruned from the lease.
                    leases = coord.all_active_leases()
                    self.assertEqual(len(leases), 1)
                    self.assertEqual(leases[0]["state"], "REVOKE_FAILED")
                    self.assertEqual(leases[0]["missing_revoked_hosts"], [hosts[0]])
                    self.assertEqual(
                        [e["host_id"] for e in leases[0]["allocation"]], [host_ids[0]]
                    )
                    with self.assertRaisesRegex(ResourceBusy, "RESOURCE_LEASED"):
                        coord.acquire(
                            [{"host_id": host_ids[0], "devices": list(range(8))}],
                            owner_worker="blue",
                            owner_zone="blue",
                            pool="pool_blue",
                            is_production=True,
                            task_key="blocked-on-node0",
                        )

                    # Submit a 1-node follow-up task while node0 is still unreachable: it must schedule on node1.
                    with server.lock:
                        server.tasks[task_1n["task_id"]] = copy.deepcopy(task_1n)
                    deadline = time.monotonic() + 10.0
                    while (
                        server.tasks[task_1n["task_id"]]["status"] != "passed"
                        and time.monotonic() < deadline
                    ):
                        router.tick()
                        time.sleep(0.05)
                    self.assertEqual(
                        server.tasks[task_1n["task_id"]]["status"], "passed"
                    )
                    self.assertEqual(followup_hosts, [hosts[1]])

                    # Simulate a pre-upgrade REVOKE_FAILED file on disk that still holds both nodes.
                    lease_path = (
                        lock_root / "active-leases" / f"{leases[0]['lease_id']}.json"
                    )
                    raw_doc = json.loads(lease_path.read_text())
                    raw_doc["allocation"] = [
                        {"host_id": hid, "devices": list(range(8))} for hid in host_ids
                    ]
                    raw_doc["host_budget_slots"] = {hid: 0 for hid in host_ids}
                    lease_path.write_text(json.dumps(raw_doc))
                    # Read path immediately unblocks node1; reconcile persists the pruned file while node0 is still down.
                    self.assertEqual(
                        [
                            e["host_id"]
                            for e in coord.all_active_leases()[0]["allocation"]
                        ],
                        [host_ids[0]],
                    )
                    coord.reconcile_quarantined_leases()
                    persisted = json.loads(lease_path.read_text())
                    self.assertEqual(
                        [e["host_id"] for e in persisted["allocation"]], [host_ids[0]]
                    )
                    self.assertEqual(
                        list(persisted["host_budget_slots"]), [host_ids[0]]
                    )

                    # Once node0 recovers, reconciliation revokes only node0 and clears the lease.
                    reconcile_cancel_hosts.clear()
                    node0_reachable = True
                    router._next_quarantine_reconcile = 0.0
                    router.tick()
                    self.assertEqual(coord.all_active_leases(), [])
                    self.assertEqual(reconcile_cancel_hosts, [hosts[0]])
                finally:
                    router.close()

    def test_admin_timeout_shorten_while_running_triggers_timed_out_not_cancelled(
        self,
    ) -> None:
        """ST: admin shortening a running CLI task triggers TIMED_OUT (rc=124), not CANCELLED."""
        busy_ts = 1797470520.0
        clock = [busy_ts]
        task = {
            **_sample_cli_task("20261229-100001-a00888888-sh01", nnodes=1),
            "commands": {"0": "sleep 3600"},
            "env": {"global": {}, "nodes": {}},
            "timeout_minute": 60,
        }
        in_run = threading.Event()
        stop_run = threading.Event()
        cancel_reasons: list[str] = []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _configure_pools(root, assets_groups=("209", "209"))
            server = FakeControlServer([task])

            def fake_run(host, script, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                if action == "prepare":
                    return _ssh_json({"stage_a_ms": 20})
                if action == "run":
                    in_run.set()
                    stop_run.wait(timeout=5.0)
                    # Container killed by remote cancel exits non-124 (e.g. 137); Router must still report TIMED_OUT/124.
                    return _ssh_json({"exit_code": 137, "stage_b_ms": 20}, rc=137)
                if action == "cancel":
                    cancel_reasons.append(str(payload.get("reason")))
                    stop_run.set()
                    return _ssh_json({"lease_released": True})
                if action == "finalize":
                    return _ssh_json(
                        {
                            "lease_released": True,
                            "stage_c_ms": 20,
                            "result_dir": "/tmp/out/node0",
                        }
                    )
                return _ssh_json({"ok": True})

            with (
                patch.dict(
                    os.environ,
                    {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                ),
                patch("ci_core.transport.run", side_effect=fake_run),
                patch("ci_core.router.time.time", side_effect=lambda: clock[0]),
                patch("ci_core.executor.time.time", side_effect=lambda: clock[0]),
                patch("ci_core.config.time.time", side_effect=lambda: clock[0]),
            ):
                router = _make_router(root, server)
                try:
                    deadline = time.monotonic() + 5.0
                    while not in_run.is_set() and time.monotonic() < deadline:
                        router.tick()
                        time.sleep(0.02)
                    self.assertTrue(in_run.is_set())

                    # Admin shortens running task to 1m and virtual clock advances past 1m.
                    server.set_admin_timeout(task["task_id"], 1)
                    router.poll_external()
                    clock[0] += 65.0

                    rec = _drive_until_reported(router, timeout=6.0)
                finally:
                    stop_run.set()
                    router.close()

            self.assertIn("timed_out", cancel_reasons)
            self.assertEqual(rec["report"]["status"], "TIMED_OUT")
            self.assertEqual(rec["report"]["exit_code"], 124)
            self.assertEqual(server.tasks[task["task_id"]]["status"], "timed_out")
            self.assertTrue(
                any(
                    "RUNTIME_LIMIT_EXCEEDED limit=1m source=admin" in line
                    for line in rec["report"]["last_20_lines"]
                ),
                rec["report"]["last_20_lines"],
            )

    def test_admin_timeout_extend_beyond_busy_ceiling_survives_policy_and_expires_at_admin_limit(
        self,
    ) -> None:
        """ST: admin 90m override survives 30m busy ceiling with 1440m remote fallback and expires at 90m."""
        policy = {
            "day_timeout_min": 30,
            "night_timeout_min": 180,
            "night_start_hour": 22,
            "night_end_hour": 9,
        }
        busy_ts = 1797470520.0  # 2026-12-17 09:22 +08:00 (busy -> 30m ceiling)
        clock = [busy_ts]
        task = {
            **_sample_cli_task("20261229-100002-a00888888-ex01", nnodes=1),
            "commands": {"0": "sleep 7200"},
            "env": {"global": {}, "nodes": {}},
            "timeout_minute": 60,
            "admin_timeout_minute": 90,
        }
        in_run = threading.Event()
        stop_run = threading.Event()
        seen_prepare_timeouts: list[int] = []
        seen_run_timeouts: list[int] = []
        cancel_reasons: list[str] = []

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _configure_pools(root, assets_groups=("209", "209"), qrun_policy=policy)
            server = FakeControlServer([task])

            def fake_run(host, script, timeout=90, check=True, stdin=None):
                action, payload = _parse_agent_cmd(script)
                if action == "prepare":
                    seen_prepare_timeouts.append(payload["timeout_seconds"])
                    return _ssh_json({"stage_a_ms": 20})
                if action == "run":
                    seen_run_timeouts.append(payload["timeout_seconds"])
                    in_run.set()
                    stop_run.wait(timeout=5.0)
                    return _ssh_json({"exit_code": 137, "stage_b_ms": 20}, rc=137)
                if action == "cancel":
                    cancel_reasons.append(str(payload.get("reason")))
                    stop_run.set()
                    return _ssh_json({"lease_released": True})
                if action == "finalize":
                    return _ssh_json(
                        {
                            "lease_released": True,
                            "stage_c_ms": 20,
                            "result_dir": "/tmp/out/node0",
                        }
                    )
                return _ssh_json({"ok": True})

            with (
                patch.dict(
                    os.environ,
                    {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                ),
                patch("ci_core.transport.run", side_effect=fake_run),
                patch("ci_core.router.time.time", side_effect=lambda: clock[0]),
                patch("ci_core.executor.time.time", side_effect=lambda: clock[0]),
                patch("ci_core.config.time.time", side_effect=lambda: clock[0]),
            ):
                router = _make_router(root, server)
                try:
                    deadline = time.monotonic() + 5.0
                    while not in_run.is_set() and time.monotonic() < deadline:
                        router.tick()
                        time.sleep(0.02)
                    self.assertTrue(in_run.is_set())
                    live_rec = next(iter(router.state.read().values()))
                    self.assertEqual(
                        live_rec["runtime"]["execution_timeout_seconds"], 90 * 60
                    )

                    # Past 30m busy ceiling (at 45m): must NOT be terminated.
                    clock[0] += 45 * 60.0
                    time.sleep(0.7)
                    self.assertEqual(cancel_reasons, [])

                    # Past 90m admin limit (at 91m): must terminate as TIMED_OUT.
                    clock[0] += 46 * 60.0
                    rec = _drive_until_reported(router, timeout=6.0)
                finally:
                    stop_run.set()
                    router.close()

            self.assertEqual(
                seen_prepare_timeouts, [CLI_MAX_TIMEOUT_MINUTES * 60 + 780]
            )
            self.assertEqual(seen_run_timeouts, [CLI_MAX_TIMEOUT_MINUTES * 60])
            self.assertIn("timed_out", cancel_reasons)
            self.assertEqual(rec["report"]["status"], "TIMED_OUT")
            self.assertEqual(rec["report"]["exit_code"], 124)
            self.assertTrue(
                any(
                    "RUNTIME_LIMIT_EXCEEDED limit=90m source=admin" in line
                    for line in rec["report"]["last_20_lines"]
                ),
                rec["report"]["last_20_lines"],
            )

    def test_admin_timeout_survives_requeue_and_is_not_clamped_by_backfill(
        self,
    ) -> None:
        """ST: admin timeout persists across prelaunch requeue and backfill never clamps it into a smaller hole."""
        policy = {
            "day_timeout_min": 30,
            "night_timeout_min": 180,
            "night_start_hour": 22,
            "night_end_hour": 9,
        }
        busy_ts = 1797470520.0
        task = {
            **_sample_cli_task("20261229-100003-a00888888-bf01", nnodes=1),
            "commands": {"0": "echo ok"},
            "env": {"global": {}, "nodes": {}},
            "timeout_minute": 60,
            "admin_timeout_minute": 90,
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _configure_pools(root, assets_groups=("209", "209"), qrun_policy=policy)
            server = FakeControlServer([task])
            with (
                patch.dict(
                    os.environ,
                    {"LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "locks")},
                ),
                patch("ci_core.config.time.time", return_value=busy_ts),
            ):
                router = _make_router(root, server)
                try:
                    router.receive(router.client.running_workflows())
                    key, rec = next(iter(router.state.read().items()))
                    self.assertEqual(rec["cli_admin_timeout_minute"], 90)
                    pool_cfg = router.pools["pool_blue"]
                    case = router._build_runtime_case(rec["item"], rec)
                    queue = ("pool_blue", "cli")
                    # Head 16P job shadow_time is 50m from now: 90m admin timeout must NOT be clamped to fit.
                    head_res = {
                        queue: (
                            "head-16p",
                            {},
                            SimpleNamespace(
                                shield_keys=frozenset(),
                                shadow_time=busy_ts + 50 * 60.0,
                                atomic_release=False,
                            ),
                        )
                    }
                    records = {"head-16p": {"bypass_count": 0}, key: rec}
                    self.assertIsNone(
                        router._backfill_plan(
                            case, rec, queue, pool_cfg, head_res, records, busy_ts
                        )
                    )
                    # Without admin override, the same 60m task is capped by 30m busy policy and fits the 50m hole.
                    rec_no_admin = {**rec, "cli_admin_timeout_minute": None}
                    plan = router._backfill_plan(
                        case, rec_no_admin, queue, pool_cfg, head_res, records, busy_ts
                    )
                    self.assertIsNotNone(plan)
                    self.assertEqual(plan[1], 30 * 60)

                    # Simulate prelaunch requeue via _complete_active: cli_admin_timeout_minute must survive.
                    fut = router.training.submit(
                        lambda: {"allocation": [], "until": busy_ts + 60}
                    )
                    fut.result()
                    router.state.update(
                        key, phase="STAGING", cli_effective_timeout_minute=90
                    )
                    router.active[key] = (fut, threading.Event(), task["task_id"])
                    router._complete_active()
                    requeued = router.state.get(key)
                    self.assertEqual(requeued["phase"], "QUEUED")
                    self.assertIsNone(requeued["cli_effective_timeout_minute"])
                    self.assertEqual(requeued["cli_admin_timeout_minute"], 90)
                    adjusted = router._apply_cli_dispatch_timeout(key, case, rec["run"])
                    self.assertEqual(adjusted["execution_timeout_seconds"], 90 * 60)
                finally:
                    router.close()
