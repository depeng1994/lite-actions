"""System tests for node scheduling mode switching and draining isolation."""

import copy
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from ci_core import config, idle_probe, pools_sync, scheduler
from ci_core.router import Router

ROOT = Path(__file__).resolve().parents[1]
HOST_A = "123.60.114.238:10281"
HOST_B = "123.60.114.238:10282"
DEVICES = [0, 1, 2, 3, 4, 5, 6, 7]


def _mode_switch_pools():
    return {
        "a5_cluster": {
            "owner": "blue",
            "enabled": True,
            "type": "ascend-a5",
            "process_indexing": "card",
            "qrun_only": True,
            "qrun_policy": {
                "day_timeout_min": 30,
                "night_timeout_min": 120,
                "night_start_hour": 22,
                "night_end_hour": 8,
            },
            "nodes": [
                {
                    "host_id": HOST_A,
                    "ssh": "a5-281",
                    "host_ssh": "a5-281",
                    "node_ip": "10.200.0.51",
                    "network_interface": "bond0",
                    "occupancy_policy": "wait",
                    "device_ids": DEVICES,
                    "allocation_groups": [{"devices": DEVICES, "verified": True}],
                },
                {
                    "host_id": HOST_B,
                    "ssh": "a5-282",
                    "host_ssh": "a5-282",
                    "node_ip": "10.200.0.55",
                    "network_interface": "bond0",
                    "occupancy_policy": "wait",
                    "scheduling_mode": "lite-actions",
                    "qrun_only": False,
                    "device_ids": DEVICES,
                    "allocation_groups": [{"devices": DEVICES, "verified": True}],
                },
            ],
            "verified_multinode_allocations": [
                [
                    {"host_id": HOST_A, "devices": DEVICES},
                    {"host_id": HOST_B, "devices": DEVICES},
                ]
            ],
        }
    }


def _sync_command(pools, revision):
    raw = json.dumps(pools, ensure_ascii=False, separators=(",", ":"))
    sha = hashlib.sha256(raw.encode()).hexdigest()
    return {
        "cmd_id": f"cmd-{revision}",
        "cmd_type": "SYNC_CONFIG",
        "payload": {"revision": revision, "sha256": sha},
        "config": {
            "revision": revision,
            "sha256": sha,
            "config": pools,
            "config_json": raw,
        },
    }


