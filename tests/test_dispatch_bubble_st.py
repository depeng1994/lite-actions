"""End-to-end scheduling latency STs for immediate handoff and external-busy avoidance."""

from __future__ import annotations

import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import unified_router
from ci_core.executor import ExternalNpuOccupancy
from ci_core.idle_probe import group_id
from ci_core.router import Router
from tests.scenarios import Service, completed_execution, definition, write_workspace


class DispatchBubbleST(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        write_workspace(self.root)
        self.env = patch.dict(
            "os.environ",
            {
                "LITE_ACTIONS_ALLOWED_ACTORS": "maintainer",
                "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(self.root / "leases"),
                "LITE_ACTIONS_STATE_DIR": "",
            },
        )
        self.env.start()
        self.routers: list[Router] = []

    def tearDown(self):
        for router in self.routers:
            router.close()
        self.env.stop()
        self.temp.cleanup()

    def test_st1_consecutive_tasks_handoff_immediately_without_waiting_poll_interval(
        self,
    ):
        """Task completion wakes unified_router immediately instead of sleeping 60s."""
        service = Service(
            [
                definition("case_one", kind="npu_smoke"),
                definition("case_two", kind="npu_smoke"),
            ],
            self.root,
        )
        worker_root = self.root / "blue"
        write_workspace(worker_root)
        timestamps: dict[str, float] = {}
        all_reported = threading.Event()
        orig_request = service.request

        def tracking_request(*args, **kwargs):
            res = orig_request(*args, **kwargs)
            if len(service.results()) >= 2:
                all_reported.set()
            return res

        def fake_execute(case, run, **kwargs):
            tid = run["_ci_test_id"]
            timestamps[f"start:{tid}"] = time.monotonic()
            run["_ci_phase_callback"]("LAUNCHING")
            run["_ci_phase_callback"]("RUNNING")
            time.sleep(0.05)
            timestamps[f"end:{tid}"] = time.monotonic()
            return completed_execution(worker_root, case, run)

        def single_node_router(*args, **kwargs):
            router = Router(worker_root, "blue", service, "reporter")
            # Force both cases to serialize on a single node/group.
            router.pools["pool_blue"]["nodes"] = router.pools["pool_blue"]["nodes"][:1]
            router.pools["pool_blue"]["nodes"][0]["allocation_groups"] = router.pools[
                "pool_blue"
            ]["nodes"][0]["allocation_groups"][:1]
            self.routers.append(router)
            return router

        loop_errors: list[BaseException] = []

        def run_main():
            try:
                with (
                    service.connected(),
                    patch.object(service, "request", side_effect=tracking_request),
                    patch("ci_core.router.execute", side_effect=fake_execute),
                    patch.dict(
                        os.environ,
                        {
                            "LITE_ACTIONS_POLL_SECONDS": "60",
                            "LITE_ACTIONS_AGENT_LOCK": str(self.root / "agent.lock"),
                            "LITE_ACTIONS_RESULT_AUTHOR": "reporter",
                        },
                    ),
                    patch.object(
                        sys, "argv", ["unified_router.py", "--worker-id", "blue"]
                    ),
                    patch.object(signal, "signal"),
                    patch.object(os, "umask"),
                    patch.multiple(
                        unified_router,
                        polled_repositories=lambda _worker: (service.repo,),
                        deployment=lambda _worker: (
                            "blue",
                            {
                                "state_dir": str(self.root / "state"),
                                "case_environments": {},
                                "address": "192.0.2.10",
                            },
                        ),
                        load_active_pools=lambda *args, **kwargs: None,
                        authorization=lambda: "fixture-token",
                        GitHubClient=lambda *args, **kwargs: service,
                        Router=single_node_router,
                    ),
                ):
                    unified_router.main()
            except KeyboardInterrupt:
                pass
            except BaseException as exc:
                loop_errors.append(exc)

        thread = threading.Thread(target=run_main, daemon=True)
        thread.start()
        try:
            self.assertTrue(
                all_reported.wait(timeout=5.0),
                "second task did not finish and flush promptly within 5s (60s poll bubble)",
            )
            handoff_gap = timestamps["start:case_two"] - timestamps["end:case_one"]
            self.assertLess(handoff_gap, 2.0)
            self.assertEqual(
                {r["test_id"]: r["status"] for r in service.results()},
                {"case_one": "PASS", "case_two": "PASS"},
            )
        finally:
            if self.routers:
                wake = self.routers[0].wake
                self.routers[0].pump = lambda: (_ for _ in ()).throw(KeyboardInterrupt)
                if wake is not None:
                    wake.set()
            thread.join(timeout=5.0)
        self.assertEqual(loop_errors, [])

    def test_st2_externally_occupied_node_not_rehit_by_subsequent_tasks(self):
        """Shared backoff and idle_probe deprioritization keep subsequent tasks off busy node."""
        service = Service(
            [
                definition("bench_1", kind="train"),
                definition("bench_2", kind="train"),
                definition("bench_3", kind="train"),
            ],
            self.root,
        )
        worker_root = self.root / "blue"
        write_workspace(worker_root)
        router = Router(worker_root, "blue", service, "reporter")
        self.routers.append(router)
        # Configure 2 single-group nodes: 192.0.2.10:22 sorts before 192.0.2.11:22.
        for node in router.pools["pool_blue"]["nodes"]:
            node["allocation_groups"] = node["allocation_groups"][:1]
        busy_host = router.pools["pool_blue"]["nodes"][0]["host_id"]
        free_host = router.pools["pool_blue"]["nodes"][1]["host_id"]
        attempts: list[tuple[str, str]] = []
        wake = threading.Event()
        router.wake = wake

        def fake_execute(case, run, **kwargs):
            host = case["allocation"][0]["host_id"]
            attempts.append((run["_ci_test_id"], host))
            if host == busy_host:
                raise ExternalNpuOccupancy(f"external user on {busy_host}")
            return completed_execution(worker_root, case, run)

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_execute),
        ):
            router.receive([service.runs[20]])
            # Round 1: bench_1 probes busy_host -> fails -> wakes immediately -> fails over to free_host.
            for _ in range(12):
                router.pump()
                for future, _, _ in list(router.active.values()):
                    future.result(timeout=10)
                if len(service.results()) >= 3:
                    break
                router.flush()
            router.pump()
            router.flush()

        self.assertEqual(
            {r["test_id"]: r["status"] for r in service.results()},
            {"bench_1": "PASS", "bench_2": "PASS", "bench_3": "PASS"},
        )
        # Only bench_1 hits busy_host; bench_2 and bench_3 go directly to free_host.
        busy_hits = [tid for tid, host in attempts if host == busy_host]
        self.assertEqual(busy_hits, ["bench_1"])
        self.assertEqual(
            [host for _, host in attempts if host == free_host],
            [free_host, free_host, free_host],
        )

        # Verify idle_probe busy hint soft-deprioritizes busy_host before any failure occurs.
        write_workspace(self.root / "blue2")
        router2 = Router(self.root / "blue2", "blue", service, "reporter")
        self.routers.append(router2)
        for node in router2.pools["pool_blue"]["nodes"]:
            node["allocation_groups"] = node["allocation_groups"][:1]
        busy_devices = router2.pools["pool_blue"]["nodes"][0]["allocation_groups"][0][
            "devices"
        ]
        router2.idle_probe = SimpleNamespace(
            sample=(
                {
                    group_id("pool_blue", busy_host, busy_devices): (
                        "busy",
                        int(time.time()),
                    )
                },
                int(time.time()),
                router2.pools,
            )
        )
        case = {
            "pool": "pool_blue",
            "kind": "train",
            "docker": None,
            "resources": {"nodes": 1, "devices_per_node": len(busy_devices)},
        }
        claim = router2.claim(case, key="probe-hint-case")
        self.assertIsNotNone(claim)
        lease, claimed_case = claim
        try:
            self.assertEqual(claimed_case["allocation"][0]["host_id"], free_host)
        finally:
            lease.close()

    def test_st3_smoke_preflight_and_image_build_trigger_immediate_wakeup(self):
        """LAUNCHING preflight and off-card image build completion both set router.wake."""
        service = Service(
            [
                definition("smoke_a", kind="npu_smoke"),
                definition("smoke_b", kind="npu_smoke"),
            ],
            self.root,
        )
        worker_root = self.root / "blue"
        write_workspace(worker_root)
        router = Router(worker_root, "blue", service, "reporter")
        self.routers.append(router)
        wake = threading.Event()
        router.wake = wake
        allow_launch = threading.Event()
        finish_all = threading.Event()
        second_started = threading.Event()

        def fake_execute(case, run, **kwargs):
            tid = run["_ci_test_id"]
            if tid == "smoke_a":
                allow_launch.wait(timeout=10)
                run["_ci_phase_callback"]("LAUNCHING")
                finish_all.wait(timeout=10)
            else:
                second_started.set()
                run["_ci_phase_callback"]("LAUNCHING")
                finish_all.wait(timeout=10)
            return completed_execution(worker_root, case, run)

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_execute),
        ):
            router.receive([service.runs[20]])
            router.pump()
            self.assertEqual(len(router.active), 1)
            wake.clear()
            allow_launch.set()
            # Preflight completion must wake the main loop without waiting for next poll.
            self.assertTrue(wake.wait(timeout=5.0))
            router.pump()
            self.assertTrue(second_started.wait(timeout=5.0))
            self.assertEqual(len(router.active), 2)
            wake.clear()
            finish_all.set()
            self.assertTrue(wake.wait(timeout=5.0))
            for future, _, _ in list(router.active.values()):
                future.result(timeout=10)
            router.pump()
            router.flush()

        self.assertEqual(
            {r["test_id"]: r["status"] for r in service.results()},
            {"smoke_a": "PASS", "smoke_b": "PASS"},
        )


if __name__ == "__main__":
    unittest.main()
