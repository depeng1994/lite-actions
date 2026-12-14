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
        workers, pools = ci_config.load(root, "blue")
        self.assertNotIn("a5_400g_blue", pools)
        self.assertIn("a5-share-blue", pools)
        self.assertIn("a5-private-blue", pools)

        share_pool = pools["a5-share-blue"]
        self.assertEqual(share_pool["scheduling_mode"], "lite-actions")
        share_modes = {
            node["ssh"]: ci_config.node_scheduling_mode(share_pool, node)
            for node in share_pool["nodes"]
        }
        self.assertEqual(
            share_modes, {"a5-280": "lite-actions", "a5-283": "lite-actions"}
        )

        priv_pool = pools["a5-private-blue"]
        self.assertTrue(priv_pool["observe_only"])
        self.assertEqual(priv_pool["scheduling_mode"], "qrun")
        priv_sshs = {node["ssh"] for node in priv_pool["nodes"]}
        expected_14 = {f"a5-{n}" for n in range(271, 287) if n not in (280, 283)}
        self.assertTrue(expected_14.issubset(priv_sshs))
        for node in priv_pool["nodes"]:
            if node["ssh"] in expected_14:
                self.assertEqual(
                    ci_config.node_scheduling_mode(priv_pool, node), "qrun"
                )

        # Observe-only nodes allow draining_to_la/manual/draining_to_manual but reject lite-actions directly.
        for ok_mode in ("qrun", "draining_to_la", "manual", "draining_to_manual"):
            candidate = copy.deepcopy(pools)
            candidate["a5-private-blue"]["nodes"][0]["scheduling_mode"] = ok_mode
            ci_config.validate_pools(candidate, workers)
        for bad_mode in ("lite-actions", "draining_to_qrun"):
            bad = copy.deepcopy(pools)
            bad["a5-private-blue"]["nodes"][0]["scheduling_mode"] = bad_mode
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