class SchedulingModeDrainingST(unittest.TestCase):
    def _case(self, nodes=1):
        return {
            "pool": "a5_cluster",
            "resources": {"nodes": nodes, "devices_per_node": 8},
        }

    def test_non_lite_actions_modes_block_new_scheduling_but_preserve_inflight_leases(
        self,
    ):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config").mkdir()
            initial = _mode_switch_pools()
            (root / "config/workers.json").write_text('{"blue":{"enabled":true}}')
            (root / "config/pools.json").write_text(json.dumps(initial))
            router = Router(root, "blue", MagicMock(), "bot")
            router.control = MagicMock(wake=threading.Event())
            self.addCleanup(router.close)

            # HOST_A starts in qrun mode (inherited from pool qrun_only=True); only HOST_B is schedulable.
            self.assertEqual(
                pools_sync.node_runtime_policy(
                    initial["a5_cluster"], initial["a5_cluster"]["nodes"][0]
                )["mode"],
                "qrun",
            )
            self.assertEqual(
                scheduler.candidates(self._case(1), router.pools),
                [[{"host_id": HOST_B, "devices": DEVICES}]],
            )
            self.assertEqual(scheduler.candidates(self._case(2), router.pools), [])

            def apply_pools(next_pools, rev):
                cmd = _sync_command(next_pools, rev)
                self.assertFalse(router.sync_pools(cmd))
                router.config_verification.result(3)
                self.assertTrue(router.sync_pools(cmd))

            # Entering draining_to_la still blocks Lite Actions admission on HOST_A.
            draining_la = copy.deepcopy(initial)
            draining_la["a5_cluster"]["nodes"][0]["scheduling_mode"] = "draining_to_la"
            apply_pools(draining_la, 1)
            self.assertEqual(
                pools_sync.node_runtime_policy(
                    router.pools["a5_cluster"], router.pools["a5_cluster"]["nodes"][0]
                )["mode"],
                "draining_to_la",
            )
            self.assertEqual(
                scheduler.candidates(self._case(1), router.pools),
                [[{"host_id": HOST_B, "devices": DEVICES}]],
            )
            self.assertEqual(scheduler.candidates(self._case(2), router.pools), [])

            # Completing transition to lite-actions unlocks both single-node and 2-node scheduling.
            active_la = copy.deepcopy(draining_la)
            active_la["a5_cluster"]["nodes"][0]["scheduling_mode"] = "lite-actions"
            active_la["a5_cluster"]["nodes"][0]["qrun_only"] = False
            apply_pools(active_la, 2)
            two_node_alloc = scheduler.candidates(self._case(2), router.pools)[0]
            self.assertEqual(len(two_node_alloc), 2)
            router.state.update(
                "inflight-job", phase="RUNNING", allocation=two_node_alloc
            )

            # Switching HOST_A to draining_to_qrun applies immediately without killing the running lease,
            # stops admitting new tasks on HOST_A, and keeps in-flight allocation validation passing.
            draining_qrun = copy.deepcopy(active_la)
            draining_qrun["a5_cluster"]["nodes"][0]["scheduling_mode"] = (
                "draining_to_qrun"
            )
            apply_pools(draining_qrun, 3)
            self.assertEqual(router.pools_revision, 3)
            self.assertEqual(
                scheduler.candidates(self._case(1), router.pools),
                [[{"host_id": HOST_B, "devices": DEVICES}]],
            )
            self.assertEqual(scheduler.candidates(self._case(2), router.pools), [])
            scheduler.validate_allocation(
                self._case(2), router.pools, two_node_alloc, include_paused=True
            )

    def test_repo_pools_config_validates_a5_400g_pool_and_skips_qrun_probes(self):
        workers, pools = config.load(ROOT, "blue")
        self.assertIn("a5_400g_blue", pools)
        pool = pools["a5_400g_blue"]
        self.assertEqual(pool["owner"], "blue")
        self.assertFalse(pool["enabled"])
        self.assertTrue(pool["qrun_only"])
        self.assertEqual(pool["process_indexing"], "card")
        self.assertEqual(pool["stage_root"], "/var/lib/lite-actions/runs")
        self.assertEqual(pool["stage_min_free_gb"], 50)
        self.assertEqual(pool["stage_retention_days"], 3)
        self.assertEqual(
            pool["runtime_env"]["ASCEND_CACHE_PATH"], "/local_cache/ascend"
        )
        self.assertEqual(len(pool["nodes"]), 16)
        self.assertEqual(
            [n["node_ip"] for n in pool["nodes"]],
            [f"10.200.0.{7 + 4 * idx}" for idx in range(1, 17)],
        )
        self.assertEqual(
            [n["assets_group"] for n in pool["nodes"]],
            ["209"] * 8 + ["211"] * 8,
        )
        self.assertTrue(all(n["network_interface"] == "bond0" for n in pool["nodes"]))
        self.assertTrue(all(n["occupancy_policy"] == "wait" for n in pool["nodes"]))

        # Scheduler never schedules on disabled/qrun pool.
        self.assertEqual(
            scheduler.candidates(
                {
                    "pool": "a5_400g_blue",
                    "resources": {"nodes": 1, "devices_per_node": 8},
                },
                pools,
            ),
            [],
        )

        # Hot-reload verification and health probing skip qrun-mode nodes without SSH.
        cmd = _sync_command({"a5_400g_blue": pool}, 1)
        with (
            patch(
                "scripts.preflight.probe_machine", side_effect=AssertionError("no ssh")
            ),
            patch("scripts.preflight.probe_node", side_effect=AssertionError("no ssh")),
        ):
            verified = pools_sync.verify(
                "blue", workers, {}, cmd["config"], cmd["payload"]
            )
        self.assertNotIn("unavailable_nodes", verified)

        _, _, health = idle_probe.observe_health(
            "blue",
            {"a5_400g_blue": pool},
            {},
            execute=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no ssh")),
        )
        self.assertEqual(health, {})

        # Invalid scheduling modes or leaving qrun on observe_only pools are rejected.
        bad = copy.deepcopy(pools)
        bad["a5_400g_blue"]["nodes"][0]["scheduling_mode"] = "invalid_mode"
        with self.assertRaisesRegex(ValueError, "scheduling_mode"):
            config.validate_pools(bad, workers)

        bad_obs = copy.deepcopy(pools)
        bad_obs["a5-private-blue"]["nodes"][0]["scheduling_mode"] = "draining_to_la"
        with self.assertRaisesRegex(ValueError, "observe_only"):
            config.validate_pools(bad_obs, workers)


if __name__ == "__main__":
    unittest.main()
