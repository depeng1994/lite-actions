"""End-to-end ST tests for bounded EASY backfilling and 32 execution slots."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from ci_core.contract import CLI_PROVIDER, create_plan, normalize
from ci_core.executor import ExternalNpuOccupancy
from ci_core.resources import PhysicalResourceCoordinator, reserve
from ci_core.router import RESOURCE_EXECUTION_SLOTS, Router, task_key
from ci_core.scheduler import (
    InFlightLease,
    is_pure_extra_allocation,
    plan_head_reservation,
)
from tests.scenarios import (
    DEFAULTS,
    Service,
    completed_execution,
    definition,
    pump_ready,
    write_workspace,
)


def _write_open_pool(
    root: Path,
    node_count: int,
    *,
    max_jobs_per_host: int = 1,
    groups_per_node: int = 1,
    qrun_policy: dict | None = None,
) -> None:
    write_workspace(root)
    nodes = []
    for idx in range(node_count):
        host = f"192.0.2.{10 + idx}:22"
        groups = [
            dict(devices=[g * 2, g * 2 + 1], verified=True)
            for g in range(groups_per_node)
        ]
        nodes.append(
            dict(
                host_id=host,
                ssh=host,
                node_ip=f"192.0.2.{10 + idx}",
                device_ids=list(range(groups_per_node * 2)),
                allocation_groups=groups,
                scheduling_mode="lite-actions",
                machine_fingerprint=f"{idx:064x}",
                environments={
                    "training": dict(
                        container_id="a" * 64,
                        image_id="sha256:" + "b" * 64,
                        image_ref="fixture:tag",
                    )
                },
            )
        )
    pool: dict = dict(
        type="ascend-a5",
        owner="blue",
        enabled=True,
        nodes=nodes,
        process_indexing="card",
        max_jobs_per_host=max_jobs_per_host,
        verified_multinode_allocations=[],
    )
    if qrun_policy is not None:
        pool["qrun_policy"] = qrun_policy
    (root / "config/pools.json").write_text(json.dumps({"pool_blue": pool}))


def _defn(name: str, *, kind: str = "train", nodes: int = 1, timeout: int = 600):
    d = definition(name, kind=kind, nodes=nodes)
    d.timeout = timeout
    return d


class BackfillSchedulingST(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        tmp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.stack.enter_context(
            patch.dict(
                "os.environ",
                LITE_ACTIONS_ALLOWED_ACTORS="maintainer",
                LITE_ACTIONS_RESOURCE_LOCK_ROOT=str(self.root / "leases"),
                LITE_ACTIONS_STATE_DIR="",
            )
        )

    def _make_router(
        self, defs: list, name: str, **pool_kw
    ) -> tuple[Path, Service, Router]:
        wroot = self.root / name
        wroot.mkdir()
        _write_open_pool(wroot, **pool_kw)
        service = Service(defs, wroot)
        router = Router(wroot, "blue", service, "reporter")
        self.addCleanup(router.close)
        return wroot, service, router

    def _add_run(
        self, service: Service, router: Router, ident: int, defs: list, *, created: str
    ):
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
        keys = [task_key(run, item) for item in service.plans[ident]["cases"]]
        state = router.state.read()
        for k in keys:
            self.assertIn("phase", state.get(k, {}), f"failed to admit {k}")
        return run, keys

    def _set_ready_order(self, router: Router, keys: list[str], base: float) -> None:
        for i, key in enumerate(keys):
            router.state.update(key, ready_at=base + i, queued_at=base + i)

    def _wait_future_done(self, router: Router, key: str) -> None:
        entry = router.active.get(key)
        if entry is not None:
            entry[0].result(10)

    def _set_running_record(
        self,
        router: Router,
        key: str,
        *,
        name: str,
        hosts: list[str],
        exec_sec: int,
        started_at: float,
        kind: str = "train",
        pool: str = "pool_blue",
    ):
        alloc = [dict(host_id=h, devices=[0, 1]) for h in hosts]
        rec = dict(
            phase="RUNNING",
            repo="cann-framework/torchtitan-npu",
            run=dict(
                id=name,
                run_attempt=1,
                head_sha="a" * 40,
                created_at="2026-01-01T00:00:00Z",
                path="lite-ci-fixture.yml",
            ),
            item=dict(
                case_id=name,
                test_id=name,
                kind=kind,
                worker="blue",
                target_pool=pool,
                resources=dict(nodes=len(hosts), devices_per_node=2),
                docker="training",
                execution_timeout_seconds=exec_sec,
                order=0,
            ),
            digest="d" * 64,
            defaults={},
            queued_at=started_at,
            admitted_at=started_at,
            ready_at=started_at,
            allocation=alloc,
            runtime=dict(execution_timeout_seconds=exec_sec, lease_id=f"lease-{name}"),
            phase_timestamps=dict(RUNNING=int(started_at)),
        )
        router.state.admit([(key, rec)])
        router.state.update(
            key,
            phase="RUNNING",
            allocation=alloc,
            runtime=rec["runtime"],
            phase_timestamps=dict(RUNNING=int(started_at)),
        )
        return alloc

    def test_st1_pure_extra_bypasses_multinode_head_without_counting_k(self):
        """3-node pool: single 2x8 lease leaves 3rd node as pure extra (0 delay, no K cap)."""
        h_defs = [
            _defn("head_a", nodes=2, timeout=7200),
            _defn("head_b", nodes=2, timeout=7200),
        ]
        s_defs = [_defn(f"extra_{i}", nodes=1, timeout=7200) for i in range(4)]
        wroot, service, router = self._make_router(h_defs + s_defs, "st1", node_count=3)
        now = time.time()
        running_alloc = self._set_running_record(
            router,
            "run-active-2x8",
            name="active2",
            hosts=["192.0.2.10:22", "192.0.2.11:22"],
            exec_sec=3600,
            started_at=now - 10,
        )
        _, h_keys = self._add_run(
            service,
            router,
            21,
            h_defs,
            created="2026-01-01T00:01:00Z",
        )
        _, s_keys = self._add_run(
            service,
            router,
            22,
            s_defs,
            created="2026-01-01T00:02:00Z",
        )
        self._set_ready_order(router, h_keys + s_keys, now - 5)
        started: list[str] = []
        entered: dict[str, threading.Event] = {
            f"extra_{i}": threading.Event() for i in range(4)
        }
        release: dict[str, threading.Event] = {
            f"extra_{i}": threading.Event() for i in range(4)
        }

        def fake_exec(case, run, **_):
            name = run["_ci_test_id"]
            started.append(name)
            run["_ci_phase_callback"]("RUNNING")
            entered[name].set()
            release[name].wait(10)
            return completed_execution(wroot, case, run)

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_exec),
            reserve(self.root / "leases/devices", running_alloc),
        ):
            for i in range(4):
                pump_ready(router)
                name = f"extra_{i}"
                self.assertTrue(
                    entered[name].wait(10), f"{name} should backfill on pure extra"
                )
                release[name].set()
                self._wait_future_done(router, s_keys[i])
            router.pump()
            state = router.state.read()
            self.assertEqual(started, [f"extra_{i}" for i in range(4)])
            self.assertEqual(state[h_keys[0]]["phase"], "QUEUED")
            self.assertEqual(state[h_keys[0]].get("bypass_count", 0), 0)

    def test_st2_overlapping_backfill_checks_shadow_time_and_clamps_cli_timeout(self):
        """Staggered 1x8 leases enforce T_shadow, skip long followers, and clamp CLI timeout."""
        # Full-week busy policy = 15 min so a 120m CLI request clamps to 15m (15+2 <= 20m).
        policy = dict(
            day_timeout_min=15,
            night_timeout_min=120,
            night_start_hour=0,
            night_end_hour=0,
        )
        defs = [
            _defn("head_2x8", nodes=2, timeout=3600),
            _defn("too_long", nodes=1, timeout=1800),
        ]
        wroot, service, router = self._make_router(
            defs, "st2", node_count=3, qrun_policy=policy
        )
        now = time.time()
        alloc_a = self._set_running_record(
            router,
            "run-a",
            name="a",
            hosts=["192.0.2.10:22"],
            exec_sec=1200,
            started_at=now,
        )
        alloc_b = self._set_running_record(
            router,
            "run-b",
            name="b",
            hosts=["192.0.2.11:22"],
            exec_sec=2400,
            started_at=now,
        )
        _, keys = self._add_run(
            service,
            router,
            31,
            defs,
            created="2026-01-01T00:01:00Z",
        )
        cli_key = f"{CLI_PROVIDER}:u/repo:20261218-040000-u-abcd:1:cli_task"
        cli_rec = dict(
            phase="QUEUED",
            repo="u/repo",
            run=dict(
                _ci_provider=CLI_PROVIDER,
                _ci_repo="u/repo",
                id="20261218-040000-u-abcd",
                run_attempt=1,
                head_sha="a" * 40,
                created_at="2026-01-01T00:02:00Z",
                path=CLI_PROVIDER,
                actor=dict(login="u"),
            ),
            item=dict(
                case_id="cli_task",
                test_id="cli_task",
                kind="cli",
                worker="blue",
                target_pool="pool_blue",
                resources=dict(nodes=1, devices_per_node=2),
                docker="training",
                execution_timeout_seconds=7200,
                order=0,
                cli=dict(
                    image_ref="img:1",
                    gitea_repo="u/repo",
                    git_ref="refs/runs/20261218-040000-u-abcd",
                    git_commit="a" * 40,
                    nnodes=1,
                    ngpus_per_node=2,
                    commands={"0": "echo ok"},
                    env={},
                    timeout_minute=120,
                    version_id="1234567890ab",
                    task_id="20261218-040000-u-abcd",
                    user="u",
                ),
            ),
            digest="c" * 64,
            defaults={},
            queued_at=now - 1,
            admitted_at=now - 1,
            ready_at=now - 1,
        )
        router.state.admit([(cli_key, cli_rec)])
        self._set_ready_order(router, keys + [cli_key], now - 5)
        seen_case: dict = {}
        done = threading.Event()

        def fake_exec(case, run, **_):
            seen_case["timeout"] = case["execution_timeout_seconds"]
            seen_case["cli_min"] = case["cli"]["timeout_minute"]
            seen_case["host"] = case["allocation"][0]["host_id"]
            done.set()
            return completed_execution(wroot, case, run)

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_exec),
            patch.object(
                router,
                "transition",
                side_effect=lambda k, p, **kw: router.state.update(k, phase=p, **kw),
            ),
            patch.object(
                router,
                "finish",
                side_effect=lambda k, *a, **kw: router.state.update(
                    k, phase="REPORTED"
                ),
            ),
            reserve(self.root / "leases/devices", alloc_a),
            reserve(self.root / "leases/devices", alloc_b),
        ):
            pump_ready(router)
            self.assertTrue(done.wait(10))
            self._wait_future_done(router, cli_key)
            state = router.state.read()
            self.assertEqual(
                seen_case, dict(timeout=900, cli_min=15, host="192.0.2.12:22")
            )
            self.assertEqual(state[keys[1]]["phase"], "QUEUED")
            self.assertEqual(state[keys[0]]["bypass_count"], 1)

        # Two distinct leases with identical end_time must NOT count as atomic_release.
        pool = router.pools["pool_blue"]
        res = plan_head_reservation(
            dict(pool="pool_blue", resources=dict(nodes=2, devices_per_node=2)),
            {"pool_blue": pool},
            [
                InFlightLease("l1", tuple(alloc_a), now + 1200),
                InFlightLease("l2", tuple(alloc_b), now + 1200),
            ],
            task_key="h",
            queue=("pool_blue", False),
        )
        self.assertFalse(res.atomic_release)
        self.assertFalse(
            is_pure_extra_allocation(
                pool, [dict(host_id="192.0.2.12:22", devices=[0, 1])], res
            )
        )

    def test_st3_forced_drain_at_k3_and_retry_preserves_bypass_count(self):
        """After K=3 overlapping bypasses, 4th short job is blocked; pre-launch retry keeps count."""
        h_defs = [_defn("head", nodes=2, timeout=3600)]
        s_defs = [_defn(f"short_{i}", nodes=1, timeout=300) for i in range(4)]
        wroot, service, router = self._make_router(h_defs + s_defs, "st3", node_count=3)
        now = time.time()
        alloc_a = self._set_running_record(
            router,
            "run-a",
            name="a",
            hosts=["192.0.2.10:22"],
            exec_sec=3600,
            started_at=now,
        )
        alloc_b = self._set_running_record(
            router,
            "run-b",
            name="b",
            hosts=["192.0.2.11:22"],
            exec_sec=3600,
            started_at=now,
        )
        _, h_keys = self._add_run(
            service,
            router,
            41,
            h_defs,
            created="2026-01-01T00:01:00Z",
        )
        _, s_keys = self._add_run(
            service,
            router,
            42,
            s_defs,
            created="2026-01-01T00:02:00Z",
        )
        self._set_ready_order(router, h_keys + s_keys, now - 5)
        started: list[str] = []
        entered: dict[str, threading.Event] = {
            f"short_{i}": threading.Event() for i in range(4)
        }
        release: dict[str, threading.Event] = {
            f"short_{i}": threading.Event() for i in range(4)
        }
        head_attempts = 0
        head_done = threading.Event()

        def fake_exec(case, run, **_):
            nonlocal head_attempts
            name = run["_ci_test_id"]
            started.append(name)
            if name == "head":
                head_attempts += 1
                if head_attempts == 1:
                    raise ExternalNpuOccupancy("transient external occupancy")
                run["_ci_phase_callback"]("RUNNING")
                head_done.set()
                return completed_execution(wroot, case, run)
            run["_ci_phase_callback"]("RUNNING")
            entered[name].set()
            release[name].wait(10)
            return completed_execution(wroot, case, run)

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_exec),
        ):
            with (
                reserve(self.root / "leases/devices", alloc_a),
                reserve(self.root / "leases/devices", alloc_b),
            ):
                for i in range(3):
                    pump_ready(router)
                    self.assertTrue(entered[f"short_{i}"].wait(10))
                    release[f"short_{i}"].set()
                    self._wait_future_done(router, s_keys[i])
                pump_ready(router)
                st = router.state.read()
                self.assertEqual(st[h_keys[0]]["bypass_count"], 3)
                self.assertIsNotNone(st[h_keys[0]]["draining_since"])
                self.assertEqual(st[s_keys[3]]["phase"], "QUEUED")
            # Free alloc_a (leave alloc_b busy so 2 nodes are free: head fits).
            router.state.update("run-a", phase="REPORTED", allocation=[])
            with reserve(self.root / "leases/devices", alloc_b):
                pump_ready(router)
                self._wait_future_done(router, h_keys[0])
                router.pump()
                # Pre-launch ExternalNpuOccupancy requeue must preserve bypass_count == 3.
                st_retry = router.state.read()[h_keys[0]]
                self.assertEqual(st_retry["phase"], "QUEUED")
                self.assertEqual(st_retry["bypass_count"], 3)
                self.assertEqual(router.state.read()[s_keys[3]]["phase"], "QUEUED")
                # Clear 60s backoff so head retries and enters RUNNING -> resets bypass_count.
                router.state.update(h_keys[0], unavailable=[])
                with router.config_lock:
                    router._external_busy_until.clear()
                router.pump()
                self.assertTrue(head_done.wait(10))
                self._wait_future_done(router, h_keys[0])
                self.assertEqual(router.state.read()[h_keys[0]]["bypass_count"], 0)
                self.assertIsNone(router.state.read()[h_keys[0]]["draining_since"])
                release["short_3"].set()

    def test_st4_smoke_backfill_and_preflight_fence(self):
        """npu_smoke backfills once prior smoke passes LAUNCHING, while keeping preflight fence."""
        defs = [
            _defn("sm_lead", kind="npu_smoke", nodes=1, timeout=3600),
            _defn("sm_head2", kind="npu_smoke", nodes=2, timeout=3600),
            _defn("sm_short", kind="npu_smoke", nodes=1, timeout=300),
        ]
        wroot, service, router = self._make_router(defs, "st4", node_count=3)
        now = time.time()
        alloc_a = self._set_running_record(
            router,
            "run-a",
            name="a",
            hosts=["192.0.2.10:22"],
            exec_sec=3600,
            started_at=now,
        )
        _, keys = self._add_run(
            service,
            router,
            51,
            defs,
            created="2026-01-01T00:01:00Z",
        )
        self._set_ready_order(router, keys, now - 5)
        lead_entered, lead_launch, lead_release = (threading.Event() for _ in range(3))
        short_entered = threading.Event()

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

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_exec),
            reserve(self.root / "leases/devices", alloc_a),
        ):
            try:
                pump_ready(router)
                self.assertTrue(lead_entered.wait(10))
                # Before LAUNCHING, preflight fence keeps sm_short queued.
                router.pump()
                self.assertEqual(router.state.read()[keys[2]]["phase"], "QUEUED")
                # Once sm_lead launches, sm_head2 (2x8) blocks and sm_short backfills onto 3rd node.
                lead_launch.set()
                self.assertTrue(router.preflight[keys[0]].wait(10))
                router.pump()
                self.assertTrue(short_entered.wait(10))
                self.assertEqual(router.state.read()[keys[1]]["bypass_count"], 1)
            finally:
                lead_launch.set()
                lead_release.set()

    def test_st5_hybrid_cross_queue_drain_promotion_and_move_up(self):
        """Cross-queue overlapping runs increment K; at K=3 draining head beats earlier other-queue."""
        t_defs = [_defn("train_head", kind="train", nodes=2, timeout=3600)]
        sm_defs = [
            _defn(f"sm_{i}", kind="npu_smoke", nodes=1, timeout=300) for i in range(4)
        ]
        pin_defs = [_defn("pinned_1x8", kind="train", nodes=1, timeout=300)]
        wroot, service, router = self._make_router(
            t_defs + sm_defs + pin_defs, "st5", node_count=3
        )
        now = time.time()
        alloc_a = self._set_running_record(
            router,
            "run-a",
            name="a",
            hosts=["192.0.2.10:22"],
            exec_sec=3600,
            started_at=now,
        )
        alloc_b = self._set_running_record(
            router,
            "run-b",
            name="b",
            hosts=["192.0.2.11:22"],
            exec_sec=3600,
            started_at=now,
        )
        _, t_keys = self._add_run(
            service,
            router,
            61,
            t_defs,
            created="2026-01-01T00:01:00Z",
        )
        _, sm_keys = self._add_run(
            service,
            router,
            62,
            sm_defs,
            created="2026-01-01T00:02:00Z",
        )
        self._set_ready_order(router, t_keys + sm_keys, now - 10)
        entered = {f"sm_{i}": threading.Event() for i in range(4)}
        release = {f"sm_{i}": threading.Event() for i in range(4)}
        pinned_started = threading.Event()

        def fake_exec(case, run, **_):
            name = run["_ci_test_id"]
            if name == "pinned_1x8":
                pinned_started.set()
                return completed_execution(wroot, case, run)
            run["_ci_phase_callback"]("LAUNCHING")
            run["_ci_phase_callback"]("RUNNING")
            if name in entered:
                entered[name].set()
                release[name].wait(10)
            return completed_execution(wroot, case, run)

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_exec),
            reserve(self.root / "leases/devices", alloc_a),
            reserve(self.root / "leases/devices", alloc_b),
        ):
            for i in range(3):
                pump_ready(router)
                self.assertTrue(entered[f"sm_{i}"].wait(10))
                release[f"sm_{i}"].set()
                self._wait_future_done(router, sm_keys[i])
            # Put sm_3 earlier than train_head in ordered_queued; draining promotion still wins.
            router.state.update(sm_keys[3], ready_at=now - 100)
            pump_ready(router)
            self.assertEqual(router.state.read()[t_keys[0]]["bypass_count"], 3)
            self.assertEqual(router.state.read()[sm_keys[3]]["phase"], "QUEUED")
            # Admin move_up of a new train task demotes draining train_head, lifting its
            # drain lock so earlier sm_3 unblocks, and pinned_1x8 runs right after it.
            _, pin_keys = self._add_run(
                service,
                router,
                63,
                [_defn("pinned_1x8", kind="train", nodes=1, timeout=300)],
                created="2026-01-01T00:03:00Z",
            )
            router.state.update(t_keys[0], queue_rank=2)
            router.state.update(pin_keys[0], queue_rank=1)
            pump_ready(router)
            self.assertTrue(entered["sm_3"].wait(10))
            release["sm_3"].set()
            self._wait_future_done(router, sm_keys[3])
            pump_ready(router)
            self.assertTrue(pinned_started.wait(10))

    def test_st6_impossible_head_unknown_lease_same_tick_and_32_slots(self):
        """Cover paused/impossible head, unknown coordinator lease, same-tick cap, and >4 slots."""
        # (a) 4-node pool, 1 running 1x8, 4x8 head + 4 short 1x8 queued -> single tick starts only 3.
        defs_a = [_defn("head4", nodes=4, timeout=3600)] + [
            _defn(f"b{i}", nodes=1, timeout=300) for i in range(4)
        ]
        wroot, service, router = self._make_router(defs_a, "st6a", node_count=4)
        now = time.time()
        alloc_a = self._set_running_record(
            router,
            "run-a",
            name="a",
            hosts=["192.0.2.10:22"],
            exec_sec=3600,
            started_at=now,
        )
        _, keys = self._add_run(
            service,
            router,
            71,
            defs_a,
            created="2026-01-01T00:01:00Z",
        )
        self._set_ready_order(router, keys, now - 5)
        hold = threading.Event()
        entered = threading.Barrier(4)

        def fake_exec_a(case, run, **_):
            entered.wait(10)
            hold.wait(10)
            return completed_execution(wroot, case, run)

        with (
            service.connected(),
            patch("ci_core.router.execute", side_effect=fake_exec_a),
            reserve(self.root / "leases/devices", alloc_a),
        ):
            try:
                pump_ready(router)
                entered.wait(10)
                st = router.state.read()
                self.assertEqual(st[keys[0]]["bypass_count"], 3)
                self.assertEqual(st[keys[4]]["phase"], "QUEUED")
            finally:
                hold.set()

        # (b) Impossible head (paused peers) must not block 1x8 or bump bypass_count.
        defs_b = [
            _defn("imp2", nodes=2, timeout=3600),
            _defn("ok1", nodes=1, timeout=3600),
        ]
        wroot_b, service_b, router_b = self._make_router(defs_b, "st6b", node_count=2)
        router_b.pools["pool_blue"]["nodes"][1]["paused"] = True
        _, b_keys = self._add_run(
            service_b,
            router_b,
            72,
            defs_b,
            created="2026-01-01T00:01:00Z",
        )
        ok_done = threading.Event()
        with (
            service_b.connected(),
            patch(
                "ci_core.router.execute",
                side_effect=lambda c, r, **kw: (
                    ok_done.set(),
                    completed_execution(wroot_b, c, r),
                )[1],
            ),
        ):
            pump_ready(router_b)
            self.assertTrue(ok_done.wait(10))
            self.assertEqual(router_b.state.read()[b_keys[0]].get("bypass_count", 0), 0)

        # (c) Sibling-worker unknown coordinator lease keeps same-queue strictly FIFO;
        #     and 2-group host with max_jobs_per_host=2 allows pure extra on sibling group.
        defs_c = [_defn("h2", nodes=2, timeout=3600), _defn("f1", nodes=1, timeout=60)]
        _, service_c, router_c = self._make_router(defs_c, "st6c", node_count=2)
        coord = PhysicalResourceCoordinator(self.root / "leases-c")
        router_c.coordinator = coord
        router_c._coordinator_active = True
        sib = coord.acquire(
            [dict(host_id="192.0.2.10:22", devices=[0, 1])],
            owner_worker="blue-test-1",
            owner_zone="blue",
            pool="pool_blue",
            is_production=False,
            task_key="sibling-job",
        )
        try:
            _, c_keys = self._add_run(
                service_c,
                router_c,
                73,
                defs_c,
                created="2026-01-01T00:01:00Z",
            )
            with service_c.connected(), patch("ci_core.router.execute") as ex:
                pump_ready(router_c)
                ex.assert_not_called()
                self.assertEqual(router_c.state.read()[c_keys[1]]["phase"], "QUEUED")
        finally:
            sib.close()
        # 2-group host with max_jobs_per_host=2 allows pure extra on sibling group when cnt < 2.
        _, _, router_m = self._make_router(
            [_defn("seed")],
            "st6m",
            node_count=2,
            groups_per_node=2,
            max_jobs_per_host=2,
        )
        mpool = router_m.pools["pool_blue"]
        pair = (
            dict(host_id="192.0.2.10:22", devices=[0, 1]),
            dict(host_id="192.0.2.11:22", devices=[0, 1]),
        )
        extra_res = plan_head_reservation(
            dict(pool="pool_blue", resources=dict(nodes=2, devices_per_node=2)),
            {"pool_blue": mpool},
            [
                InFlightLease("pair", pair, now + 600),
                InFlightLease(
                    "long", (dict(host_id="192.0.2.10:22", devices=[2, 3]),), now + 1800
                ),
            ],
            task_key="hm",
            queue=("pool_blue", False),
        )
        self.assertTrue(extra_res.atomic_release)
        self.assertTrue(
            is_pure_extra_allocation(
                mpool, [dict(host_id="192.0.2.11:22", devices=[2, 3])], extra_res
            )
        )

        # (d) 6 concurrent 1x8 jobs launch simultaneously (exceeding old limit of 4; cap is 32).
        defs_d = [_defn(f"j{i}", nodes=1, timeout=300) for i in range(6)]
        wroot_d, service_d, router_d = self._make_router(defs_d, "st6d", node_count=6)
        self.assertEqual(RESOURCE_EXECUTION_SLOTS, 32)
        self.assertEqual(router_d.training._max_workers, 32)
        self._add_run(
            service_d,
            router_d,
            74,
            defs_d,
            created="2026-01-01T00:01:00Z",
        )
        bar = threading.Barrier(7)
        rel = threading.Event()

        def fake_exec_d(case, run, **_):
            bar.wait(10)
            rel.wait(10)
            return completed_execution(wroot_d, case, run)

        with (
            service_d.connected(),
            patch("ci_core.router.execute", side_effect=fake_exec_d),
        ):
            try:
                pump_ready(router_d)
                bar.wait(10)
            finally:
                rel.set()


if __name__ == "__main__":
    unittest.main()
