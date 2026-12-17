"""Artifact-to-result lifecycle scenarios; GitHub and model execution are external fixtures."""

import copy
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from ci_core.contract import create_plan, normalize
from ci_core.executor import ExternalNpuOccupancy
from ci_core.logs import select_lines
from ci_core.resources import ResourceBusy, reserve
from ci_core.router import Router, task_key
from tests.scenarios import (
    DEFAULTS,
    Service,
    completed_execution,
    definition,
    pump_ready,
    write_workspace,
)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        write_workspace(self.root)
        self.routers = []
        self.env = patch.dict(
            "os.environ",
            LITE_ACTIONS_ALLOWED_ACTORS="maintainer",
            LITE_ACTIONS_RESOURCE_LOCK_ROOT=str(self.root / "leases"),
            LITE_ACTIONS_STATE_DIR="",
        )
        self.env.start()

    def tearDown(self):
        for router in self.routers:
            router.close()
        self.env.stop()
        self.temp.cleanup()

    def router(self, service, worker="blue", *, existing=None):
        root = existing or self.root / worker
        if not existing:
            write_workspace(root)
        router = Router(root, worker, service, "reporter")
        self.routers.append(router)
        return router

    def drain(self, router):
        for _ in range(20):
            for future in list(router._prep_futures.values()):
                try:
                    future.result(10)
                except Exception:
                    pass
            for future, _, _ in list(router.active.values()):
                future.result(10)
            for future in list(router._post_futures.values()):
                future.result(10)
            router.pump()
            router.flush()
            if (
                not router.active
                and not router._prep_futures
                and not router._post_futures
            ):
                return
        self.fail("workflow did not settle")

    def test_model_artifact_worker_probe_runs_builtin_probe_only(self):
        service = Service(
            [
                definition("blue_os", kind="worker_probe"),
                definition("yellow_os", kind="worker_probe", worker="yellow"),
            ],
            self.root,
        )
        blue = self.router(service)
        yellow = self.router(service, "yellow")
        with (
            service.connected(),
            patch("ci_core.router.execute") as execute,
            patch("ci_core.router.model_archive") as archive,
        ):
            for router in [blue, yellow]:
                router.tick()
                self.drain(router)
                router.tick()
            execute.assert_not_called()
            archive.assert_not_called()
        results = {(r["test_id"], r["worker"]): r for r in service.results()}
        self.assertEqual(set(results), {("blue_os", "blue"), ("yellow_os", "yellow")})
        for result in results.values():
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(result["exit_code"], 0)
            self.assertIn("WORKER_HOSTNAME=fixture", result["last_20_lines"])

    def test_training_site_defaults_for_inline_and_catalog_github_requests(self):
        dataset = {"DATASET_PATH": "tests/assets/fixtures"}
        envs = {
            "defaults": dataset,
            "approved": {**dataset, "HF_ASSETS_PATH": "/fixture/alternate"},
            "unapproved": {**dataset, "HF_ASSETS_PATH": "/other/assets"},
        }
        for inline in (True, False):
            with self.subTest(inline=inline):
                root = self.root / ("inline" if inline else "catalog")
                write_workspace(root)
                definitions = [definition(name) for name in envs]
                for case in definitions:
                    case.ci_overrides["docker"] = None
                    if inline:
                        case.env_vars = envs[case.test_name]
                service = Service(definitions, root, catalog_envs=envs)
                router = self.router(service, existing=root)
                router.pools["pool_blue"]["default_docker"] = "training"
                rules = router.workers["blue"]["case_environments"]["training"]
                rules["HF_ASSETS_PATH"].append("/fixture/alternate")
                with (
                    service.connected(),
                    patch(
                        "ci_core.router.model_archive", return_value=service.archive
                    ) as model_archive,
                    patch(
                        "ci_core.router.execute",
                        side_effect=lambda case, run, **_: completed_execution(
                            root, case, run
                        ),
                    ) as execute,
                    self.assertLogs("root", level="ERROR") as logs,
                ):
                    router.tick()
                    self.drain(router)
                self.assertIn("MODEL_ENV_NOT_APPROVED", "\n".join(logs.output))
                self.assertEqual(model_archive.call_count, 2 if inline else 3)
                self.assertEqual(
                    {r["test_id"]: r["status"] for r in service.results()},
                    {
                        "defaults": "PASS",
                        "approved": "PASS",
                        "unapproved": "INFRA_ERROR",
                    },
                )
                actual_envs = {}
                for call in execute.call_args_list:
                    case, run = call.args
                    self.assertEqual(case["docker"], "training")
                    actual_envs[run["_ci_test_id"]] = case["verified_env"]
                self.assertEqual(
                    actual_envs,
                    {
                        "defaults": {
                            **dataset,
                            "ASCEND_SET_ENV_PATH": "/fixture/cann",
                            "HF_ASSETS_PATH": "/fixture/model",
                        },
                        "approved": {
                            **envs["approved"],
                            "ASCEND_SET_ENV_PATH": "/fixture/cann",
                        },
                    },
                )

    def test_parallel_cases_hold_disjoint_devices_and_ports_until_report(self):
        service = Service([definition("first"), definition("second")], self.root)
        router = self.router(service)
        router.pools["pool_blue"]["nodes"] = router.pools["pool_blue"]["nodes"][:1]
        entered = threading.Barrier(3)
        release = threading.Event()
        cases = []

        def execute(case, run, **kwargs):
            cases.append(case)
            entered.wait(10)
            release.wait(10)
            return completed_execution(router.root, case, run)

        try:
            with (
                service.connected(),
                patch("ci_core.router.execute", side_effect=execute),
            ):
                router.tick()
                pump_ready(router)
                entered.wait(10)
                self.assertTrue(
                    set(cases[0]["allocation"][0]["devices"]).isdisjoint(
                        cases[1]["allocation"][0]["devices"]
                    )
                )
                self.assertNotEqual(cases[0]["master_port"], cases[1]["master_port"])
                for case in cases:
                    with self.assertRaises(ResourceBusy):
                        with reserve(self.root / "leases/devices", case["allocation"]):
                            pass
                release.set()
                self.drain(router)
        finally:
            release.set()
        self.assertEqual([x["status"] for x in service.results()], ["PASS", "PASS"])
        for case in cases:
            with reserve(self.root / "leases/devices", case["allocation"]):
                pass

    def test_blocked_distributed_head_waits_without_partial_lease_or_backfill(self):
        service = Service(
            [definition("distributed", nodes=2), definition("single")], self.root
        )
        router = self.router(service)
        busy = [dict(host_id="192.0.2.11:22", devices=[0, 1])]
        with service.connected(), patch("ci_core.router.execute") as execute:
            with reserve(self.root / "leases/devices", busy):
                router.tick()
                self.assertFalse(router.active)
                execute.assert_not_called()
                with reserve(
                    self.root / "leases/devices",
                    [dict(host_id="192.0.2.10:22", devices=[0, 1])],
                ):
                    pass
            execute.side_effect = lambda case, run, **kw: completed_execution(
                router.root, case, run
            )
            router.tick()
            self.drain(router)
        self.assertEqual(
            {x["test_id"]: x["status"] for x in service.results()},
            {"distributed": "PASS", "single": "PASS"},
        )

    def test_smoke_waits_past_one_hour_and_runs_after_capacity_returns(self):
        service = Service([definition("smoke", kind="npu_smoke", nodes=2)], self.root)
        router = self.router(service)
        busy = [dict(host_id="192.0.2.11:22", devices=[0, 1])]
        with service.connected():
            router.receive([service.runs[20]])
            key = task_key(service.runs[20], service.plans[20]["cases"][0])
            router.state.update(key, queued_at=time.time() - 3601)
            with reserve(self.root / "leases/devices", busy):
                router.pump()
                self.assertEqual(router.state.read()[key]["phase"], "QUEUED")
            with patch(
                "ci_core.router.execute",
                side_effect=lambda case, run, **_: completed_execution(
                    router.root, case, run
                ),
            ):
                router.pump()
                self.drain(router)
        self.assertEqual(service.results()[0]["status"], "PASS")

    def test_smoke_and_training_heads_wait_independently_with_shared_leases(self):
        for blocked_kind in ("npu_smoke", "train"):
            with self.subTest(blocked_kind=blocked_kind):
                root = self.root / blocked_kind
                root.mkdir()
                write_workspace(root)
                other_kind = "train" if blocked_kind == "npu_smoke" else "npu_smoke"
                service = Service(
                    [
                        definition("blocked_head", kind=blocked_kind, nodes=2),
                        definition("blocked_follower", kind=blocked_kind),
                        definition("other_a", kind=other_kind),
                        definition("other_b", kind=other_kind),
                    ],
                    root,
                )
                router = Router(root, "blue", service, "reporter")
                self.routers.append(router)
                entered = threading.Barrier(3)
                first_ready = threading.Event()
                release = threading.Event()
                running = {}

                def execute(case, run, **kwargs):
                    name = run["_ci_test_id"]
                    if name in {"other_a", "other_b"}:
                        running[name] = case
                        if other_kind == "npu_smoke":
                            run["_ci_phase_callback"]("LAUNCHING")
                            first_ready.set()
                        entered.wait(10)
                        if not release.wait(10):
                            raise RuntimeError("fixture wait timed out")
                    return completed_execution(root, case, run)

                busy = [dict(host_id="192.0.2.11:22", devices=[0, 1, 2, 3])]
                try:
                    with (
                        service.connected(),
                        patch("ci_core.router.execute", side_effect=execute),
                        reserve(self.root / "leases/devices", busy),
                    ):
                        router.receive([service.runs[20]])
                        pump_ready(router)
                        if other_kind == "npu_smoke":
                            self.assertTrue(first_ready.wait(10))
                            pump_ready(router)
                        entered.wait(10)
                        records = router.state.read()
                        for item in service.plans[20]["cases"][:2]:
                            self.assertEqual(
                                records[task_key(service.runs[20], item)]["phase"],
                                "QUEUED",
                            )
                        self.assertEqual(set(running), {"other_a", "other_b"})
                        allocations = [
                            {
                                (n["host_id"], d)
                                for n in case["allocation"]
                                for d in n["devices"]
                            }
                            for case in running.values()
                        ]
                        self.assertTrue(allocations[0].isdisjoint(allocations[1]))
                        ports = [case["master_port"] for case in running.values()]
                        self.assertNotEqual(*ports)
                        for case in running.values():
                            with self.assertRaises(ResourceBusy):
                                with reserve(
                                    self.root / "leases/devices", case["allocation"]
                                ):
                                    pass
                    release.set()
                    with (
                        service.connected(),
                        patch("ci_core.router.execute", side_effect=execute),
                    ):
                        self.drain(router)
                    self.assertEqual(
                        {
                            result["test_id"]: result["status"]
                            for result in service.results()
                        },
                        {d.test_name: "PASS" for d in service.definitions},
                    )
                finally:
                    release.set()
                    entered.abort()

    def test_mixed_queue_preserves_each_kind_order_without_fixed_priority(self):
        definitions = [
            definition("train_late"),
            definition("smoke_first", kind="npu_smoke"),
            definition("smoke_second", kind="npu_smoke"),
            definition("train_early"),
        ]
        service = Service(definitions, self.root)
        router = self.router(service)
        release = {d.test_name: threading.Event() for d in definitions}
        started = queue.Queue()

        def execute(case, run, **kwargs):
            name = run["_ci_test_id"]
            started.put(name)
            if not release[name].wait(10):
                raise RuntimeError("fixture wait timed out")
            return completed_execution(router.root, case, run)

        busy = [
            dict(host_id="192.0.2.10:22", devices=[2, 3]),
            dict(host_id="192.0.2.11:22", devices=[0, 1, 2, 3]),
        ]
        try:
            with (
                service.connected(),
                patch("ci_core.router.execute", side_effect=execute),
                reserve(self.root / "leases/devices", busy),
            ):
                # Admission order deliberately differs from creation order.
                for ident, day, definition_ in zip(
                    (20, 21, 22, 23), (3, 4, 2, 1), definitions, strict=True
                ):
                    run, _ = service.add_run(ident)
                    run["created_at"] = f"2026-01-{day:02d}T00:00:00Z"
                    service.plans[ident] = create_plan(
                        [normalize(definition_, DEFAULTS, 0)],
                        run_id=ident,
                        attempt=1,
                        sha=run["head_sha"],
                        workflow="lite-ci-fixture.yml",
                        defaults=DEFAULTS,
                    )
                    router.receive([run])
                observed = []
                for _ in definitions:
                    pump_ready(router)
                    name = started.get(timeout=10)
                    observed.append(name)
                    release[name].set()
                    for future, _, _ in list(router.active.values()):
                        future.result(10)
                self.drain(router)
            self.assertEqual(observed[0], "train_early")
            self.assertEqual(
                [n for n in observed if n.startswith("train_")],
                ["train_early", "train_late"],
            )
            self.assertEqual(
                [n for n in observed if n.startswith("smoke_")],
                ["smoke_first", "smoke_second"],
            )
            self.assertEqual(
                {r["test_id"]: r["status"] for r in service.results()},
                {d.test_name: "PASS" for d in definitions},
            )
        finally:
            for event in release.values():
                event.set()

    def test_unready_training_node_still_accepts_smoke_work(self):
        service = Service(
            [
                definition("training"),
                definition("communication", kind="npu_smoke", nodes=2),
            ],
            self.root,
        )
        router = self.router(service)
        router.pools["pool_blue"]["nodes"][1]["capabilities"] = ["npu_smoke"]
        seen = {}

        def execute(case, run, **kwargs):
            seen[run["_ci_test_id"]] = case["allocation"]
            return completed_execution(router.root, case, run)

        with service.connected(), patch("ci_core.router.execute", side_effect=execute):
            router.tick()
            self.drain(router)
        self.assertEqual({n["host_id"] for n in seen["training"]}, {"192.0.2.10:22"})
        self.assertEqual(len(seen["communication"]), 2)
        self.assertTrue(all(x["status"] == "PASS" for x in service.results()))

    def test_queued_run_with_artifact_is_admitted_once(self):
        service = Service([definition("training")], self.root)
        service.runs[20]["status"] = "queued"
        router = self.router(service)
        with (
            service.connected(),
            patch(
                "ci_core.router.execute",
                side_effect=lambda case, run, **kw: completed_execution(
                    router.root, case, run
                ),
            ) as execution,
        ):
            router.tick()
            router.tick()
            self.drain(router)
        self.assertEqual(execution.call_count, 1)
        self.assertEqual(service.results()[0]["status"], "PASS")

    def test_queued_run_without_artifact_retries_next_poll(self):
        service = Service([definition("training")], self.root)
        service.runs[20]["status"] = "queued"
        router = self.router(service)
        with (
            service.connected(),
            patch.object(service, "ci_request", side_effect=[None, service.plans[20]]),
        ):
            router.receive(service.running_workflows())
            self.assertFalse(router.state.read())
            router.receive(service.running_workflows())
            self.assertEqual(len(router.state.read()), 1)

    def test_running_workflows_deduplicates_queued_and_in_progress(self):
        service = Service([definition("training")], self.root)
        run = dict(service.runs[20])
        with patch.object(
            service,
            "request",
            side_effect=lambda method, path, data=None: {
                "workflow_runs": [dict(run, status="queued")]
                if "status=queued" in path
                else [dict(run, status="in_progress")]
                if "status=in_progress" in path
                else []
            },
        ):
            runs = service.running_workflows()
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["status"], "in_progress")

    def test_busy_external_devices_retry_without_quarantine_or_false_failure(self):
        service = Service([definition("training")], self.root)
        router = self.router(service)
        calls = []

        def execute(case, run, **kwargs):
            calls.append(case["allocation"])
            if len(calls) == 1:
                raise ExternalNpuOccupancy("fixture external task")
            return completed_execution(router.root, case, run)

        with service.connected(), patch("ci_core.router.execute", side_effect=execute):
            router.tick()
            self.drain(router)
            self.drain(router)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])
        self.assertEqual(service.results()[0]["status"], "PASS")
        self.assertFalse(
            any(x.get("quarantined") for x in router.state.read().values())
        )

    def test_smoke_requeue_does_not_let_later_case_pass_stale_snapshot(self):
        first = definition("first_smoke", kind="npu_smoke", nodes=2)
        second = definition("second_smoke", kind="npu_smoke")
        independent = definition("independent_smoke", kind="npu_smoke")
        independent.ci_overrides["target_pool"] = "pool_other"
        service = Service([first, second, independent], self.root)
        router = self.router(service)
        other = copy.deepcopy(router.pools["pool_blue"])
        for index, node in enumerate(other["nodes"], start=12):
            node["host_id"] = node["ssh"] = f"192.0.2.{index}:22"
            node["node_ip"] = f"192.0.2.{index}"
        router.pools["pool_other"] = other
        started, retry, launched, peer, finish, independent_started = (
            threading.Event() for _ in range(6)
        )
        attempts = []

        def execute(case, run, **kwargs):
            name = run["_ci_test_id"]
            if name == "first_smoke":
                attempts.append(case["allocation"])
                if len(attempts) == 1:
                    started.set()
                    if not retry.wait(10):
                        raise RuntimeError("occupancy fixture timed out")
                    run["_ci_phase_callback"]("CLEANING")
                    raise ExternalNpuOccupancy("fixture external task")
                run["_ci_phase_callback"]("LAUNCHING")
                launched.set()
                if not finish.wait(10):
                    raise RuntimeError("fixture wait timed out")
            elif name == "second_smoke":
                peer.set()
                if not finish.wait(10):
                    raise RuntimeError("fixture wait timed out")
            else:
                independent_started.set()
            return completed_execution(router.root, case, run)

        busy = [
            dict(host_id="192.0.2.10:22", devices=[2, 3]),
            dict(host_id="192.0.2.11:22", devices=[2, 3]),
        ]
        self.stack.enter_context(service.connected())
        self.stack.enter_context(patch("ci_core.router.execute", side_effect=execute))
        try:
            router.receive([service.runs[20]])
            keys = [
                task_key(service.runs[20], item) for item in service.plans[20]["cases"]
            ]
            with reserve(self.root / "leases/devices", busy):
                pump_ready(router)
                self.assertTrue(started.wait(10))
                self.assertTrue(independent_started.wait(10))
            original_read = router.state.read_active
            scheduler = threading.current_thread()
            snapshot_taken = False
            future = router.active[keys[0]][0]

            def read_stale_snapshot(*args, **kwargs):
                nonlocal snapshot_taken
                records = original_read(*args, **kwargs)
                if threading.current_thread() is scheduler and not snapshot_taken:
                    snapshot_taken = True
                    retry.set()
                    future.result(10)
                return records

            with patch.object(
                router.state, "read_active", side_effect=read_stale_snapshot
            ):
                router.pump()
            self.assertEqual(router.state.read()[keys[1]]["phase"], "QUEUED")
            self.assertFalse(peer.is_set())
            router.pump()
            self.assertEqual(router.state.read()[keys[0]]["phase"], "QUEUED")
            self.assertEqual(router.state.read()[keys[1]]["phase"], "QUEUED")
            with patch("ci_core.router.time.time", return_value=time.time() + 61):
                pump_ready(router)
                self.assertTrue(launched.wait(10))
                pump_ready(router)
                self.assertTrue(peer.wait(10))
            finish.set()
            self.drain(router)
            self.assertEqual(
                {result["test_id"]: result["status"] for result in service.results()},
                {item.test_name: "PASS" for item in service.definitions},
            )
        finally:
            retry.set()
            finish.set()

    def test_cancelled_smoke_is_not_requeued_after_external_occupancy(self):
        service = Service([definition("smoke", kind="npu_smoke")], self.root)
        router = self.router(service)
        started, retry = threading.Event(), threading.Event()

        def execute(case, run, **kwargs):
            started.set()
            if not retry.wait(10):
                raise RuntimeError("occupancy fixture timed out")
            run["_ci_phase_callback"]("CLEANING")
            raise ExternalNpuOccupancy("fixture external task")

        self.stack.enter_context(service.connected())
        self.stack.enter_context(patch("ci_core.router.execute", side_effect=execute))
        try:
            router.receive([service.runs[20]])
            pump_ready(router)
            self.assertTrue(started.wait(10))
            key = task_key(service.runs[20], service.plans[20]["cases"][0])
            future = router.active[key][0]
            service.runs[20]["status"] = "completed"
            router.tick()
            retry.set()
            future.result(10)
            router.pump()
            router.flush()
            self.assertEqual(
                [(r["status"], r["cleanup_verified"]) for r in service.results()],
                [("CANCELLED", True)],
            )
        finally:
            retry.set()

    def test_shutdown_preserves_completed_retry_for_restart(self):
        service = Service([definition("smoke", kind="npu_smoke")], self.root)
        router = self.router(service)
        attempts = []

        def execute(case, run, **kwargs):
            attempts.append(None)
            if len(attempts) == 1:
                run["_ci_phase_callback"]("CLEANING")
                raise ExternalNpuOccupancy("fixture external task")
            return completed_execution(router.root, case, run)

        self.stack.enter_context(service.connected())
        self.stack.enter_context(patch("ci_core.router.execute", side_effect=execute))
        router.receive([service.runs[20]])
        pump_ready(router)
        key = task_key(service.runs[20], service.plans[20]["cases"][0])
        router.active[key][0].result(10)
        router.close()
        record = router.state.read()[key]
        self.assertEqual(record["phase"], "QUEUED")
        self.assertEqual(service.results(), [])
        resumed = self.router(service, existing=router.root)
        pump_ready(resumed)
        resumed.active[key][0].result(10)
        resumed.pump()
        resumed.flush()
        record = resumed.state.read()[key]
        self.assertEqual(record["phase"], "REPORTED")
        self.assertEqual(record["report"]["status"], "PASS")

    def test_sigterm_during_handoff_does_not_hang_shutdown(self):
        waiting = threading.Event()

        class InterruptedHandoff(Future):
            def result(self, timeout=None):
                with self._condition:
                    waiting.set()
                    return super().result(timeout)

            def set_result(self, value):
                assert waiting.wait(5)
                with self._condition:
                    assert self._condition._waiters
                    with patch.object(
                        self._condition,
                        "notify_all",
                        side_effect=lambda: os.kill(os.getpid(), signal.SIGTERM),
                    ):
                        return super().set_result(value)

        old_handler = signal.signal(signal.SIGTERM, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGTERM, old_handler)
        service = Service([definition("smoke", kind="npu_smoke")], self.root)
        router = self.router(service)
        handoff = InterruptedHandoff()
        with service.connected(), patch("ci_core.router.Future", return_value=handoff):
            router.receive([service.runs[20]])
            router.pump()
            for fut in list(router._prep_futures.values()):
                fut.result(10)
            with self.assertRaises(KeyboardInterrupt):
                router.pump()
            key = task_key(service.runs[20], service.plans[20]["cases"][0])
            allocation = router.state.read()[key]["allocation"]
            closer = threading.Thread(target=router.close, daemon=True)
            closer.start()
            try:
                closer.join(3)
                self.assertFalse(closer.is_alive(), "shutdown hung on handoff")
                self.assertEqual(
                    router.state.read()[key]["report"]["status"], "CANCELLED"
                )
                with reserve(self.root / "leases/devices", allocation):
                    pass
            finally:
                if closer.is_alive():
                    with handoff._condition:
                        handoff._condition.notify_all()
                    closer.join(5)

    def test_shutdown_cancels_smoke_still_in_occupancy_check(self):
        service = Service([definition("smoke", kind="npu_smoke")], self.root)
        router = self.router(service)
        entered = threading.Event()

        def execute(case, run, **kwargs):
            entered.set()
            if not run["_ci_cancel_event"].wait(10):
                raise RuntimeError("cancellation fixture timed out")
            run["_ci_phase_callback"]("CLEANING")
            raise ExternalNpuOccupancy("fixture external task")

        self.stack.enter_context(service.connected())
        self.stack.enter_context(patch("ci_core.router.execute", side_effect=execute))
        router.receive([service.runs[20]])
        pump_ready(router)
        self.assertTrue(entered.wait(10))
        key = task_key(service.runs[20], service.plans[20]["cases"][0])
        router.close()
        record = router.state.read()[key]
        self.assertEqual(record["phase"], "REPORTED")
        self.assertEqual(record["report"]["status"], "CANCELLED")
        self.assertTrue(record["report"]["cleanup_verified"])

    def test_new_attempt_cancels_waiting_attempt_before_launch(self):
        service = Service([definition("training")], self.root)
        router = self.router(service)
        with service.connected(), patch("ci_core.router.execute") as execute:
            router.receive(service.running_workflows())
            service.add_run(20, attempt=2)
            execute.side_effect = lambda case, run, **kw: completed_execution(
                router.root, case, run
            )
            router.tick()
            self.drain(router)
        self.assertEqual(
            {x["attempt"]: x["status"] for x in service.results()},
            {1: "CANCELLED", 2: "PASS"},
        )
        self.assertEqual(execute.call_count, 1)

    def test_active_cancel_waits_for_cleanup_before_result(self):
        service = Service([definition("training")], self.root)
        router = self.router(service)
        entered = threading.Event()

        def execute(case, run, **kwargs):
            entered.set()
            self.assertTrue(run["_ci_cancel_event"].wait(10))
            return completed_execution(router.root, case, run, rc=130)

        with service.connected(), patch("ci_core.router.execute", side_effect=execute):
            router.tick()
            pump_ready(router)
            self.assertTrue(entered.wait(10))
            service.runs[20]["status"] = "completed"
            router.tick()
            self.drain(router)
        self.assertEqual(service.results()[0]["status"], "CANCELLED")
        self.assertTrue(service.results()[0]["cleanup_verified"])

    def test_report_outage_recovers_after_restart_without_reexecution(self):
        with patch.dict(
            "os.environ", LITE_ACTIONS_STATE_DIR=str(self.root / "durable-state")
        ):
            service = Service([definition("training")], self.root)
            router = self.router(service)

            def execute(case, run, **kwargs):
                service.offline = True
                return completed_execution(router.root, case, run)

            with (
                service.connected(),
                patch("ci_core.router.execute", side_effect=execute) as execution,
            ):
                router.tick()
                self.drain(router)
                self.assertEqual(
                    next(iter(router.state.read().values()))["phase"], "PENDING_REPORT"
                )
                service.offline = False
                service.runs[20]["status"] = "completed"
                release = self.root / "replacement-checkout"
                write_workspace(release)
                recovered = self.router(service, existing=release)
                with patch("ci_core.router.time.time", return_value=time.time() + 901):
                    recovered.tick()
                    recovered.tick()
            self.assertEqual(execution.call_count, 1)
            self.assertEqual(len(service.results()), 1)

    def test_admin_transaction_preserves_task_and_quarantine_during_workflow(self):
        service = Service([definition("training")], self.root)
        router = self.router(service)
        ready, release = self.root / "admin-ready", self.root / "admin-release"
        script = """import sys,time
from pathlib import Path
from ci_core.job_state import JobState
class AdminState(JobState):
    def _before_write_commit(self):
        Path(sys.argv[2]).touch()
        deadline=time.monotonic()+10
        while not Path(sys.argv[3]).exists():
            if time.monotonic()>deadline: raise TimeoutError('admin transaction')
            time.sleep(.01)
AdminState(Path(sys.argv[1])).update('operator_guard',phase='REPORTED',
    quarantined=True,allocation=[{'host_id':'192.0.2.10:22','devices':[0,1]}])
"""
        admin = subprocess.Popen(
            [sys.executable, "-c", script, str(router.root), str(ready), str(release)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        executed = threading.Event()
        errors = []

        def execute(case, run, **kwargs):
            executed.set()
            return completed_execution(router.root, case, run)

        def tick():
            try:
                router.tick()
            except Exception as exc:
                errors.append(exc)

        poller = threading.Thread(target=tick)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists():
                if time.monotonic() > deadline:
                    self.fail("admin did not reach its state transaction")
                time.sleep(0.01)
            with (
                service.connected(),
                patch("ci_core.router.execute", side_effect=execute),
            ):
                poller.start()
                executed.wait(0.5)
                release.touch()
                poller.join(10)
                self.assertFalse(poller.is_alive())
                self.assertEqual(errors, [])
                self.drain(router)
            _, stderr = admin.communicate(timeout=5)
            self.assertEqual(admin.returncode, 0, stderr)
            records = router.state.read()
            key = task_key(service.runs[20], service.plans[20]["cases"][0])
            self.assertEqual(records[key]["phase"], "REPORTED")
            self.assertTrue(records["operator_guard"]["quarantined"])
            self.assertEqual([r["status"] for r in service.results()], ["PASS"])
        finally:
            release.touch()
            if poller.ident:
                poller.join(10)
            if admin.poll() is None:
                admin.kill()
            admin.communicate()

    def test_crash_recovery_reports_infra_error_without_quarantine(self):
        service = Service([definition("training")], self.root)
        router = self.router(service)
        with service.connected(), patch("ci_core.router.execute") as execute:
            router.receive(service.running_workflows())
            key = next(iter(router.state.read()))
            router.state.update(
                key,
                phase="RUNNING",
                allocation=[
                    dict(host_id=n["host_id"], devices=n["device_ids"])
                    for n in router.pools["pool_blue"]["nodes"]
                ],
            )
            recovered = self.router(service, existing=router.root)
            recovered.tick()
            service.add_run(21)
            execute.side_effect = lambda case, run, **kwargs: completed_execution(
                recovered.root, case, run
            )
            recovered.tick()
            self.drain(recovered)
            execute.assert_called_once()
        self.assertEqual(service.results()[0]["status"], "INFRA_ERROR")
        self.assertFalse(service.results()[0]["cleanup_verified"])
        self.assertFalse(recovered.state.read()[key]["quarantined"])
        self.assertEqual(
            recovered.state.read()[
                task_key(service.runs[21], service.plans[21]["cases"][0])
            ]["phase"],
            "REPORTED",
        )

    def test_noisy_training_result_keeps_identity_and_upload_budget(self):
        service = Service([definition("training")], self.root)
        router = self.router(service)
        with (
            service.connected(),
            patch(
                "ci_core.router.execute",
                side_effect=lambda case, run, **kw: completed_execution(
                    router.root,
                    case,
                    run,
                    lines=select_lines(
                        "\n".join(
                            "[rank0] "
                            + "中文\t\x1b[31m" * 100
                            + f" step: {i} loss: 1.0 tps: 2.0"
                            for i in range(100)
                        ),
                        0,
                        require_loss=True,
                    ),
                ),
            ),
        ):
            router.tick()
            self.drain(router)
        body = next(
            c["body"] for c in service.comments if c["body"].startswith("Lite-CI-V3 ")
        )
        result = service.results()[0]
        self.assertEqual(
            (result["run_id"], result["attempt"], result["sha"], result["plan_digest"]),
            (20, 1, service.runs[20]["head_sha"], service.plans[20]["plan_digest"]),
        )
        self.assertLessEqual(len(result["last_20_lines"]), 20)
        self.assertTrue(result["last_20_lines"])
        self.assertTrue(all("loss:" in line for line in result["last_20_lines"]))
        self.assertTrue(
            all(
                len(line) <= 180 and "\t" not in line
                for line in result["last_20_lines"]
            )
        )
        self.assertLessEqual(len(body.encode()), 6100)
        self.assertLessEqual(
            len(json.dumps({"body": body}, separators=(",", ":")).encode()), 7000
        )

    def test_failed_training_reports_root_error_within_log_budget(self):
        service = Service([definition("training")], self.root)
        router = self.router(service)
        diagnostic = (
            "[rank0] ModuleNotFoundError: missing_training_dependency\n"
            + "shutdown noise\n" * 50
            + "RuntimeError: 1 integration test(s) failed:\n"
        )
        with (
            service.connected(),
            patch(
                "ci_core.router.execute",
                side_effect=lambda case, run, **kw: completed_execution(
                    router.root, case, run, rc=1, lines=select_lines(diagnostic, 1)
                ),
            ),
        ):
            router.tick()
            self.drain(router)
        result = service.results()[0]
        self.assertEqual(result["status"], "FAIL")
        self.assertTrue(
            any(
                "ModuleNotFoundError: missing_training_dependency" in line
                for line in result["last_20_lines"]
            )
        )
        self.assertLessEqual(len(result["last_20_lines"]), 20)


class Rfc24RecoveryTests(unittest.TestCase):
    def test_yellow_tick_restart_ack_and_terminal_after_lost_responses(self):
        """Use the real scheduler/outbox and state file. Only clocks/remote I/O are fakes."""
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            write_workspace(root)
            stack.enter_context(
                patch.dict(
                    os.environ,
                    LITE_ACTIONS_STATE_DIR=str(root / "state"),
                    LITE_ACTIONS_RESOURCE_LOCK_ROOT=str(root / "locks"),
                )
            )
            service = Service(
                [definition("one", kind="npu_smoke", worker="yellow")], root
            )
            run = service.runs[20]
            plan = service.plans[20]
            item = plan["cases"][0]
            key = task_key(run, item)
            stateclock = [100000.0]
            counts = {"discover": 0, "post": 0}
            stack.enter_context(
                patch(
                    "ci_core.router.time.monotonic", side_effect=lambda: stateclock[0]
                )
            )
            stack.enter_context(
                patch("ci_core.router.time.time", side_effect=lambda: stateclock[0])
            )

            def empty():
                counts["discover"] += 1
                return []

            stack.enter_context(
                patch.object(service, "running_workflows", side_effect=empty)
            )

            def start():
                router = Router(root, "yellow", service, "reporter")
                stack.callback(router.close)
                return router

            router = start()
            for _ in range(360):
                router.tick()
                stateclock[0] += 10
            self.assertEqual(counts["discover"], 60)
            self.assertEqual(service.comments, [])
            router.state.admit(
                [
                    (
                        key,
                        {
                            "phase": "QUEUED",
                            "run": run,
                            "item": item,
                            "digest": plan["plan_digest"],
                            "defaults": plan["defaults"],
                            "queued_at": stateclock[0],
                        },
                    )
                ]
            )
            original = service.send_result

            def drop(sha, body, **kwargs):
                counts["post"] += 1
                original(sha, body, **kwargs)
                raise TimeoutError("response lost after durable platform write")

            with patch.object(service, "send_result", side_effect=drop):
                router.transition(key, "QUEUED")
            self.assertEqual(len(service.comments), 1)
            # Interrupted/partitioned discovery; preserve persisted ownership without scheduling work.
            router.state.update(key, phase="QUEUED")
            router.close()
            router = start()
            stateclock[0] += 30
            router.maybe_ack(key, router.state.read()[key])
            self.assertTrue(router.state.read()[key]["progress_id"])
            self.assertEqual(len(service.comments), 1)
            router.transition(key, "CLEANING")
            router.transition(key, "CLEANING")
            self.assertEqual(len(service.comments), 1)
            router.finish(key, "FAIL", 1, ["fixture failure"])
            n = 0
            with patch.object(
                service, "commit_comments", side_effect=OSError("fixture partition")
            ):
                for _ in range(180):
                    router.tick()
                    stateclock[0] += 10
                n = router.state.read()[key]["send_attempts"]
            self.assertTrue(1 <= n <= 8)
            self.assertEqual(router.state.read()[key]["phase"], "PENDING_REPORT")
            self.assertEqual(counts["post"], 1)
            stateclock[0] += 1800
            with patch.object(service, "send_result", side_effect=drop):
                router.tick()
            self.assertEqual(counts["post"], 2)
            self.assertEqual(len(service.results()), 1)
            router.close()
            router = start()
            stateclock[0] += 1800
            router.tick()
            self.assertEqual(router.state.read()[key]["phase"], "REPORTED")
            self.assertEqual(len(service.results()), 1)
            self.assertFalse(router.active)

    def test_real_admission_and_work_use_only_data_until_execution_boundary(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            write_workspace(root)
            service = Service([definition("one", kind="npu_smoke")], root)
            import io
            import tarfile

            with tarfile.open(service.archive, "r:gz") as t:
                data = t.extractfile(".ci/lite-actions.json").read()
            marker = root / "unauthorized"
            source = f"from pathlib import Path; Path({str(marker)!r}).touch()".encode()
            with tarfile.open(service.archive, "w:gz") as t:
                for path, blob in [
                    (
                        "tests/integration_tests/tools/lite_actions/entrypoint.py",
                        source,
                    ),
                    (".ci/lite-actions.json", data),
                ]:
                    info = tarfile.TarInfo(path)
                    info.size = len(blob)
                    t.addfile(info, io.BytesIO(blob))
            stack.enter_context(
                patch.dict(
                    os.environ,
                    LITE_ACTIONS_STATE_DIR=str(root / "state"),
                    LITE_ACTIONS_RESOURCE_LOCK_ROOT=str(root / "locks"),
                )
            )
            router = Router(root, "blue", service, "reporter")
            stack.callback(router.close)
            stack.enter_context(service.connected())

            def endpoint(case, run, **_):
                self.assertEqual(
                    case["verified_env"]["ASCEND_SET_ENV_PATH"], "/fixture/cann"
                )
                return completed_execution(root, case, run)

            intercepted = stack.enter_context(
                patch("ci_core.router.execute", side_effect=endpoint)
            )
            stack.enter_context(
                patch("ci_core.router.prewarm_archive_cache", return_value=False)
            )
            pc = stack.enter_context(
                patch(
                    "subprocess.Popen",
                    side_effect=AssertionError("model process launched"),
                )
            )
            router.tick()
            pump_ready(router)
            for fut, _, _ in list(router.active.values()):
                fut.result(timeout=5)
            router.pump()
            router.flush()
            self.assertEqual(intercepted.call_count, 1)
            pc.assert_not_called()
            self.assertFalse(marker.exists())
            self.assertEqual(service.results()[0]["status"], "PASS")

    def test_single_node_full_host_allocation_combines_verified_groups(self):
        from ci_core.config import load
        from ci_core.scheduler import candidates

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_workspace(root)
            _, pools = load(root, "blue")
            case = {
                "pool": "pool_blue",
                "resources": {"nodes": 1, "devices_per_node": 4},
            }
            allocs = candidates(case, pools)
            self.assertEqual(len(allocs), 2)
            self.assertEqual(allocs[0][0]["devices"], [0, 1, 2, 3])
            pools["pool_blue"]["nodes"][0]["allocation_groups"][1]["paused"] = True
            allocs_after_pause = candidates(case, pools)
            self.assertEqual(len(allocs_after_pause), 1)
            self.assertEqual(allocs_after_pause[0][0]["host_id"], "192.0.2.11:22")
            pools["pool_blue"]["nodes"][1]["allocation_groups"][1]["verified"] = False
            self.assertEqual(candidates(case, pools), [])
