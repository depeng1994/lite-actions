"""System tests for node scheduling mode gating and draining transition probe."""

import copy
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from ci_core import config as ci_config
from ci_core import idle_probe, pools_sync, scheduler

HOST_A = "123.60.114.238:10281"
DEVICES = [0, 1, 2, 3, 4, 5, 6, 7]


def _pools(mode: str) -> dict:
    return {
        "a5_cluster": {
            "owner": "blue",
            "enabled": True,
            "type": "ascend-a5",
            "process_indexing": "card",
            "scheduling_mode": "qrun",
            "nodes": [
                {
                    "host_id": HOST_A,
                    "ssh": "a5-281",
                    "host_ssh": "a5-281",
                    "node_ip": "10.200.0.51",
                    "network_interface": "bond0",
                    "occupancy_policy": "wait",
                    "machine_fingerprint": "a" * 64,
                    "scheduling_mode": mode,
                    "device_ids": DEVICES,
                    "allocation_groups": [{"devices": DEVICES, "verified": True}],
                }
            ],
            "verified_multinode_allocations": [],
        }
    }


class SchedulingModeDrainingST(unittest.TestCase):
    def test_only_lite_actions_mode_is_schedulable_and_qrun_skips_idle_probe(self):
        case = {"pool": "a5_cluster", "resources": {"nodes": 1, "devices_per_node": 8}}
        for mode, expected_candidates, expected_probed in (
            ("qrun", 0, False),
            ("draining_to_la", 0, True),
            ("lite-actions", 1, True),
            ("draining_to_qrun", 0, True),
            ("manual", 0, False),
            ("draining_to_manual", 0, True),
        ):
            with self.subTest(mode=mode):
                pools = _pools(mode)
                self.assertEqual(
                    len(scheduler.candidates(case, pools)), expected_candidates
                )
                probed = []
                idle_probe.observe(
                    "blue",
                    pools,
                    {},
                    execute=lambda *a, **kw: probed.append(a),
                )
                self.assertEqual(bool(probed), expected_probed)

    def test_a5_paired_pools_config_and_observe_only_validation(self):
        root = Path(__file__).resolve().parents[1]
        workers, pools = ci_config.load(root, "blue")
        self.assertNotIn("a5_400g_blue", pools)
        self.assertIn("a5-share-blue", pools)
        self.assertIn("a5-private-blue", pools)
        self.assertEqual(pools["a5-share-blue"]["scheduling_mode"], "lite-actions")
        self.assertTrue(pools["a5-private-blue"]["observe_only"])
        self.assertEqual(pools["a5-private-blue"]["scheduling_mode"], "qrun")
        for node in pools["a5-share-blue"]["nodes"]:
            self.assertRegex(node.get("machine_fingerprint", ""), r"^[0-9a-f]{64}$")
            self.assertTrue(
                any(g.get("verified") is True for g in node["allocation_groups"])
            )

        # Observe-only nodes allow draining_to_la (pending migration) but reject lite-actions directly.
        ok = copy.deepcopy(pools)
        ok["a5-private-blue"]["nodes"][0]["scheduling_mode"] = "draining_to_la"
        ci_config.validate_pools(ok, workers)

        bad = copy.deepcopy(pools)
        bad["a5-private-blue"]["nodes"][0]["scheduling_mode"] = "lite-actions"
        with self.assertRaises(ValueError):
            ci_config.validate_pools(bad, workers)

    def test_entering_lite_actions_triggers_preflight_probe_once(self):
        old_pools = _pools("draining_to_la")
        new_pools = copy.deepcopy(old_pools)
        new_pools["a5_cluster"]["nodes"][0]["scheduling_mode"] = "lite-actions"
        raw = json.dumps(new_pools, ensure_ascii=False, separators=(",", ":"))
        sha = hashlib.sha256(raw.encode()).hexdigest()
        envelope = {
            "revision": 2,
            "sha256": sha,
            "config": new_pools,
            "config_json": raw,
        }
        cmd = {"revision": 2, "sha256": sha}
        with patch("scripts.preflight.probe_machine") as probe:
            pools_sync.verify(
                "blue", {"blue": {"enabled": True}}, old_pools, envelope, cmd
            )
        self.assertEqual(probe.call_count, 1)
