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

    def test_a5_share_blue_pool_config_initial_cutover(self):
        root = Path(__file__).resolve().parents[1]
        _, pools = ci_config.load(root, "blue")
        self.assertNotIn("a5_400g_blue", pools)
        self.assertIn("a5-share-blue", pools)
        pool = pools["a5-share-blue"]
        self.assertEqual(pool["scheduling_mode"], "lite-actions")
        modes = {
            node["ssh"]: ci_config.node_scheduling_mode(pool, node)
            for node in pool["nodes"]
        }
        self.assertEqual(len(modes), 16)
        self.assertEqual(
            {ssh for ssh, m in modes.items() if m == "lite-actions"},
            {"a5-280", "a5-283"},
        )
        self.assertEqual(
            len([ssh for ssh, m in modes.items() if m == "qrun"]),
            14,
        )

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
