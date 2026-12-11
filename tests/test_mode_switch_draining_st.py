"""System tests for node scheduling mode switching and draining isolation."""

import copy
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from ci_core import idle_probe, pools_sync, scheduler
from ci_core.router import Router

HOST_A = "123.60.114.238:10281"
HOST_B = "123.60.114.238:10282"
FP_A = "a" * 64
FP_B = "b" * 64
DEVICES = [0, 1, 2, 3, 4, 5, 6, 7]


def _mode_switch_pools(*, fp_a=FP_A):
    node_a = {
        "host_id": HOST_A,
        "ssh": "a5-281",
        "host_ssh": "a5-281",
        "node_ip": "10.200.0.51",
        "network_interface": "bond0",
        "occupancy_policy": "wait",
        "device_ids": DEVICES,
        "allocation_groups": [{"devices": DEVICES, "verified": True}],
    }
    if fp_a is not None:
        node_a["machine_fingerprint"] = fp_a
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
                node_a,
                {
                    "host_id": HOST_B,
                    "ssh": "a5-282",
                    "host_ssh": "a5-282",
                    "node_ip": "10.200.0.55",
                    "network_interface": "bond0",
                    "occupancy_policy": "wait",
                    "machine_fingerprint": FP_B,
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

            # HOST_A starts in qrun mode (inherited from pool qrun_only=True):
            # only HOST_B is schedulable, and health probing never SSHes into HOST_A.
            self.assertEqual(
                scheduler.candidates(self._case(1), router.pools),
                [[{"host_id": HOST_B, "devices": DEVICES}]],
            )
            self.assertEqual(scheduler.candidates(self._case(2), router.pools), [])
            probed_hosts = []
            idle_probe.observe_health(
                "blue",
                router.pools,
                {},
                execute=lambda target, *_a, **_kw: probed_hosts.append(target),
            )
            self.assertEqual(probed_hosts, ["a5-282"])

            def apply_pools(next_pools, rev):
                cmd = _sync_command(next_pools, rev)
                self.assertFalse(router.sync_pools(cmd))
                router.config_verification.result(3)
                self.assertTrue(router.sync_pools(cmd))

            # Entering draining_to_la still blocks Lite Actions admission on HOST_A without SSH probes.
            draining_la = copy.deepcopy(initial)
            draining_la["a5_cluster"]["nodes"][0]["scheduling_mode"] = "draining_to_la"
            with patch(
                "scripts.preflight.probe_machine",
                side_effect=AssertionError(
                    "unexpected ssh probe during draining_to_la"
                ),
            ):
                apply_pools(draining_la, 1)
            self.assertEqual(
                scheduler.candidates(self._case(1), router.pools),
                [[{"host_id": HOST_B, "devices": DEVICES}]],
            )
            self.assertEqual(scheduler.candidates(self._case(2), router.pools), [])

            # Completing transition to lite-actions triggers preflight and unlocks single-node and 2-node scheduling.
            active_la = copy.deepcopy(draining_la)
            active_la["a5_cluster"]["nodes"][0]["scheduling_mode"] = "lite-actions"
            active_la["a5_cluster"]["nodes"][0]["qrun_only"] = False
            with patch("scripts.preflight.probe_machine") as probe_machine:
                apply_pools(active_la, 2)
            self.assertEqual(probe_machine.call_count, 1)
            self.assertEqual(probe_machine.call_args.args[0]["host_id"], HOST_A)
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

    def test_first_time_transition_to_lite_actions_isolates_missing_fingerprint_or_failed_probe(
        self,
    ):
        workers = {"blue": {"enabled": True}}

        # Missing machine_fingerprint on draining_to_la -> lite-actions must isolate the node.
        draining_no_fp = _mode_switch_pools(fp_a=None)
        draining_no_fp["a5_cluster"]["nodes"][0]["scheduling_mode"] = "draining_to_la"
        la_no_fp = copy.deepcopy(draining_no_fp)
        la_no_fp["a5_cluster"]["nodes"][0]["scheduling_mode"] = "lite-actions"
        la_no_fp["a5_cluster"]["nodes"][0]["qrun_only"] = False
        cmd_no_fp = _sync_command(la_no_fp, 1)
        with patch("scripts.preflight.probe_machine") as probe_machine:
            verified = pools_sync.verify(
                "blue",
                workers,
                draining_no_fp,
                cmd_no_fp["config"],
                cmd_no_fp["payload"],
            )
        probe_machine.assert_not_called()
        self.assertEqual(
            verified["unavailable_nodes"],
            [{"host_id": HOST_A, "reason": "MACHINE_FINGERPRINT_REQUIRED"}],
        )
        node_a = verified["pools"]["a5_cluster"]["nodes"][0]
        self.assertTrue(node_a.get("probe_unavailable"))
        self.assertTrue(node_a.get("paused"))
        self.assertEqual(
            scheduler.candidates(self._case(1), verified["pools"]),
            [[{"host_id": HOST_B, "devices": DEVICES}]],
        )

        # Unreachable SSH during first-time draining_to_la -> lite-actions must isolate the node.
        draining_with_fp = _mode_switch_pools(fp_a=FP_A)
        draining_with_fp["a5_cluster"]["nodes"][0]["scheduling_mode"] = "draining_to_la"
        la_with_fp = copy.deepcopy(draining_with_fp)
        la_with_fp["a5_cluster"]["nodes"][0]["scheduling_mode"] = "lite-actions"
        la_with_fp["a5_cluster"]["nodes"][0]["qrun_only"] = False
        cmd_fail = _sync_command(la_with_fp, 2)
        with patch(
            "scripts.preflight.probe_machine",
            side_effect=RuntimeError("ssh unreachable"),
        ) as probe_fail:
            failed = pools_sync.verify(
                "blue",
                workers,
                draining_with_fp,
                cmd_fail["config"],
                cmd_fail["payload"],
            )
        self.assertEqual(probe_fail.call_count, 1)
        self.assertEqual(
            failed["unavailable_nodes"],
            [{"host_id": HOST_A, "reason": "ssh unreachable"}],
        )
        self.assertEqual(
            scheduler.candidates(self._case(1), failed["pools"]),
            [[{"host_id": HOST_B, "devices": DEVICES}]],
        )


if __name__ == "__main__":
    unittest.main()
