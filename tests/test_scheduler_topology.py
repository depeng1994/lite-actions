"""Scheduler contracts for independently configured communication addresses."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from ci_core.router import Router, eligible_topologies
from ci_core.scheduler import candidates, validate_allocation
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
        # Omitting verified_multinode_allocations behaves identically.
        del pools["share"]["verified_multinode_allocations"]
        self.assertEqual(candidates(case, pools), got)

    def test_open_multinode_skips_busy_hosts_at_16_node_scale(self):
        devices = list(range(8))
        nodes = [
            {
                "host_id": f"a5-{i:02d}",
                "node_ip": f"10.200.0.{10 + i}",
                "device_ids": devices,
                "allocation_groups": [{"devices": devices, "verified": True}],
            }
            for i in range(16)
        ]
        pools = {"a5-share": {"nodes": nodes}}
        case = {"pool": "a5-share", "resources": {"nodes": 8, "devices_per_node": 8}}
        busy = {(f"a5-{i:02d}", d) for i in range(8) for d in devices}
        picked = candidates(case, pools, exclude_resources=busy, limit=1)
        self.assertEqual(len(picked), 1)
        self.assertEqual(
            [g["host_id"] for g in picked[0]], [f"a5-{i:02d}" for i in range(8, 16)]
        )
        validate_allocation(case, pools, picked[0])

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
                "environments": {"env-a": {"container_id": "a" * 64}} if i >= 8 else {},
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
        # Only nodes 8..15 have "cli" capability and "env-a"; nodes 0..7 do not.
        cli_case = {
            "pool": "a5-share",
            "kind": "cli",
            "resources": {"nodes": 8, "devices_per_node": 8},
        }
        got = eligible_topologies(cli_case, pools, limit=1)
        self.assertEqual(
            [g["host_id"] for g in got[0]],
            [f"10.200.0.{10 + i}:22" for i in range(8, 16)],
        )
        with self.assertRaisesRegex(ValueError, "NO_CAPABLE_TOPOLOGY"):
            eligible_topologies(
                {**cli_case, "resources": {"nodes": 9, "devices_per_node": 8}}, pools
            )
        with self.assertRaisesRegex(ValueError, "CONTAINER_BINDING_MISSING"):
            eligible_topologies(
                {**cli_case, "docker": "missing-env"},
                pools,
            )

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
                [g["host_id"] for g in assigned["allocation"]],
                [f"10.200.0.{10 + i}:22" for i in range(8, 16)],
            )
