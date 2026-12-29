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

    def _seed_freshness(self, router: Router, keys: list[str], checked_at: float):
        for k in keys:
            rec = router.state.get(k)
            rec["run"]["_ci_source"] = {"source_sha": "a" * 40}
            router.state.update(k, run=rec["run"])
        with router._prep_lock:
            for k in keys:
                router._prep_results[k] = {
                    "checked_at": checked_at,
                    "prewarmed_hosts": set(),
                }

    def test_st7_freshness_refresh_shields_opposite_queue_and_shares_run_ttl(self):
        """Refreshing stale CI freshness shields opposite-queue tasks and shares TTL across same-run siblings."""
        sm_defs = [_defn("sm_a", kind="npu_smoke"), _defn("sm_b", kind="npu_smoke")]
        other_defs, late_defs = (
            [_defn("sm_other", kind="npu_smoke")],
            [_defn("late_job")],
        )
        wroot, svc, router = self._make_router(
            sm_defs + other_defs + late_defs, "st7a", node_count=1
        )
        now, stale = time.time(), time.monotonic() - 120.0
        ent, rel, fake_exec = self._step_gates(
            wroot, ["sm_a", "sm_b", "late_job"], smoke=True
        )
        gate, refreshed = threading.Event(), []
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
            self._seed_freshness(router, sm_keys + other_keys, stale)
            with router._prep_lock:
                router._prep_results[late_keys[0]] = {
                    "checked_at": time.monotonic(),
                    "prewarmed_hosts": set(),
                }
            st.enter_context(svc.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=fake_exec))
            st.enter_context(
                patch.object(
                    router,
                    "_refresh_freshness",
                    side_effect=lambda rec, prep: (
                        refreshed.append(rec["item"]["test_id"]),
                        gate.wait(10),
                        {**prep, "checked_at": time.monotonic()},
                    )[2],
                )
            )
            try:
                router.pump()
                self.assertIn(sm_keys[0], router._prep_futures)
                self.assertEqual(router.state.read()[late_keys[0]]["phase"], "QUEUED")
                router.pump()
                self.assertEqual(router.state.read()[late_keys[0]]["phase"], "QUEUED")
                gate.set()
                router._prep_futures[sm_keys[0]].result(10)
                router.pump()
                self.assertTrue(ent["sm_a"].wait(10))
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
                self.assertTrue(ent["sm_b"].wait(10))
                self.assertEqual(refreshed, ["sm_a"])
                rel["sm_b"].set()
                self._wait_done(router, sm_keys[1])
                router.pump()
                self.assertTrue(ent["late_job"].wait(10))
            finally:
                gate.set()
                for ev in rel.values():
                    ev.set()

    def test_st8_freshness_backfill_restart_and_offcard_timestamp_bounds(self):
        """Cover same-queue backfill refresh shield, restart off-card non-blocking, and pre-prewarm checked_at."""
        # (a) Blocked 2x8 smoke head + earlier 1x8 smoke backfiller refreshing (queue in head_reservations)
        #     shields later 1x8 opposite-queue task on both ticks.
        now, stale = time.time(), time.monotonic() - 120.0
        defs = [
            _defn("hold_b", timeout=3600),
            _defn("sm_head2", kind="npu_smoke", nodes=2, timeout=3600),
            _defn("sm_bf1", kind="npu_smoke", nodes=1, timeout=300),
            _defn("cli_late", nodes=1, timeout=300),
        ]
        wroot, svc, router = self._make_router(defs, "st8a", node_count=2)
        ent, rel, fake_exec = self._step_gates(
            wroot, ["sm_bf1", "cli_late"], smoke=True
        )
        gate = threading.Event()
        with ExitStack() as st:
            self._hold_running(
                st, svc, router, 94, ["192.0.2.10:22"], exec_sec=3600, started_at=now
            )
            sm_keys = self._admit(
                svc, router, 95, defs[1:3], created="2026-01-01T00:01:00Z"
            )
            late_keys = self._admit(
                svc, router, 96, defs[3:4], created="2026-01-01T00:02:00Z"
            )
            self._order_ready(router, sm_keys + late_keys, now - 30)
            self._seed_freshness(router, [sm_keys[1]], stale)
            with router._prep_lock:
                for k in (sm_keys[0], late_keys[0]):
                    router._prep_results[k] = {
                        "checked_at": time.monotonic(),
                        "prewarmed_hosts": set(),
                    }
            st.enter_context(svc.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=fake_exec))
            st.enter_context(
                patch.object(
                    router,
                    "_refresh_freshness",
                    side_effect=lambda rec, prep: (
                        gate.wait(10),
                        {**prep, "checked_at": time.monotonic()},
                    )[1],
                )
            )
            try:
                router.pump()
                self.assertIn(sm_keys[1], router._prep_futures)
                self.assertEqual(router.state.read()[late_keys[0]]["phase"], "QUEUED")
                router.pump()
                self.assertEqual(router.state.read()[late_keys[0]]["phase"], "QUEUED")
                gate.set()
                router._prep_futures[sm_keys[1]].result(10)
                router.pump()
                self.assertTrue(ent["sm_bf1"].wait(10))
                self.assertEqual(router.state.read()[late_keys[0]]["phase"], "QUEUED")
            finally:
                gate.set()
                for ev in rel.values():
                    ev.set()

        # (b) Post-restart ready task re-running slow _prepare_off_card (not in _prep_results)
        #     must NOT freeze opposite queue; slow prewarm must NOT forge a post-prewarm checked_at.
        defs_r = [_defn("restarted_head", nodes=2), _defn("sm_ready", kind="npu_smoke")]
        wroot_r, svc_r, r_r = self._make_router(defs_r, "st8b", node_count=1)
        r_ent, r_rel, r_exec = self._step_gates(wroot_r, ["sm_ready"], smoke=True)
        with ExitStack() as st:
            h_keys = self._admit(
                svc_r, r_r, 97, defs_r[:1], created="2026-01-01T00:01:00Z"
            )
            s_keys = self._admit(
                svc_r, r_r, 98, defs_r[1:], created="2026-01-01T00:02:00Z"
            )
            self._order_ready(r_r, h_keys + s_keys, now - 20)
            with r_r._prep_lock:
                r_r._prep_results[s_keys[0]] = {
                    "checked_at": time.monotonic(),
                    "prewarmed_hosts": set(),
                }
            r_r._prep_futures[h_keys[0]] = Future()
            st.enter_context(svc_r.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=r_exec))
            try:
                r_r.pump()
                self.assertTrue(r_ent["sm_ready"].wait(10))
            finally:
                r_r._prep_futures.pop(h_keys[0], None)
                r_rel["sm_ready"].set()
            # Slow _prepare_off_card stamps checked_at right after freshness check (t=100), not after prewarm (t=250).
            rec = r_r.state.get(s_keys[0])
            case = r_r._build_runtime_case(rec["item"], rec)
            ticks = iter([90.0, 100.0, 250.0])
            with (
                patch.object(r_r, "_check_source_freshness"),
                patch.object(r_r, "_prewarm_nodes", return_value=set()),
                patch("ci_core.router.time.monotonic", side_effect=ticks),
            ):
                res = r_r._prepare_off_card(
                    s_keys[0], rec, case, r_r.pools[case["pool"]]
                )
            self.assertEqual(res["checked_at"], 100.0)

    def _seed_reported(
        self,
        service: Service,
        router: Router,
        ident: int,
        defn,
        *,
        status: str = "PASS",
        duration: int = 360,
        finished_at: float | None = None,
    ) -> str:
        end = int(finished_at if finished_at is not None else time.time() - 60)
        key = self._admit(
            service, router, ident, [defn], created="2026-01-01T00:00:00Z"
        )[0]
        router.state.update(
            key,
            phase="REPORTED",
            published_at=end,
            phase_timestamps=dict(RUNNING=end - duration, FINISHED=end),
            report=dict(status=status),
        )
        return key

    def test_st9_historical_p90_backfills_4h_train_and_bounds_inflight_smoke(self):
        """Non-CLI PASS P90 enables 4h train backfill without clamping, bounds overrun smoke, and cold-starts safely."""
        now = time.time()
        # (a) 4h train with 5 historical PASS samples (~360..550s, P90=550s) + fast FAIL backfills
        #     into a 20m window on a 2-node pool while preserving hard timeout=14400.
        defs_a = [
            _defn("hold_20m", nodes=1, timeout=1200),
            _defn("head_16p", nodes=2, timeout=1800),
            _defn("train_4h", nodes=1, timeout=14400),
        ]
        wroot_a, svc_a, seed_router = self._make_router(defs_a, "st9a", node_count=2)
        for i, dur in enumerate((360, 390, 445, 530, 550)):
            self._seed_reported(
                svc_a,
                seed_router,
                200 + i,
                defs_a[2],
                duration=dur,
                finished_at=now - 500 + i,
            )
        self._seed_reported(
            svc_a,
            seed_router,
            209,
            defs_a[2],
            status="FAIL",
            duration=15,
            finished_at=now - 10,
        )
        seed_router.close()
        # Fresh Router hydrates historical PASS samples directly from local JobState SQLite.
        router_a = Router(wroot_a, "blue", svc_a, "reporter")
        self.addCleanup(router_a.close)
        seen_exec: dict = {}
        done_a = threading.Event()

        def exec_a(case, run, **_):
            seen_exec.update(
                test_id=run["_ci_test_id"],
                timeout=case["execution_timeout_seconds"],
                host=case["allocation"][0]["host_id"],
            )
            run["_ci_phase_callback"]("RUNNING")
            done_a.set()
            return completed_execution(wroot_a, case, run)

        with ExitStack() as st:
            self._hold_running(
                st,
                svc_a,
                router_a,
                210,
                ["192.0.2.10:22"],
                exec_sec=1200,
                started_at=now,
            )
            h_keys = self._admit(
                svc_a, router_a, 211, defs_a[1:2], created="2026-01-01T00:01:00Z"
            )
            t_keys = self._admit(
                svc_a, router_a, 212, defs_a[2:3], created="2026-01-01T00:02:00Z"
            )
            self._order_ready(router_a, h_keys + t_keys, now - 10)
            st.enter_context(svc_a.connected())
            st.enter_context(patch("ci_core.router.execute", side_effect=exec_a))
            pump_ready(router_a)
            self.assertTrue(done_a.wait(10))
            self._wait_done(router_a, t_keys[0])
            self.assertEqual(seen_exec["test_id"], "train_4h")
            self.assertEqual(seen_exec["host"], "192.0.2.11:22")
            self.assertEqual(seen_exec["timeout"], 14400)
            self.assertEqual(router_a.state.read()[h_keys[0]]["phase"], "QUEUED")
            self.assertEqual(router_a.state.read()[h_keys[0]].get("bypass_count"), 1)

        # (b) In-flight npu_smoke (hard timeout 3600s, historical P90 369s) that has already run 460s
        #     must NOT inflate shadow_time to +52m and let a 15m follower jump ahead of the 16P head.
        defs_b = [
            _defn("smoke_prefill", kind="npu_smoke", nodes=1, timeout=3600),
            _defn("head_16p", nodes=2, timeout=1800),
            _defn("follower_15m", nodes=1, timeout=900),
        ]
        wroot_b, svc_b, seed_b = self._make_router(defs_b, "st9b", node_count=2)
        for i, dur in enumerate((270, 291, 312, 369)):
            self._seed_reported(
                svc_b,
                seed_b,
                220 + i,
                defs_b[0],
                duration=dur,
                finished_at=now - 600 + i,
            )
        seed_b.close()
        router_b = Router(wroot_b, "blue", svc_b, "reporter")
        self.addCleanup(router_b.close)
        launched_b: list[str] = []
        with ExitStack() as st:
            alloc = [dict(host_id="192.0.2.10:22", devices=[0, 1])]
            sm_key = self._admit(
                svc_b, router_b, 230, defs_b[:1], created="2026-01-01T00:00:00Z"
            )[0]
            router_b.state.update(
                sm_key,
                phase="RUNNING",
                allocation=alloc,
                runtime=dict(execution_timeout_seconds=3600, lease_id="lease-smoke"),
                phase_timestamps=dict(RUNNING=int(now - 460)),
            )
            st.enter_context(reserve(self.root / "leases/devices", alloc))
            h_keys = self._admit(
                svc_b, router_b, 231, defs_b[1:2], created="2026-01-01T00:01:00Z"
            )
            f_keys = self._admit(
                svc_b, router_b, 232, defs_b[2:3], created="2026-01-01T00:02:00Z"
            )
            self._order_ready(router_b, h_keys + f_keys, now - 10)
            st.enter_context(svc_b.connected())
            st.enter_context(
                patch(
                    "ci_core.router.execute",
                    side_effect=lambda c, r, **_: (
                        launched_b.append(r["_ci_test_id"]),
                        completed_execution(wroot_b, c, r),
                    )[1],
                )
            )
            pump_ready(router_b)
            self.assertEqual(launched_b, [])
            self.assertEqual(router_b.state.read()[f_keys[0]]["phase"], "QUEUED")

        # (c) Cold-start (< 3 PASS samples) falls back strictly to hard timeout;
        #     recording the 3rd PASS via finish() enables backfill incrementally without restart.
        defs_c = [
            _defn("hold_20m", nodes=1, timeout=1200),
            _defn("head_16p", nodes=2, timeout=1800),
            _defn("cold_train_4h", nodes=1, timeout=14400),
        ]
        wroot_c, svc_c, seed_c = self._make_router(defs_c, "st9c", node_count=2)
        for i in range(2):
            self._seed_reported(
                svc_c,
                seed_c,
                240 + i,
                defs_c[2],
                duration=300,
                finished_at=now - 500 + i,
            )
        for i in range(3):
            self._seed_reported(
                svc_c,
                seed_c,
                245 + i,
                defs_c[2],
                status="FAIL",
                duration=20,
                finished_at=now - 400 + i,
            )
        seed_c.close()
        router_c = Router(wroot_c, "blue", svc_c, "reporter")
        self.addCleanup(router_c.close)
        done_c = threading.Event()
        with ExitStack() as st:
            self._hold_running(
                st,
                svc_c,
                router_c,
                250,
                ["192.0.2.10:22"],
                exec_sec=1200,
                started_at=now,
            )
            h_keys = self._admit(
                svc_c, router_c, 251, defs_c[1:2], created="2026-01-01T00:01:00Z"
            )
            c_keys = self._admit(
                svc_c, router_c, 252, defs_c[2:3], created="2026-01-01T00:02:00Z"
            )
            self._order_ready(router_c, h_keys + c_keys, now - 10)
            st.enter_context(svc_c.connected())
            st.enter_context(
                patch(
                    "ci_core.router.execute",
                    side_effect=lambda c, r, **_: (
                        done_c.set(),
                        completed_execution(wroot_c, c, r),
                    )[1],
                )
            )
            pump_ready(router_c)
            # Only 2 PASS samples so far -> falls back to 14400s -> blocked.
            self.assertFalse(done_c.is_set())
            self.assertEqual(router_c.state.read()[c_keys[0]]["phase"], "QUEUED")
            # Complete a 3rd PASS sample via finish() -> incremental cache activates backfill immediately.
            third = self._admit(
                svc_c, router_c, 253, defs_c[2:3], created="2026-01-01T00:00:30Z"
            )[0]
            router_c.state.update(
                third,
                phase="RUNNING",
                phase_timestamps=dict(RUNNING=int(now - 320)),
            )
            router_c.finish(third, "PASS", 0, ["ok"], True, finished_at=int(now))
            pump_ready(router_c)
            self.assertTrue(done_c.wait(10))
            self._wait_done(router_c, c_keys[0])


if __name__ == "__main__":
    unittest.main()
