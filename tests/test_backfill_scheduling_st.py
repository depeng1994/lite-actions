"""End-to-end failure-mode STs for bounded EASY backfilling and 32 execution slots."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from ci_core.contract import CLI_PROVIDER, create_plan, normalize
from ci_core.control_tasks import ControlCenterTaskClient
from ci_core.egress_policy import Egress
from ci_core.executor import ExternalNpuOccupancy
from ci_core.gitcode import MultiPlatformClient
from ci_core.resources import PhysicalResourceCoordinator, reserve
from ci_core.router import Router, task_key
from tests.scenarios import (
    DEFAULTS,
    Service,
    completed_execution,
    definition,
    pump_ready,
    write_workspace,
)
from tests.test_cli_task_dispatch_st import (
    CONTROL_TOKEN,
    FakeControlServer,
    _sample_cli_task,
)


def _write_open_pool(
    root: Path, node_count: int, *, qrun_policy: dict | None = None
) -> None:
    write_workspace(root)
    path = root / "config/pools.json"
    pool = json.loads(path.read_text())["pool_blue"]
    tpl = pool["nodes"][0]
    pool.update(
        type="ascend-a5",
        process_indexing="card",
        max_jobs_per_host=1,
        verified_multinode_allocations=[],
        nodes=[
            {
                **tpl,
                "host_id": f"192.0.2.{10 + i}:22",
                "ssh": f"192.0.2.{10 + i}:22",
                "node_ip": f"192.0.2.{10 + i}",
                "device_ids": [0, 1],
                "allocation_groups": [dict(devices=[0, 1], verified=True)],
                "scheduling_mode": "lite-actions",
                "machine_fingerprint": f"{i:064x}",
            }
            for i in range(node_count)
        ],
    )
    if qrun_policy is not None:
        pool["qrun_policy"] = qrun_policy
    path.write_text(json.dumps({"pool_blue": pool}))


def _defn(name: str, *, kind: str = "train", nodes: int = 1, timeout: int = 600):
    d = definition(name, kind=kind, nodes=nodes)
    d.timeout = timeout
    return d


class BackfillSchedulingST(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(
            patch.dict(
                "os.environ",
                LITE_ACTIONS_ALLOWED_ACTORS="maintainer",
                LITE_ACTIONS_RESOURCE_LOCK_ROOT=str(self.root / "leases"),
                LITE_ACTIONS_STATE_DIR="",
            )
        )

    def _make_router(
        self, defs: list, name: str, *, node_count: int | None = 3, client=None, **kw
    ) -> tuple[Path, Service, Router]:
        wroot = self.root / name
        wroot.mkdir()
        if node_count is None:
            write_workspace(wroot)
        else:
            _write_open_pool(wroot, node_count, **kw)
        service = Service(defs, wroot)
        router = Router(wroot, "blue", client or service, "reporter")
        self.addCleanup(router.close)
        return wroot, service, router

    def _admit(
        self, service: Service, router: Router, ident: int, defs: list, *, created: str
    ) -> list[str]:
        run, _ = service.add_run(ident)
        run["created_at"] = created
        service.plans[ident] = create_plan(
            [normalize(d, DEFAULTS, i) for i, d in enumerate(defs)],
            run_id=ident,
            attempt=1,
            sha=run["head_sha"],
            workflow="lite-ci-fixture.yml",
            defaults=DEFAULTS,
        )
        with service.connected():
            router.receive([run])
        return [task_key(run, item) for item in service.plans[ident]["cases"]]

    def _order_ready(self, router: Router, keys: list[str], base: float) -> None:
        for i, key in enumerate(keys):
            router.state.update(key, ready_at=base + i, queued_at=base + i)

    def _wait_done(self, router: Router, key: str) -> None:
        entry = router.active.get(key)
        if entry is not None:
            entry[0].result(10)

    def _hold_running(
        self,
        stack: ExitStack,
        service: Service,
        router: Router,
        ident: int,
        hosts: list[str],
        *,
        exec_sec: int,
        started_at: float,
        devices: list[int] | None = None,
    ) -> str:
        devs = devices or [0, 1]
        alloc = [dict(host_id=h, devices=devs) for h in hosts]
        key = self._admit(
            service,
            router,
            ident,
            [_defn(f"hold_{ident}", nodes=len(hosts), timeout=exec_sec)],
            created="2026-01-01T00:00:00Z",
        )[0]
        router.state.update(
            key,
            phase="RUNNING",
            allocation=alloc,
            runtime=dict(execution_timeout_seconds=exec_sec, lease_id=f"lease-{ident}"),
            phase_timestamps=dict(RUNNING=int(started_at)),
        )
        stack.enter_context(reserve(self.root / "leases/devices", alloc))
        return key

    def _step_gates(self, wroot: Path, names: list[str], *, smoke: bool = False):
        entered = {n: threading.Event() for n in names}
        release = {n: threading.Event() for n in names}

        def fake_exec(case, run, **_):
            name = run["_ci_test_id"]
            if smoke:
                run["_ci_phase_callback"]("LAUNCHING")
            run["_ci_phase_callback"]("RUNNING")
            if name in entered:
                entered[name].set()
                release[name].wait(10)
            return completed_execution(wroot, case, run)

        return entered, release, fake_exec

    def test_st1_pure_extra_bypasses_multinode_head_without_counting_k(self):
        """Single 2x8 lease leaves 3rd node as pure extra (0 delay, bypass_count stays 0)."""
        h_defs = [_defn("head_a", nodes=2, timeout=7200)]
        s_defs = [_defn(f"extra_{i}", nodes=1, timeout=7200) for i in range(4)]
        wroot, service, router = self._make_router(
            [_defn("hold_10", nodes=2, timeout=3600)] + h_defs + s_defs, "st1"
        )
        now = time.time()
        entered, release, fake_exec = self._step_gates(
            wroot, [d.test_name for d in s_defs]
        )
        with ExitStack() as st:
            self._hold_running(
                st,
                service,
                router,
                10,
                ["192.0.2.10:22", "192.0.2.11:22"],
                exec_sec=3600,
                started_at=now - 10,
            )
            h_keys = self._admit(
                service, router, 21, h_defs, created="2026-01-01T00:01:00Z"
            )
            s_keys = self._admit(
                service, router, 22, s_defs, created="2026-01-01T00:02:00Z"
            )
            self._order_ready(router, h_keys + s_keys, now - 5)
            st.enter_context(service.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=fake_exec))
            try:
                for i, key in enumerate(s_keys):
                    pump_ready(router)
                    self.assertTrue(entered[f"extra_{i}"].wait(10))
                    release[f"extra_{i}"].set()
                    self._wait_done(router, key)
                router.pump()
                head = router.state.read()[h_keys[0]]
                self.assertEqual(head["phase"], "QUEUED")
                self.assertEqual(head.get("bypass_count", 0), 0)
            finally:
                for ev in release.values():
                    ev.set()

    def test_st2_overlapping_backfill_checks_shadow_time_and_clamps_cli_timeout(self):
        """Staggered 1x8 leases enforce T_shadow, skip long followers, and clamp CLI timeout."""
        policy = dict(
            day_timeout_min=15,
            night_timeout_min=120,
            night_start_hour=0,
            night_end_hour=0,
        )
        defs = [
            _defn("hold_10", nodes=1, timeout=1200),
            _defn("hold_11", nodes=1, timeout=2400),
            _defn("head_2x8", nodes=2, timeout=3600),
            _defn("too_long", nodes=1, timeout=1800),
        ]
        cli_task = _sample_cli_task("20261218-040000-a00888888", nnodes=1)
        cli_task.update(
            ngpus_per_node=2, timeout_minute=120, commands={"0": "echo ok"}, env={}
        )
        cc_server = FakeControlServer([cli_task])
        cc_cfg = {
            "state_dir": str(self.root / "st2-state"),
            "control_center": {"url": "https://cc.invalid"},
        }
        cc_client = ControlCenterTaskClient(
            "blue", cc_cfg, CONTROL_TOKEN, Egress("blue", cc_cfg)
        )
        wroot, service, router = self._make_router(
            defs,
            "st2",
            qrun_policy=policy,
            client=MultiPlatformClient(None, {}, control_tasks=cc_client),
        )
        router.client.github = service
        now = time.time()
        seen_case: dict = {}
        done = threading.Event()

        def fake_exec(case, run, **_):
            seen_case.update(
                timeout=case["execution_timeout_seconds"],
                cli_min=case["cli"]["timeout_minute"],
                host=case["allocation"][0]["host_id"],
            )
            done.set()
            return completed_execution(wroot, case, run)

        with ExitStack() as st:
            st.enter_context(
                patch.object(cc_client, "request", side_effect=cc_server.handle)
            )
            self._hold_running(
                st,
                service,
                router,
                10,
                ["192.0.2.10:22"],
                exec_sec=1200,
                started_at=now,
            )
            self._hold_running(
                st,
                service,
                router,
                11,
                ["192.0.2.11:22"],
                exec_sec=2400,
                started_at=now,
            )
            keys = self._admit(
                service, router, 31, defs[2:], created="2026-01-01T00:01:00Z"
            )
            router.receive(cc_client.running_workflows())
            cli_key = f"{CLI_PROVIDER}:{cli_task['gitea_repo']}:{cli_task['task_id']}:1:cli_task"
            self._order_ready(router, keys + [cli_key], now - 5)
            st.enter_context(service.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=fake_exec))
            pump_ready(router)
            self.assertTrue(done.wait(10))
            self._wait_done(router, cli_key)
            state = router.state.read()
            self.assertEqual(
                seen_case, dict(timeout=900, cli_min=15, host="192.0.2.12:22")
            )
            self.assertEqual(state[keys[1]]["phase"], "QUEUED")
            self.assertEqual(state[keys[0]]["bypass_count"], 1)

    def test_st3_forced_drain_at_k3_and_retry_preserves_bypass_count(self):
        """After K=3 overlapping bypasses (incl. same end_time), 4th blocks; retry preserves K."""
        h_defs = [_defn("head", nodes=2, timeout=3600)]
        s_defs = [_defn(f"short_{i}", nodes=1, timeout=300) for i in range(4)]
        wroot, service, router = self._make_router(
            [_defn("hold_10", timeout=3600), _defn("hold_11", timeout=3600)]
            + h_defs
            + s_defs,
            "st3",
        )
        now = time.time()
        entered, release, base_exec = self._step_gates(
            wroot, [d.test_name for d in s_defs]
        )
        attempts, head_done = 0, threading.Event()

        def fake_exec(case, run, **_):
            nonlocal attempts
            if run["_ci_test_id"] == "head":
                attempts += 1
                if attempts == 1:
                    raise ExternalNpuOccupancy("transient")
                run["_ci_phase_callback"]("RUNNING")
                head_done.set()
                return completed_execution(wroot, case, run)
            return base_exec(case, run)

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_exec),
        ):
            try:
                with ExitStack() as st_b:
                    self._hold_running(
                        st_b,
                        service,
                        router,
                        11,
                        ["192.0.2.11:22"],
                        exec_sec=3600,
                        started_at=now,
                    )
                    with ExitStack() as st_a:
                        k_a = self._hold_running(
                            st_a,
                            service,
                            router,
                            10,
                            ["192.0.2.10:22"],
                            exec_sec=3600,
                            started_at=now,
                        )
                        h_keys = self._admit(
                            service, router, 41, h_defs, created="2026-01-01T00:01:00Z"
                        )
                        s_keys = self._admit(
                            service, router, 42, s_defs, created="2026-01-01T00:02:00Z"
                        )
                        self._order_ready(router, h_keys + s_keys, now - 5)
                        for i in range(3):
                            pump_ready(router)
                            self.assertTrue(entered[f"short_{i}"].wait(10))
                            release[f"short_{i}"].set()
                            self._wait_done(router, s_keys[i])
                        pump_ready(router)
                        st = router.state.read()
                        self.assertEqual(st[h_keys[0]]["bypass_count"], 3)
                        self.assertIsNotNone(st[h_keys[0]]["draining_since"])
                        self.assertEqual(st[s_keys[3]]["phase"], "QUEUED")
                    # Release node 0 -> head attempts, hits ExternalNpuOccupancy -> keeps K=3.
                    router.state.update(k_a, phase="REPORTED", allocation=[])
                    pump_ready(router)
                    self._wait_done(router, h_keys[0])
                    router.pump()
                    self.assertEqual(router.state.read()[h_keys[0]]["bypass_count"], 3)
                    self.assertEqual(router.state.read()[s_keys[3]]["phase"], "QUEUED")
                    router.state.update(h_keys[0], unavailable=[])
                    with router.config_lock:
                        router._external_busy_until.clear()
                    router.pump()
                    self.assertTrue(head_done.wait(10))
                    self._wait_done(router, h_keys[0])
                    self.assertEqual(router.state.read()[h_keys[0]]["bypass_count"], 0)
            finally:
                for ev in release.values():
                    ev.set()

    def test_st4_smoke_backfill_and_preflight_fence(self):
        """npu_smoke backfills after prior smoke fires LAUNCHING while keeping preflight fence."""
        defs = [
            _defn("hold_10", timeout=3600),
            _defn("sm_lead", kind="npu_smoke", nodes=1, timeout=3600),
            _defn("sm_head2", kind="npu_smoke", nodes=2, timeout=3600),
            _defn("sm_short", kind="npu_smoke", nodes=1, timeout=300),
        ]
        wroot, service, router = self._make_router(defs, "st4")
        now = time.time()
        lead_entered, lead_launch, lead_release, short_entered = (
            threading.Event() for _ in range(4)
        )

        def fake_exec(case, run, **_):
            name = run["_ci_test_id"]
            if name == "sm_lead":
                lead_entered.set()
                lead_launch.wait(10)
                run["_ci_phase_callback"]("LAUNCHING")
                run["_ci_phase_callback"]("RUNNING")
                lead_release.wait(10)
            elif name == "sm_short":
                short_entered.set()
                run["_ci_phase_callback"]("LAUNCHING")
                run["_ci_phase_callback"]("RUNNING")
            return completed_execution(wroot, case, run)

        with ExitStack() as st:
            self._hold_running(
                st,
                service,
                router,
                10,
                ["192.0.2.10:22"],
                exec_sec=3600,
                started_at=now,
            )
            keys = self._admit(
                service, router, 51, defs[1:], created="2026-01-01T00:01:00Z"
            )
            self._order_ready(router, keys, now - 5)
            st.enter_context(service.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=fake_exec))
            try:
                pump_ready(router)
                self.assertTrue(lead_entered.wait(10))
                router.pump()
                self.assertEqual(router.state.read()[keys[2]]["phase"], "QUEUED")
                lead_launch.set()
                self.assertTrue(router.preflight[keys[0]].wait(10))
                router.pump()
                self.assertTrue(short_entered.wait(10))
                self.assertEqual(router.state.read()[keys[1]]["bypass_count"], 1)
            finally:
                lead_launch.set()
                lead_release.set()

    def test_st5_cross_queue_drain_move_up_refresh_and_train_freshness_shield(self):
        """Cross-queue K=3 drain beats earlier smoke; move_up/freshness refresh preserve priority."""
        t_defs = [_defn("train_head", nodes=2, timeout=3600)]
        sm_defs = [
            _defn(f"sm_{i}", kind="npu_smoke", nodes=1, timeout=300) for i in range(4)
        ]
        pin_defs = [_defn("pinned_1x8", nodes=1, timeout=300)]
        wroot, service, router = self._make_router(
            [_defn("hold_10", timeout=3600), _defn("hold_11", timeout=3600)]
            + t_defs
            + sm_defs
            + pin_defs,
            "st5",
        )
        now = time.time()
        entered, release, fake_exec = self._step_gates(
            wroot, [d.test_name for d in sm_defs] + ["pinned_1x8"], smoke=True
        )
        with ExitStack() as st:
            self._hold_running(
                st,
                service,
                router,
                10,
                ["192.0.2.10:22"],
                exec_sec=3600,
                started_at=now,
            )
            k_b = self._hold_running(
                st,
                service,
                router,
                11,
                ["192.0.2.11:22"],
                exec_sec=3600,
                started_at=now,
            )
            t_keys = self._admit(
                service, router, 61, t_defs, created="2026-01-01T00:01:00Z"
            )
            sm_keys = self._admit(
                service, router, 62, sm_defs, created="2026-01-01T00:02:00Z"
            )
            self._order_ready(router, t_keys + sm_keys, now - 10)
            st.enter_context(service.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=fake_exec))
            try:
                for i in range(3):
                    pump_ready(router)
                    self.assertTrue(entered[f"sm_{i}"].wait(10))
                    release[f"sm_{i}"].set()
                    self._wait_done(router, sm_keys[i])
                # Earlier sm_3 cannot beat draining train_head.
                router.state.update(sm_keys[3], ready_at=now - 100)
                pump_ready(router)
                self.assertEqual(router.state.read()[t_keys[0]]["bypass_count"], 3)
                self.assertEqual(router.state.read()[sm_keys[3]]["phase"], "QUEUED")
                # Draining train_head refreshing stale freshness shields both queues until done.
                router.state.update(k_b, phase="REPORTED", allocation=[])
                refresh_gate = threading.Event()
                t_rec = router.state.get(t_keys[0])
                t_rec["run"]["_ci_source"] = {"source_sha": "a" * 40}
                router.state.update(t_keys[0], run=t_rec["run"])
                with router._prep_lock:
                    router._prep_results[t_keys[0]]["checked_at"] = (
                        time.monotonic() - 120.0
                    )
                with patch.object(
                    router,
                    "_refresh_freshness",
                    side_effect=lambda rec, prep: (
                        refresh_gate.wait(10),
                        {**prep, "checked_at": time.monotonic()},
                    )[1],
                ):
                    router.pump()
                    self.assertIn(t_keys[0], router._prep_futures)
                    router.pump()  # Second tick while refresh is still in flight.
                    self.assertEqual(router.state.read()[sm_keys[3]]["phase"], "QUEUED")
                    refresh_gate.set()
                    router._prep_futures[t_keys[0]].result(10)
                # Restore node 1 busy; move_up new pinned head in _prep_futures must NOT let
                # old draining train_head jump ahead of it.
                router.state.update(
                    k_b,
                    phase="RUNNING",
                    allocation=[dict(host_id="192.0.2.11:22", devices=[0, 1])],
                )
                pin_keys = self._admit(
                    service, router, 63, pin_defs, created="2026-01-01T00:03:00Z"
                )
                router.state.update(t_keys[0], queue_rank=2)
                router.state.update(pin_keys[0], queue_rank=1, ready_at=now - 50)
                pending_fut: Future = Future()
                router._prep_futures[pin_keys[0]] = pending_fut
                router.pump()
                # train_head was NOT promoted over refreshing pinned_1x8, so earlier sm_3 unblocks.
                self.assertTrue(entered["sm_3"].wait(10))
                release["sm_3"].set()
                self._wait_done(router, sm_keys[3])
                router._prep_futures.pop(pin_keys[0], None)
                pump_ready(router)
                self.assertTrue(entered["pinned_1x8"].wait(10))
                release["pinned_1x8"].set()
            finally:
                for ev in release.values():
                    ev.set()

    def test_st6_same_tick_cap_impossible_unknown_lease_max_jobs_and_concurrency(self):
        """Cover same-tick K=3 cap, paused impossible head, unknown lease isolation, max_jobs=2, >4 slots."""
        # (a) Same-tick cap: 4 nodes, 1 running, 4x8 head + 4 short 1x8 -> only 3 start.
        defs_a = [
            _defn("hold_10", timeout=3600),
            _defn("head4", nodes=4, timeout=3600),
        ] + [_defn(f"b{i}", timeout=300) for i in range(4)]
        wroot_a, svc_a, r_a = self._make_router(defs_a, "st6a", node_count=4)
        now = time.time()
        bar_a, rel_a = threading.Barrier(4), threading.Event()
        with ExitStack() as st:
            self._hold_running(
                st, svc_a, r_a, 10, ["192.0.2.10:22"], exec_sec=3600, started_at=now
            )
            keys = self._admit(
                svc_a, r_a, 71, defs_a[1:], created="2026-01-01T00:01:00Z"
            )
            self._order_ready(r_a, keys, now - 5)
            st.enter_context(svc_a.connected())
            st.enter_context(
                patch(
                    "ci_core.router.execute",
                    side_effect=lambda c, r, **kw: (
                        bar_a.wait(10),
                        rel_a.wait(10),
                        completed_execution(wroot_a, c, r),
                    )[2],
                )
            )
            try:
                pump_ready(r_a)
                bar_a.wait(10)
                state = r_a.state.read()
                self.assertEqual(state[keys[0]]["bypass_count"], 3)
                self.assertEqual(state[keys[4]]["phase"], "QUEUED")
            finally:
                rel_a.set()

        # (b) Paused peer makes 2x8 head impossible -> 1x8 runs without bumping bypass_count.
        defs_b = [_defn("imp2", nodes=2, timeout=3600), _defn("ok1", timeout=3600)]
        wroot_b, svc_b, r_b = self._make_router(defs_b, "st6b", node_count=2)
        r_b.pools["pool_blue"]["nodes"][1]["paused"] = True
        b_keys = self._admit(svc_b, r_b, 72, defs_b, created="2026-01-01T00:01:00Z")
        ok_done = threading.Event()
        with (
            svc_b.connected(),
            patch(
                "ci_core.router.execute",
                side_effect=lambda c, r, **kw: (
                    ok_done.set(),
                    completed_execution(wroot_b, c, r),
                )[1],
            ),
        ):
            pump_ready(r_b)
            self.assertTrue(ok_done.wait(10))
            self.assertEqual(r_b.state.read()[b_keys[0]].get("bypass_count", 0), 0)

        # (c) Unknown sibling coordinator lease: same-queue stays FIFO, while cross-queue
        #     npu_smoke runs 4 times without bumping bypass_count or freezing the pool.
        defs_c = [_defn("h2", nodes=2, timeout=3600), _defn("f1", timeout=60)] + [
            _defn(f"xs_{i}", kind="npu_smoke", timeout=60) for i in range(4)
        ]
        wroot_c, svc_c, r_c = self._make_router(defs_c, "st6c", node_count=2)
        coord = PhysicalResourceCoordinator(self.root / "leases-c")
        r_c.coordinator, r_c._coordinator_active = coord, True
        sib = coord.acquire(
            [dict(host_id="192.0.2.10:22", devices=[0, 1])],
            owner_worker="blue-test-1",
            owner_zone="blue",
            pool="pool_blue",
            is_production=False,
            task_key="sibling-job",
        )
        c_keys = self._admit(svc_c, r_c, 73, defs_c[:2], created="2026-01-01T00:01:00Z")
        xs_keys = self._admit(
            svc_c, r_c, 74, defs_c[2:], created="2026-01-01T00:02:00Z"
        )
        self._order_ready(r_c, c_keys + xs_keys, now - 5)
        ent_c, rel_c, exec_c = self._step_gates(
            wroot_c, [d.test_name for d in defs_c[2:]], smoke=True
        )
        try:
            with svc_c.connected(), patch("ci_core.router.execute", side_effect=exec_c):
                for i, key in enumerate(xs_keys):
                    pump_ready(r_c)
                    self.assertTrue(ent_c[f"xs_{i}"].wait(10))
                    rel_c[f"xs_{i}"].set()
                    self._wait_done(r_c, key)
                state_c = r_c.state.read()
                self.assertEqual(state_c[c_keys[1]]["phase"], "QUEUED")
                self.assertEqual(state_c[c_keys[0]].get("bypass_count", 0), 0)
        finally:
            for ev in rel_c.values():
                ev.set()
            sib.close()

        # (d) End-to-end max_jobs_per_host=2 (write_workspace): atomic 2x2 lease on [0,1] + long
        #     job on 10:[2,3] leaves 11:[2,3] as pure extra (bypass_count stays 0).
        defs_m = [
            _defn("hold_80", nodes=2, timeout=600),
            _defn("hold_81", nodes=1, timeout=1800),
            _defn("h_a3", nodes=2, timeout=3600),
            _defn("ex_a3", nodes=1, timeout=3600),
        ]
        wroot_m, svc_m, r_m = self._make_router(defs_m, "st6m", node_count=None)
        m_done, m_host = threading.Event(), []
        with ExitStack() as st:
            self._hold_running(
                st,
                svc_m,
                r_m,
                80,
                ["192.0.2.10:22", "192.0.2.11:22"],
                exec_sec=600,
                started_at=now,
                devices=[0, 1],
            )
            self._hold_running(
                st,
                svc_m,
                r_m,
                81,
                ["192.0.2.10:22"],
                exec_sec=1800,
                started_at=now,
                devices=[2, 3],
            )
            m_keys = self._admit(
                svc_m, r_m, 82, defs_m[2:], created="2026-01-01T00:01:00Z"
            )
            self._order_ready(r_m, m_keys, now - 5)
            st.enter_context(svc_m.connected())
            st.enter_context(
                patch(
                    "ci_core.router.execute",
                    side_effect=lambda c, r, **kw: (
                        m_host.append(c["allocation"]),
                        m_done.set(),
                        completed_execution(wroot_m, c, r),
                    )[2],
                )
            )
            pump_ready(r_m)
            self.assertTrue(m_done.wait(10))
            self.assertEqual(m_host[0], [dict(host_id="192.0.2.11:22", devices=[2, 3])])
            self.assertEqual(r_m.state.read()[m_keys[0]].get("bypass_count", 0), 0)

        # (e) 6 concurrent 1x8 jobs launch simultaneously (exceeds legacy 4-slot cap).
        defs_d = [_defn(f"j{i}", timeout=300) for i in range(6)]
        wroot_d, svc_d, r_d = self._make_router(defs_d, "st6d", node_count=6)
        self._admit(svc_d, r_d, 75, defs_d, created="2026-01-01T00:01:00Z")
        bar_d, rel_d = threading.Barrier(7), threading.Event()
        with (
            svc_d.connected(),
            patch(
                "ci_core.router.execute",
                side_effect=lambda c, r, **kw: (
                    bar_d.wait(10),
                    rel_d.wait(10),
                    completed_execution(wroot_d, c, r),
                )[2],
            ),
        ):
            try:
                pump_ready(r_d)
                bar_d.wait(10)
            finally:
                rel_d.set()

    def test_st7_freshness_refresh_shields_opposite_queue_and_shares_run_ttl(self):
        """Refreshing stale CI freshness shields opposite-queue tasks and shares TTL across same-run siblings."""
        # (a) Earlier npu_smoke (2 sibling cases) refreshing stale freshness shields later opposite-queue task;
        #     sibling inherits refreshed checked_at while an unrelated run stays stale.
        sm_defs = [_defn("sm_a", kind="npu_smoke"), _defn("sm_b", kind="npu_smoke")]
        other_defs = [_defn("sm_other", kind="npu_smoke")]
        late_defs = [_defn("late_job", kind="train")]
        wroot, svc, router = self._make_router(
            sm_defs + other_defs + late_defs, "st7a", node_count=1
        )
        now = time.time()
        started, rel = (
            [],
            {n: threading.Event() for n in ("sm_a", "sm_b", "sm_other", "late_job")},
        )
        entered = {n: threading.Event() for n in rel}

        def fake_exec(c, r, **kw):
            name = r["_ci_test_id"]
            started.append(name)
            entered[name].set()
            rel[name].wait(10)
            return completed_execution(wroot, c, r)

        with ExitStack() as st:
            sm_keys = self._admit(
                svc, router, 91, sm_defs, created="2026-01-01T00:01:00Z"
            )
            other_keys = self._admit(
                svc, router, 92, other_defs, created="2026-01-01T00:02:00Z"
            )
            late_keys = self._admit(
                svc, router, 93, late_defs, created="2026-01-01T00:03:00Z"
            )
            self._order_ready(router, sm_keys + late_keys + other_keys, now - 20)
            stale = time.monotonic() - 120.0
            for k in sm_keys + other_keys:
                rec = router.state.get(k)
                rec["run"]["_ci_source"] = {"source_sha": "a" * 40}
                router.state.update(k, run=rec["run"])
            with router._prep_lock:
                for k in sm_keys + other_keys + late_keys:
                    router._prep_results[k] = {
                        "checked_at": stale
                        if k in sm_keys + other_keys
                        else time.monotonic(),
                        "prewarmed_hosts": set(),
                    }
            gate = threading.Event()
            refreshed = []

            def fake_refresh(rec, prep):
                refreshed.append(rec["item"]["test_id"])
                gate.wait(10)
                return {**prep, "checked_at": time.monotonic()}

            st.enter_context(svc.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=fake_exec))
            st.enter_context(
                patch.object(router, "_refresh_freshness", side_effect=fake_refresh)
            )
            try:
                router.pump()
                self.assertIn(sm_keys[0], router._prep_futures)
                # Tick 1 + Tick 2 while refresh is in flight: later opposite-queue job must NOT steal the node.
                self.assertEqual(router.state.read()[late_keys[0]]["phase"], "QUEUED")
                router.pump()
                self.assertEqual(router.state.read()[late_keys[0]]["phase"], "QUEUED")
                gate.set()
                router._prep_futures[sm_keys[0]].result(10)
                router.pump()
                self.assertTrue(entered["sm_a"].wait(10))
                self.assertEqual(router.state.read()[late_keys[0]]["phase"], "QUEUED")
                # Sibling sm_b inherited fresh checked_at; unrelated run sm_other stayed stale.
                with router._prep_lock:
                    self.assertGreater(
                        router._prep_results[sm_keys[1]]["checked_at"], stale
                    )
                    self.assertEqual(
                        router._prep_results[other_keys[0]]["checked_at"], stale
                    )
                rel["sm_a"].set()
                self._wait_done(router, sm_keys[0])
                router.pump()
                # sm_b launches immediately with zero extra _refresh_freshness call.
                self.assertTrue(entered["sm_b"].wait(10))
                self.assertEqual(refreshed, ["sm_a"])
                rel["sm_b"].set()
                self._wait_done(router, sm_keys[1])
                router.pump()
                self.assertTrue(entered["late_job"].wait(10))
                self.assertEqual(started[:3], ["sm_a", "sm_b", "late_job"])
            finally:
                gate.set()
                for ev in rel.values():
                    ev.set()

        # (b) Cross-queue backfill steal guard: blocked 2x8 head + earlier 1x8 npu_smoke refreshing
        #     + later 1x8 opposite-queue backfiller fitting T_shadow -> backfiller must NOT steal node 1.
        defs_b = [
            _defn("hold_b", timeout=3600),
            _defn("head_2x8", nodes=2, timeout=3600),
            _defn("bf_late", nodes=1, timeout=300),
            _defn("sm_early", kind="npu_smoke", nodes=1, timeout=1800),
        ]
        wroot_b, svc_b, r_b = self._make_router(defs_b, "st7b", node_count=2)
        b_ent, b_rel = (
            {n: threading.Event() for n in ("bf_late", "sm_early")},
            {n: threading.Event() for n in ("bf_late", "sm_early")},
        )
        with ExitStack() as st:
            self._hold_running(
                st, svc_b, r_b, 94, ["192.0.2.10:22"], exec_sec=3600, started_at=now
            )
            tr_keys = self._admit(
                svc_b, r_b, 95, defs_b[1:3], created="2026-01-01T00:01:00Z"
            )
            sm_b_keys = self._admit(
                svc_b, r_b, 96, defs_b[3:4], created="2026-01-01T00:02:00Z"
            )
            self._order_ready(r_b, [tr_keys[0], sm_b_keys[0], tr_keys[1]], now - 30)
            sm_rec = r_b.state.get(sm_b_keys[0])
            sm_rec["run"]["_ci_source"] = {"source_sha": "b" * 40}
            r_b.state.update(sm_b_keys[0], run=sm_rec["run"])
            with r_b._prep_lock:
                r_b._prep_results[tr_keys[0]] = {
                    "checked_at": time.monotonic(),
                    "prewarmed_hosts": set(),
                }
                r_b._prep_results[tr_keys[1]] = {
                    "checked_at": time.monotonic(),
                    "prewarmed_hosts": set(),
                }
                r_b._prep_results[sm_b_keys[0]] = {
                    "checked_at": time.monotonic() - 120.0,
                    "prewarmed_hosts": set(),
                }
            gate_b = threading.Event()
            st.enter_context(svc_b.connected())
            st.enter_context(
                patch(
                    "ci_core.router.execute",
                    side_effect=lambda c, r, **kw: (
                        b_ent[r["_ci_test_id"]].set(),
                        b_rel[r["_ci_test_id"]].wait(10),
                        completed_execution(wroot_b, c, r),
                    )[2],
                )
            )
            st.enter_context(
                patch.object(
                    r_b,
                    "_refresh_freshness",
                    side_effect=lambda rec, prep: (
                        gate_b.wait(10),
                        {**prep, "checked_at": time.monotonic()},
                    )[1],
                )
            )
            try:
                r_b.pump()
                self.assertIn(sm_b_keys[0], r_b._prep_futures)
                self.assertEqual(r_b.state.read()[tr_keys[1]]["phase"], "QUEUED")
                r_b.pump()
                self.assertEqual(r_b.state.read()[tr_keys[1]]["phase"], "QUEUED")
                gate_b.set()
                r_b._prep_futures[sm_b_keys[0]].result(10)
                r_b.pump()
                self.assertTrue(b_ent["sm_early"].wait(10))
                self.assertEqual(r_b.state.read()[tr_keys[1]]["phase"], "QUEUED")
            finally:
                gate_b.set()
                for ev in b_rel.values():
                    ev.set()


if __name__ == "__main__":
    unittest.main()
