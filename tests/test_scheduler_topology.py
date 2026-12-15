"""Scheduler contracts for independently configured communication addresses."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from ci_core.resources import PhysicalResourceCoordinator, ResourceBusy
from ci_core.router import Router, eligible_topologies, queue_telemetry
from ci_core.scheduler import (
    busy_resources_for_pool,
    candidates,
    eligible_resource_keys,
    validate_allocation,
)
from ci_core.ssh_runner import run


class CommunicationTopologyTests(unittest.TestCase):
    def test_paused_or_unavailable_nodes_are_filtered(self):
        devices = list(range(8))
        pools = {
            "pool": {
                "nodes": [
                    {
                        "host_id": "one",
                        "node_ip": "192.0.2.1",
                        "paused": True,
                        "allocation_groups": [{"devices": devices, "verified": True}],
                    },
                    {
                        "host_id": "two",
                        "node_ip": "192.0.2.2",
                        "probe_unavailable": True,
                        "allocation_groups": [{"devices": devices, "verified": True}],
                    },
                ],
                "verified_multinode_allocations": [],
            }
        }
        case = {"pool": "pool", "resources": {"nodes": 1, "devices_per_node": 8}}
        self.assertEqual(candidates(case, pools), [])

    def test_addresses_are_unique_only_within_each_multinode_allocation(self):
        devices = list(range(8))

        def node(host_id, node_ip):
            return {
                "host_id": host_id,
                "node_ip": node_ip,
                "allocation_groups": [{"devices": devices, "verified": True}],
            }

        def group(host_id):
            return {"host_id": host_id, "devices": devices}

        shared_ip = "192.0.2.1"
        pools = {
            "one": {
                "nodes": [
                    node("one-a", shared_ip),
                    node("one-b", shared_ip),
                    node("one-c", "192.0.2.3"),
                ],
                "verified_multinode_allocations": [
                    [group("one-a"), group("one-b")],
                    [group("one-a"), group("one-c")],
                ],
            },
            "independent": {
                "nodes": [node("two-a", shared_ip), node("two-b", "192.0.2.4")],
                "verified_multinode_allocations": [[group("two-a"), group("two-b")]],
            },
        }
        case = {"pool": "one", "resources": {"nodes": 2, "devices_per_node": 8}}
        invalid, valid = pools["one"]["verified_multinode_allocations"]
        self.assertEqual(candidates(case, pools), [valid])
        validate_allocation(case, pools, valid)
        with self.assertRaisesRegex(ValueError, "outside verified topology"):
            validate_allocation(case, pools, invalid)

        single_node = {**case, "resources": {"nodes": 1, "devices_per_node": 8}}
        self.assertEqual(len(candidates(single_node, pools)), 3)
        self.assertEqual(len(candidates({**case, "pool": "independent"}, pools)), 1)

        # Re-read configuration immediately before binding, even if an earlier
        # scheduler check used a different snapshot.
        with (
            patch.object(Path, "read_text", return_value=json.dumps(pools)),
            patch("ci_core.ssh_runner.allocations") as bind,
            self.assertRaisesRegex(ValueError, "outside verified topology"),
        ):
            run({**case, "allocation": invalid}, "a" * 40, "fixture", test_case="smoke")
        bind.assert_not_called()

        pools["one"]["nodes"][0]["node_ip"] = "2001:db8::1"
        pools["one"]["nodes"][1]["node_ip"] = "2001:0db8:0:0:0:0:0:1"
        pools["one"]["nodes"][2]["node_ip"] = "2001:db8::3"
        self.assertEqual(candidates(case, pools), [valid])

    def test_open_multinode_when_allowlist_empty_or_omitted(self):
        devices = list(range(8))

        def node(host_id, node_ip, *, paused=False):
            return {
                "host_id": host_id,
                "node_ip": node_ip,
                "paused": paused,
                "allocation_groups": [{"devices": devices, "verified": True}],
            }

        pools = {
            "share": {
                "nodes": [
                    node("n0", "10.200.0.1"),
                    node("n1", "10.200.0.1"),  # duplicate IP with n0
                    node("n2", "10.200.0.2"),
                    node("n3", "10.200.0.3", paused=True),
                ],
                "verified_multinode_allocations": [],
            }
        }
        case = {"pool": "share", "resources": {"nodes": 2, "devices_per_node": 8}}
        got = candidates(case, pools)
        self.assertEqual(
            [[g["host_id"] for g in alloc] for alloc in got],
            [["n0", "n2"], ["n1", "n2"]],
        )
        validate_allocation(case, pools, got[0])
        with self.assertRaisesRegex(ValueError, "outside verified topology"):
            validate_allocation(
                case,
                pools,
                [
                    {"host_id": "n0", "devices": devices},
                    {"host_id": "n1", "devices": devices},
                ],
            )
        with self.assertRaisesRegex(ValueError, "outside verified topology"):
            validate_allocation(
                case,
                pools,
                [
                    {"host_id": "n0", "devices": devices},
                    {"host_id": "n3", "devices": devices},
                ],
            )
        validate_allocation(
            case,
            pools,
            [
                {"host_id": "n0", "devices": devices},
                {"host_id": "n3", "devices": devices},
            ],
            include_paused=True,
        )
        # Omitting or setting verified_multinode_allocations=None behaves identically;
        # limit<=0 returns [] consistently across open and allowlisted pools.
        pools["share"]["verified_multinode_allocations"] = None
        self.assertEqual(candidates(case, pools), got)
        del pools["share"]["verified_multinode_allocations"]
        self.assertEqual(candidates(case, pools), got)
        self.assertEqual(candidates(case, pools, limit=0), [])
        pools["share"]["verified_multinode_allocations"] = [got[0]]
        self.assertEqual(candidates(case, pools, limit=0), [])

    def test_router_claim_and_eligible_topologies_on_open_multinode_pool(self):
        devices = list(range(8))
        nodes = [
            {
                "host_id": f"10.200.0.{10 + i}:22",
                "node_ip": f"10.200.0.{10 + i}",
                "ssh": f"a5-{i:02d}",
                "device_ids": devices,
                "allocation_groups": [{"devices": devices, "verified": True}],
                "capabilities": ["train", "cli"] if i >= 8 else ["train"],
                "environments": (
                    {
                        "env-a": {"container_id": "a" * 64},
                        "env-all": {"container_id": "b" * 64},
                    }
                    if i >= 8
                    else {"env-all": {"container_id": "b" * 64}}
                ),
            }
            for i in range(16)
        ]
        pools = {
            "a5-share": {
                "owner": "blue",
                "enabled": True,
                "type": "ascend-a5",
                "nodes": nodes,
                "verified_multinode_allocations": [],
            }
        }
        expected_upper = [f"10.200.0.{10 + i}:22" for i in range(8, 16)]
        cli_case = {
            "pool": "a5-share",
            "kind": "cli",
            "docker": "env-a",
            "resources": {"nodes": 8, "devices_per_node": 8},
        }
        got = eligible_topologies(cli_case, pools, limit=1)
        self.assertEqual([g["host_id"] for g in got[0]], expected_upper)
        with self.assertRaisesRegex(ValueError, "NO_CAPABLE_TOPOLOGY"):
            eligible_topologies(
                {**cli_case, "resources": {"nodes": 9, "devices_per_node": 8}}, pools
            )
        with self.assertRaisesRegex(ValueError, "CONTAINER_BINDING_MISSING"):
            eligible_topologies({**cli_case, "docker": "missing-env"}, pools)

        # Disjoint-first ordering puts [n0..n7] and [n8..n15] first so queue_telemetry
        # still sees healthy upper half even when n0 is quarantined.
        records = {
            "q-job": {
                "phase": "QUEUED",
                "admission_seq": 1,
                "run": {"id": 1, "created_at": "2026-12-15T00:00:00Z"},
                "item": {
                    "case_id": "c0",
                    "target_pool": "a5-share",
                    "kind": "train",
                    "worker": "blue",
                    "order": 0,
                    "docker": "env-all",
                    "resources": {"nodes": 8, "devices_per_node": 8},
                    "execution_timeout_seconds": 60,
                },
            },
            "quarantined-n0": {
                "phase": "REPORTED",
                "quarantined": True,
                "allocation": [{"host_id": "10.200.0.10:22", "devices": devices}],
            },
        }
        telem = queue_telemetry("blue", pools, records, quarantine=True)
        ix = telem[("a5-share", "train")][0]["ix"]
        self.assertTrue(ix)
        self.assertTrue(all(0 not in combo for combo in ix))
        self.assertIn(list(range(8, 16)), ix)

        # Router.claim skips busy n0..n7 and immediately claims n8..n15 for an 8-node job.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config/workers.json").write_text('{"blue":{"enabled":true}}')
            (root / "config/pools.json").write_text(json.dumps(pools))
            router = Router(root, "blue", MagicMock(), "bot")
            self.addCleanup(router.close)
            busy_alloc = [
                {"host_id": f"10.200.0.{10 + i}:22", "devices": devices}
                for i in range(8)
            ]
            router.state.update("busy-job", phase="RUNNING", allocation=busy_alloc)
            train_case = {
                "pool": "a5-share",
                "kind": "train",
                "resources": {"nodes": 8, "devices_per_node": 8},
            }
            claimed = router.claim(train_case)
            self.assertIsNotNone(claimed)
            lease, assigned = claimed
            self.addCleanup(lease.close)
            self.assertEqual(
                [g["host_id"] for g in assigned["allocation"]], expected_upper
            )
            validate_allocation(train_case, pools, assigned["allocation"])

    def test_dual_group_host_budget_waiter_coverage_and_coordinator_drain(self):
        # 16 dual-group hosts (0..7 + 8..15), max_jobs_per_host=1: occupying H0 [0..7]
        # must also exclude H0 [8..15], and waiter registration must cover all non-draining hosts.
        nodes = [
            {
                "host_id": f"10.200.1.{10 + i}:22",
                "node_ip": f"10.200.1.{10 + i}",
                "ssh": f"a3-{i:02d}",
                "device_ids": list(range(16)),
                "allocation_groups": [
                    {"devices": list(range(8)), "verified": True},
                    {"devices": list(range(8, 16)), "verified": True},
                ],
            }
            for i in range(16)
        ]
        pools = {
            "a3-open": {
                "owner": "blue",
                "enabled": True,
                "max_jobs_per_host": 1,
                "nodes": nodes,
                "verified_multinode_allocations": [],
            }
        }
        case = {
            "pool": "a3-open",
            "kind": "train",
            "resources": {"nodes": 8, "devices_per_node": 8},
        }
        busy = busy_resources_for_pool(
            pools["a3-open"],
            [[{"host_id": "10.200.1.10:22", "devices": list(range(8))}]],
        )
        self.assertIn(("10.200.1.10:22", 15), busy)
        picked = candidates(case, pools, exclude_resources=busy, limit=1)
        self.assertEqual(
            [g["host_id"] for g in picked[0]],
            [f"10.200.1.{10 + i}:22" for i in range(1, 9)],
        )

        # Waiter union covers all 15 non-draining hosts (even though 2^8=256 > limit=32).
        draining = {("10.200.1.10:22", d) for d in range(16)}
        wait_keys = eligible_resource_keys(case, pools, exclude_resources=draining)
        self.assertEqual(
            {h for h, _ in wait_keys}, {f"10.200.1.{10 + i}:22" for i in range(1, 16)}
        )

        # Router.claim respects coordinator draining + registers full waiter when all busy.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config/workers.json").write_text('{"blue":{"enabled":true}}')
            (root / "config/pools.json").write_text(json.dumps(pools))
            router = Router(root, "blue", MagicMock(), "bot")
            self.addCleanup(router.close)
            coord = MagicMock(spec=PhysicalResourceCoordinator)
            coord.all_draining_resources.return_value = draining
            coord.all_active_leases.return_value = [
                {
                    "lease_id": "l1",
                    "task_key": "k1",
                    "allocation": [
                        {"host_id": f"10.200.1.{10 + i}:22", "devices": list(range(8))}
                        for i in range(1, 10)
                    ],
                }
            ]
            coord.acquire.side_effect = ResourceBusy("RESOURCE_LEASED")
            router._coordinator_active = True
            router.coordinator = coord
            self.assertIsNone(router.claim(case, key="prod-wait-1"))
            coord.register_production_waiter.assert_called_once()
            registered = set(
                coord.register_production_waiter.call_args.kwargs["resources"]
            )
            self.assertEqual(registered, wait_keys)

    def test_broker_skips_leased_hosts_on_16_node_open_pool(self):
        from ci_core.test_broker import TestBrokerServer

        devices = list(range(8))
        nodes = [
            {
                "host_id": f"10.200.2.{10 + i}:22",
                "node_ip": f"10.200.2.{10 + i}",
                "ssh": f"a5-{i:02d}",
                "device_ids": devices,
                "allocation_groups": [{"devices": devices, "verified": True}],
                "environments": {"env-a": {"container_id": "a" * 64}},
            }
            for i in range(16)
        ]
        pools = {
            "a5-share": {
                "owner": "blue",
                "enabled": True,
                "nodes": nodes,
                "verified_multinode_allocations": [],
            }
        }
        coord = MagicMock(spec=PhysicalResourceCoordinator)
        coord.all_active_leases.return_value = [
            {
                "lease_id": "busy-0-7",
                "task_key": "other",
                "allocation": [
                    {"host_id": f"10.200.2.{10 + i}:22", "devices": devices}
                    for i in range(8)
                ],
            }
        ]
        coord.all_draining_resources.return_value = set()
        seen_allocs = []

        def fake_acquire(allocation, **_kwargs):
            seen_allocs.append([g["host_id"] for g in allocation])
            raise ResourceBusy("STOP_AFTER_FIRST")

        coord.acquire.side_effect = fake_acquire
        broker = TestBrokerServer.__new__(TestBrokerServer)
        broker.pools = pools
        broker.coordinator = coord
        broker.worker_id = "blue-test-id100a1"
        broker.zone = "blue"
        broker.quarantine_enabled = False
        broker._cancel_lock = MagicMock()
        broker._cancel_events = {}
        broker._alloc_lock = MagicMock()
        broker._terminal_allocations = {}
        broker._matches_scope = MagicMock(return_value=True)
        broker._resolve_verified_env = MagicMock(return_value={})
        broker.client_for = MagicMock()
        res = broker._handle_request_run(
            {
                "key": "k-broker",
                "run": {"id": 1, "_ci_provider": "github", "_ci_repo": "o/r"},
                "item": {
                    "worker": "blue-test-id100a1",
                    "target_pool": "a5-share",
                    "kind": "train",
                    "test_id": "t1",
                    "case_id": "c1",
                    "docker": "env-a",
                    "resources": {"nodes": 8, "devices_per_node": 8},
                    "execution_timeout_seconds": 60,
                },
                "digest": "d1",
            }
        )
        self.assertTrue(res["retry_busy"])
        # First candidate acquired must skip leased 0..7 and immediately hit 8..15!
        self.assertEqual(
            seen_allocs,
            [[f"10.200.2.{10 + i}:22" for i in range(8, 16)]],
        )
