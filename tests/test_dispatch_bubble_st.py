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
from tests.scenarios import (
    Service,
    completed_execution,
    definition,
    pump_ready,
    write_workspace,
)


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
                pump_ready(router)
                for future, _, _ in list(router.active.values()):
                    future.result(timeout=10)
                for future in list(router._post_futures.values()):
                    future.result(timeout=10)
                if len(service.results()) >= 3:
                    break
                router.flush()
            pump_ready(router)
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
        fallback_lease = None
        try:
            self.assertEqual(claimed_case["allocation"][0]["host_id"], free_host)
            # Soft deprioritization must never starve busy_host when no other host is free.
            fallback = router2.claim(case, key="probe-fallback-case")
            self.assertIsNotNone(fallback)
            fallback_lease, fallback_case = fallback
            self.assertEqual(fallback_case["allocation"][0]["host_id"], busy_host)
        finally:
            if fallback_lease is not None:
                fallback_lease.close()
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
            pump_ready(router)
            self.assertEqual(len(router.active), 1)
            wake.clear()
            allow_launch.set()
            # Preflight completion must wake the main loop without waiting for next poll.
            self.assertTrue(wake.wait(timeout=5.0))
            pump_ready(router)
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

        # Off-card plan_image build completion must also wake the main loop immediately.
        img_def = definition("img_case", kind="npu_smoke")
        img_def.ci_overrides["docker"] = None
        img_service = Service([img_def], self.root)
        img_root = self.root / "blue_img"
        write_workspace(img_root)
        img_router = Router(img_root, "blue", img_service, "reporter")
        self.routers.append(img_router)
        img_wake = threading.Event()
        img_router.wake = img_wake
        img_router.pools["pool_blue"]["agent_runtime"] = {"user": "tester"}
        img_router.workers["blue"]["case_environments"] = {
            "pool_blue": {"ASCEND_SET_ENV_PATH": ["/fixture/cann"]}
        }
        allow_build = threading.Event()
        resolved_ref = f"registry.local/ci/app@sha256:{'a' * 64}"
        seen_refs: list[str | None] = []

        def fake_resolve(bkey, *_args, **_kwargs):
            allow_build.wait(timeout=10)
            entry = {"image_ref": resolved_ref, "status": "BUILT"}
            img_router._image_resolver._cache[bkey] = entry
            return entry

        def fake_img_execute(case, run, **kwargs):
            seen_refs.append(case.get("resolved_image_ref"))
            return completed_execution(img_root, case, run)

        with (
            img_service.connected(),
            patch.object(
                img_router._image_resolver, "resolve", side_effect=fake_resolve
            ),
            patch("ci_core.router.execute", side_effect=fake_img_execute),
        ):
            img_router.receive([img_service.runs[20]])
            (img_key,) = list(img_router.state.read())
            img_router.state.update(
                img_key,
                plan_image={"dockerfile": "Dockerfile", "context": "."},
            )
            img_wake.clear()
            img_router.pump()
            self.assertEqual(len(img_router.active), 0)
            self.assertEqual(len(img_router._prep_futures), 1)
            allow_build.set()
            self.assertTrue(img_wake.wait(timeout=5.0))
            img_router.pump()
            self.assertEqual(len(img_router.active), 1)
            for future, _, _ in list(img_router.active.values()):
                future.result(timeout=10)
            img_router.pump()
            img_router.flush()

        self.assertEqual(seen_refs, [resolved_ref])
        self.assertEqual(
            {r["test_id"]: r["status"] for r in img_service.results()},
            {"img_case": "PASS"},
        )

    @staticmethod
    def _configure_single_card_agent_pool(router, *, capabilities):
        pool = router.pools["pool_blue"]
        pool["nodes"] = pool["nodes"][:1]
        pool["nodes"][0]["allocation_groups"] = pool["nodes"][0]["allocation_groups"][
            :1
        ]
        pool["nodes"][0]["capabilities"] = list(capabilities)
        pool["agent_runtime"] = {
            "user": "ci-bot",
            "default_image_ref": f"registry.local/ci/base@sha256:{'a' * 64}",
        }
        router.workers["blue"]["case_environments"]["pool_blue"] = {
            "ASCEND_SET_ENV_PATH": ["/fixture/cann"]
        }

    @staticmethod
    def _drain_until(router, stop_when, *, rounds=15):
        for _ in range(rounds):
            for fut, _, _ in list(router.active.values()):
                fut.result(timeout=10)
            for fut in list(router._post_futures.values()):
                fut.result(timeout=10)
            pump_ready(router)
            router.flush()
            if stop_when():
                break

    def test_st4_offcard_prep_hides_board_queue_does_not_block_cli_and_orders_by_ready_at(
        self,
    ):
        """Unready CI stays off board/leases, lets ready CLI run, and queues by ready_at."""
        from ci_core.control_tasks import ControlCenterTaskClient
        from ci_core.egress_policy import Egress
        from ci_core.gitcode import MultiPlatformClient
        from tests.test_cli_task_dispatch_st import (
            CONTROL_TOKEN,
            FakeControlServer,
            _sample_cli_task,
        )

        ci_def = definition("ci_slow_prep", kind="train")
        ci_def.ci_overrides["docker"] = None
        service = Service([ci_def], self.root)
        worker_root = self.root / "blue_offcard"
        write_workspace(worker_root)

        cli1_id = "20261217-093001-a00888888"
        cli2_id = "20261217-093002-a00888888"

        def make_cli(tid, created_at):
            task = _sample_cli_task(tid, nnodes=1)
            task.update(
                ngpus_per_node=2,
                commands={"0": "echo ok"},
                env={"global": {}, "nodes": {"0": {}}},
                created_at=created_at,
            )
            return task

        server = FakeControlServer([make_cli(cli1_id, 1767225900)])
        cfg = {
            "state_dir": str(worker_root / "state"),
            "control_center": {"url": "https://control.example.test"},
        }
        cli_client = ControlCenterTaskClient(
            "blue", cfg, CONTROL_TOKEN, Egress("blue", cfg)
        )
        cli_client.request = lambda method, path, data=None, *, timeout=15: (
            server.handle(method, path, data)
        )
        multi = MultiPlatformClient(service, {}, control_tasks=cli_client)
        router = Router(worker_root, "blue", multi, "reporter")
        self.routers.append(router)
        self._configure_single_card_agent_pool(router, capabilities=["train", "cli"])

        allow_ci_prep = threading.Event()
        cli1_started = threading.Event()
        release_cli1 = threading.Event()
        exec_order: list[str] = []

        def slow_resolve(bkey, *_a, **_kw):
            allow_ci_prep.wait(timeout=10)
            return {
                "image_ref": f"registry.local/ci/base@sha256:{'a' * 64}",
                "status": "DEFAULT",
            }

        def fake_execute(case, run, **_kw):
            tag = str(run["id"]) if case["kind"] == "cli" else run["_ci_test_id"]
            exec_order.append(tag)
            if tag == cli1_id:
                cli1_started.set()
                release_cli1.wait(timeout=10)
            return completed_execution(worker_root, case, run)

        with (
            service.connected(),
            patch("ci_core.router.agent_prewarm", return_value=True),
            patch("ci_core.router.prewarm_archive_cache", return_value=True),
            patch.object(router._image_resolver, "resolve", side_effect=slow_resolve),
            patch("ci_core.router.execute", side_effect=fake_execute),
        ):
            # CI submitted earlier (2026-01-01T00:00:00Z), CLI-1 later (00:05:00Z)
            service.runs[20]["created_at"] = "2026-01-01T00:00:00Z"
            router.receive([service.runs[20], *cli_client.running_workflows()])

            # While CI is stuck in off-card prep: board hides CI, and CLI-1 runs immediately!
            router.pump()
            self.assertEqual(router.control_view()["records"], {})
            self.assertEqual(router.control_view()["queues"], {})
            cli1_key = next(k for k in router.state.read() if cli1_id in k)
            router._prep_futures[cli1_key].result(timeout=5)
            router.pump()
            self.assertTrue(cli1_started.wait(timeout=5))
            self.assertEqual(exec_order, [cli1_id])
            self.assertEqual(router.control_view()["records"], {})

            # CLI-2 (with real queue_priority=1) arrives while card is busy and finishes prep BEFORE CI
            server.tasks[cli2_id] = make_cli(cli2_id, 1767225960)
            router.receive(cli_client.running_workflows())
            router.pump()
            cli2_key = next(k for k in router.state.read() if cli2_id in k)
            router._prep_futures[cli2_key].result(timeout=5)
            router.pump()
            time.sleep(0.02)

            # Now CI finishes off-card prep AFTER CLI-2 -> appears on board with queued_at == ready_at
            allow_ci_prep.set()
            ci_key = next(k for k in router.state.read() if "ci_slow_prep" in k)
            router._prep_futures[ci_key].result(timeout=5)
            router.pump()
            ci_rec = router.state.read()[ci_key]
            self.assertIsNotNone(ci_rec.get("ready_at"))
            self.assertEqual(ci_rec["queued_at"], ci_rec["ready_at"])
            self.assertIn(ci_key, router.control_view()["records"])

            # Release CLI-1: CLI-2 (earlier ready_at) must run BEFORE CI (earlier created_at)
            release_cli1.set()
            self._drain_until(
                router, lambda: len(exec_order) == 3 and not router.active
            )

        self.assertEqual(exec_order, [cli1_id, cli2_id, "ci_slow_prep"])

    def test_st5_early_npu_release_hands_card_to_next_task_while_finalize_runs_offcard(
        self,
    ):
        """Verified lease_released=True hands off card early; lease_released=False fails closed."""
        import json
        import shlex
        from subprocess import CompletedProcess as CP

        for early_ok in (True, False):
            with self.subTest(lease_released=early_ok):
                ci_a = definition("case_early_1", kind="train")
                ci_b = definition("case_early_2", kind="train")
                for d in (ci_a, ci_b):
                    d.ci_overrides["docker"] = None
                service = Service([ci_a, ci_b], self.root)
                worker_root = self.root / f"blue_early_{early_ok}"
                write_workspace(worker_root)
                router = Router(worker_root, "blue", service, "reporter")
                self.routers.append(router)
                self._configure_single_card_agent_pool(router, capabilities=["train"])

                fin1_entered = threading.Event()
                allow_fin1 = threading.Event()
                run2_started = threading.Event()
                run_count = 0

                def fake_ssh(host, cmd, **_kw):
                    nonlocal run_count
                    if "lite-actions-agent" not in cmd:
                        return CP([], 0, "ok\n", "")
                    toks = shlex.split(cmd)
                    act = toks[toks.index("lite-actions-agent") + 1]
                    pl = json.loads(toks[toks.index("--payload") + 1])
                    if act == "prewarm":
                        return CP([], 0, '{"ok":true}', "")
                    if act == "prepare":
                        rd = f"/var/lib/lite-actions/runs/{pl['task_id']}/node{pl['rank']}"
                        return CP([], 0, json.dumps({"ok": True, "run_dir": rd}), "")
                    if act == "run":
                        run_count += 1
                        if run_count == 2:
                            run2_started.set()
                        return CP(
                            [],
                            0,
                            json.dumps(
                                {
                                    "ok": True,
                                    "exit_code": 0,
                                    "lease_released": early_ok,
                                }
                            ),
                            "",
                        )
                    if act == "finalize":
                        if not fin1_entered.is_set():
                            fin1_entered.set()
                            allow_fin1.wait(timeout=10)
                        return CP([], 0, '{"ok":true,"lease_released":true}', "")
                    return CP([], 0, '{"ok":true,"lease_released":true}', "")

                with (
                    service.connected(),
                    patch(
                        "ci_core.ssh_runner.model_archive", return_value=service.archive
                    ),
                    patch("ci_core.ssh_runner.ssh", side_effect=fake_ssh),
                    patch("ci_core.transport.run", side_effect=fake_ssh),
                    patch(
                        "ci_core.executor.select_remote",
                        return_value=["step 1 loss=0.5"],
                    ),
                    patch("ci_core.logs.blue_remote", return_value=(b"diag", False)),
                ):
                    router.receive([service.runs[20]])
                    pump_ready(router)
                    self.assertTrue(fin1_entered.wait(timeout=5))
                    task1_key = next(
                        k for k in router.state.read() if "case_early_1" in k
                    )
                    if early_ok:
                        for fut, _, _ in list(router.active.values()):
                            fut.result(timeout=5)
                        # FINALIZING must stay visible as RUNNING in control_view for snapshot safety.
                        self.assertEqual(
                            router.control_view()["records"][task1_key]["phase"],
                            "RUNNING",
                        )
                        router.pump()
                        self.assertTrue(run2_started.wait(timeout=5))
                    else:
                        # Fail-closed: card MUST remain held while finalize is still running.
                        router.pump()
                        self.assertFalse(run2_started.is_set())
                        self.assertEqual(
                            router.state.read()[task1_key]["phase"], "CLEANING"
                        )
                    allow_fin1.set()
                    self._drain_until(
                        router,
                        lambda: (
                            len(service.results()) == 2 and not router.has_active_work()
                        ),
                    )

                self.assertEqual(
                    {r["test_id"]: r["status"] for r in service.results()},
                    {"case_early_1": "PASS", "case_early_2": "PASS"},
                )
                for rec in router.state.read().values():
                    if early_ok:
                        self.assertNotIn("CLEANING", rec.get("phase_timestamps", {}))
                    else:
                        self.assertIn("CLEANING", rec.get("phase_timestamps", {}))

    def test_st6_offcard_cancel_never_claims_card_and_prewarm_degrades_on_legacy_agent(
        self,
    ):
        """Stale source cancels off-card without claiming; older host agent degrades prewarm cleanly."""
        from subprocess import CompletedProcess as CP

        from ci_core import ssh_runner

        # 1. Source stale during off-card prep -> CANCELLED with zero claim() calls
        service = Service([definition("stale_case", kind="train")], self.root)
        worker_root = self.root / "blue_stale"
        write_workspace(worker_root)
        router = Router(worker_root, "blue", service, "reporter")
        self.routers.append(router)
        with (
            service.connected(),
            patch(
                "ci_core.github_source.check_current",
                side_effect=ValueError("STALE_NATIVE_SOURCE"),
            ),
            patch.object(router, "claim", wraps=router.claim) as claim_spy,
        ):
            router.receive([service.runs[20]])
            pump_ready(router)
            router.flush()
        claim_spy.assert_not_called()
        self.assertEqual(service.results()[0]["status"], "CANCELLED")

        # 2. Legacy host agent rejecting 'prewarm' subcommand caches unsupported host and degrades silently
        host_alias = "legacy-agent-test-host"
        calls = []

        def fake_legacy_ssh(host, cmd, **_kw):
            calls.append(cmd)
            return CP(
                [],
                2,
                "",
                "lite-actions-agent: error: argument subcommand: invalid choice: 'prewarm'",
            )

        ssh_runner._PREWARM_UNSUPPORTED_HOSTS.discard(host_alias)
        try:
            ref = f"registry.local/ci/app@sha256:{'d' * 64}"
            self.assertFalse(
                ssh_runner.agent_prewarm(
                    {"ssh": host_alias}, ref, execute=fake_legacy_ssh
                )
            )
            # Second call short-circuits without hitting SSH again
            self.assertFalse(
                ssh_runner.agent_prewarm(
                    {"ssh": host_alias}, ref, execute=fake_legacy_ssh
                )
            )
            self.assertEqual(len(calls), 1)
        finally:
            ssh_runner._PREWARM_UNSUPPORTED_HOSTS.discard(host_alias)

    def test_st7_legacy_bloat_migration_dedup_rollback_and_fast_handoff(self):
        """2000-record bloated legacy JSON auto-migrates to compact SQLite WAL with <1s handoff & safe rollback."""
        import json

        from ci_core.job_state import _META

        worker_root = self.root / "blue_migrate"
        write_workspace(worker_root)
        state_dir = worker_root / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        pools_snap = json.loads((worker_root / "config/pools.json").read_text())
        fat_repo = {
            "full_name": "cann-framework/torchtitan-npu",
            "html_url": "https://example.invalid/repo",
            "padding": "x" * 2500,
        }
        legacy_doc: dict = {
            _META: {
                "phase": "REPORTED",
                "next_sequence": 2005,
                "workflow_order": ["github:cann-framework/torchtitan-npu:99999:1"],
            }
        }
        for i in range(2000):
            key = f"cann-framework/torchtitan-npu:{1000 + i}:1:case_000_hist"
            legacy_doc[key] = {
                "admission_seq": i + 1,
                "phase": "REPORTED",
                "published_at": 1700000000.0 + i,
                "digest": f"dig-{i}",
                "defaults": {"worker": "blue", "target_pool": "pool_blue"},
                "item": {
                    "case_id": "case_000_hist",
                    "test_id": "hist",
                    "worker": "blue",
                    "target_pool": "pool_blue",
                    "kind": "train",
                    "order": 0,
                },
                "run": {
                    "_ci_provider": "github",
                    "_ci_repo": "cann-framework/torchtitan-npu",
                    "id": 1000 + i,
                    "run_attempt": 1,
                    "head_sha": "a" * 40,
                    "path": ".github/workflows/ci.yml",
                    "actor": {"login": "alice", "avatar_url": "u" * 300},
                    "repository": fat_repo,
                    "head_repository": fat_repo,
                    "head_commit": {"message": "m" * 600},
                },
                "runtime": {"pools_snapshot": pools_snap, "lease_id": f"l-{i}"},
                "report": {"status": "PASS", "exit_code": 0},
            }
        legacy_path = state_dir / "unified-jobs.json"
        legacy_bytes = json.dumps(legacy_doc, indent=2).encode("utf-8")
        legacy_path.write_bytes(legacy_bytes)

        service = Service(
            [
                definition("fast_one", kind="train"),
                definition("fast_two", kind="train"),
            ],
            self.root,
        )
        router = Router(worker_root, "blue", service, "reporter")
        self.routers.append(router)
        pool = router.pools["pool_blue"]
        pool["nodes"] = pool["nodes"][:1]
        pool["nodes"][0]["allocation_groups"] = pool["nodes"][0]["allocation_groups"][
            :1
        ]

        # 1. Auto-migration shrunk DB drastically while keeping original JSON untouched.
        self.assertTrue(router.state.path.exists())
        self.assertEqual(legacy_path.read_bytes(), legacy_bytes)
        self.assertLess(router.state.path.stat().st_size, len(legacy_bytes) * 0.25)

        # 2. Historical REPORTED record stripped bloat/runtime, yet still deduplicates & rejects conflicts.
        sample_key = "cann-framework/torchtitan-npu:1000:1:case_000_hist"
        migrated = router.state.get(sample_key)
        self.assertNotIn("runtime", migrated)
        self.assertNotIn("repository", migrated["run"])
        self.assertEqual(migrated["run"]["actor"], {"login": "alice"})
        self.assertEqual(router.state.admit([(sample_key, legacy_doc[sample_key])]), [])
        conflict = {**legacy_doc[sample_key], "digest": "tampered-digest"}
        with self.assertRaises(ValueError):
            router.state.admit([(sample_key, conflict)])

        # 3. Hammer control_view() concurrently while executing 2 sequential tasks -> handoff < 1.0s.
        stop_view = threading.Event()
        view_errors: list[BaseException] = []

        def hammer_control_view():
            while not stop_view.is_set():
                try:
                    router.control_view()
                except BaseException as exc:
                    view_errors.append(exc)
                    return

        view_thread = threading.Thread(target=hammer_control_view, daemon=True)
        view_thread.start()
        marks: dict[str, float] = {}

        def fake_execute(case, run, **_kw):
            tid = run["_ci_test_id"]
            marks[f"start:{tid}"] = time.monotonic()
            if tid == "fast_one":
                time.sleep(0.05)
            out = completed_execution(worker_root, case, run)
            marks[f"end:{tid}"] = time.monotonic()
            return out

        try:
            with (
                service.connected(),
                patch("ci_core.router.prewarm_archive_cache", return_value=True),
                patch("ci_core.router.execute", side_effect=fake_execute),
            ):
                router.receive([service.runs[20]])
                pump_ready(router)
                self._drain_until(
                    router,
                    lambda: (
                        len(service.results()) == 2 and not router.has_active_work()
                    ),
                )
        finally:
            stop_view.set()
            view_thread.join(timeout=5)

        self.assertEqual(view_errors, [])
        self.assertLess(marks["start:fast_two"] - marks["end:fast_one"], 1.0)

        # 4. Rollback export produces valid legacy JSON, and re-upgrade after a
        #    rollback write automatically re-migrates without split-brain.
        exported_path = router.state.export_legacy_json(legacy_path)
        exported = json.loads(exported_path.read_text(encoding="utf-8"))
        self.assertIn(_META, exported)
        self.assertGreaterEqual(exported[_META]["next_sequence"], 2007)
        self.assertIn(sample_key, exported)

        rollback_key = "cann-framework/torchtitan-npu:88888:1:case_000_rollback"
        exported[rollback_key] = {
            **exported[sample_key],
            "admission_seq": exported[_META]["next_sequence"],
            "run": {**exported[sample_key]["run"], "id": 88888},
        }
        exported[_META]["next_sequence"] += 1
        legacy_path.write_text(json.dumps(exported), encoding="utf-8")
        future_ns = time.time_ns() + 2_000_000_000
        os.utime(legacy_path, ns=(future_ns, future_ns))
        from ci_core.job_state import JobState

        with patch.dict(os.environ, {"LITE_ACTIONS_STATE_DIR": str(state_dir)}):
            reupgraded = JobState(worker_root)
            self.assertIsNotNone(reupgraded.get(rollback_key))
            reupgraded.close()

    def test_st8_slow_external_poll_does_not_block_card_handoff(self):
        """A 2.5s stalled running_workflows() poll must not delay task-1 -> task-2 handoff (<1.0s)."""
        service = Service(
            [definition("p1_one", kind="train"), definition("p1_two", kind="train")],
            self.root,
        )
        # Pre-admit both tasks so the daemon starts with queued work and runs
        # poll_external() asynchronously in poll_pool without blocking pump().
        seed_router = Router(self.root, "blue", service, "reporter")
        with service.connected():
            seed_router.receive([service.runs[20]])
        seed_router.close()

        marks: dict[str, float] = {}
        order: list[str] = []
        poll_entered = threading.Event()
        first_started = threading.Event()
        release_first = threading.Event()
        second_started = threading.Event()

        def slow_running():
            poll_entered.set()
            time.sleep(2.5)
            return []

        def fake_execute(case, run, **_kw):
            tid = run["_ci_test_id"]
            order.append(tid)
            idx = len(order)
            marks[f"start:{idx}"] = time.monotonic()
            if idx == 1:
                first_started.set()
                release_first.wait(timeout=10)
            elif idx == 2:
                second_started.set()
            out = completed_execution(self.root, case, run)
            marks[f"end:{idx}"] = time.monotonic()
            return out

        def single_node_router(*_args, **_kwargs):
            router = Router(self.root, "blue", service, "reporter")
            pool = router.pools["pool_blue"]
            pool["nodes"] = pool["nodes"][:1]
            pool["nodes"][0]["allocation_groups"] = pool["nodes"][0][
                "allocation_groups"
            ][:1]
            self.routers.append(router)
            return router

        stop_loop = threading.Event()
        errors: list[BaseException] = []

        class StoppableEvent(threading.Event):
            def wait(self, timeout=None):
                if stop_loop.is_set():
                    raise KeyboardInterrupt
                return super().wait(min(timeout, 0.1) if timeout is not None else 0.1)

        def run_main():
            try:
                with (
                    service.connected(),
                    patch.object(
                        service, "running_workflows", side_effect=slow_running
                    ),
                    patch("ci_core.router.prewarm_archive_cache", return_value=True),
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
                    patch("unified_router.threading.Event", StoppableEvent),
                    patch.multiple(
                        unified_router,
                        polled_repositories=lambda _w: (service.repo,),
                        deployment=lambda _w: (
                            "blue",
                            {
                                "state_dir": str(self.root / "state"),
                                "case_environments": {},
                                "address": "192.0.2.10",
                            },
                        ),
                        load_active_pools=lambda *a, **kw: None,
                        authorization=lambda: "fixture-token",
                        GitHubClient=lambda *a, **kw: service,
                        Router=single_node_router,
                    ),
                ):
                    unified_router.main()
            except KeyboardInterrupt:
                pass
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=run_main, daemon=True)
        t.start()
        try:
            self.assertTrue(
                poll_entered.wait(timeout=5.0),
                "background poll never entered slow_running()",
            )
            self.assertTrue(
                first_started.wait(timeout=5.0),
                "first task did not launch while slow poll was active",
            )
            release_first.set()
            self.assertTrue(
                second_started.wait(timeout=5.0),
                "second task was blocked by slow external poll",
            )
            handoff = marks["start:2"] - marks["end:1"]
            self.assertLess(handoff, 1.0)
        finally:
            stop_loop.set()
            release_first.set()
            t.join(timeout=10)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
