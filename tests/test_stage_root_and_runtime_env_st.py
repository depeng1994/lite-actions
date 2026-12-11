"""End-to-end failure-mode STs for stage_root localization, disk watermark, and runtime_env."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ci_core import config, executor, logs, pools_sync, ssh_runner
from ci_core.egress_policy import Deferred

CID = "a" * 64
IMG = "sha256:" + "b" * 64
FP = "c" * 64


def _envelope(pools: dict, revision: int) -> tuple[dict, dict]:
    raw = json.dumps(pools, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return (
        {
            "revision": revision,
            "sha256": digest,
            "config": pools,
            "config_json": raw,
        },
        {"revision": revision, "sha256": digest},
    )


class StageRootAndRuntimeEnvST(unittest.TestCase):
    def test_st_unmounted_stage_root_pauses_node_and_recovers_after_mount(self) -> None:
        workers = {"blue": {"enabled": True}}
        base_node = {
            "host_id": "192.0.2.51:22",
            "ssh": "192.0.2.51",
            "host_ssh": "192.0.2.51",
            "node_ip": "10.200.0.51",
            "network_interface": "bond0",
            "device_ids": [0, 1, 2, 3, 4, 5, 6, 7],
            "allocation_groups": [{"devices": [0, 1, 2, 3, 4, 5, 6, 7], "verified": True}],
            "machine_fingerprint": FP,
            "environments": {
                "env_a5": {
                    "container_id": CID,
                    "image_id": IMG,
                    "image_ref": "registry.internal:5000/a5:v1",
                }
            },
        }
        old_pools = {
            "a5_pool": {
                "type": "ascend-a5",
                "owner": "blue",
                "enabled": True,
                "process_indexing": "card",
                "stage_root": "/mnt/share/ci_tests",
                "nodes": [dict(base_node)],
            }
        }
        new_pools = {
            "a5_pool": {
                "type": "ascend-a5",
                "owner": "blue",
                "enabled": True,
                "process_indexing": "card",
                "stage_root": "/var/lib/lite-actions/runs",
                "nodes": [dict(base_node)],
            }
        }
        mounts_state = [[{"Destination": "/mnt", "RW": True}]]

        def fake_transport(host, cmd, timeout=45, check=True, stdin=None):
            if "/etc/machine-id" in cmd:
                return subprocess.CompletedProcess(["ssh"], 0, stdout=FP + "\n", stderr="")
            if cmd.startswith("docker inspect "):
                payload = {
                    "Name": "/a5-ci",
                    "Id": CID,
                    "Image": IMG,
                    "ImageRef": "registry.internal:5000/a5:v1",
                    "Mounts": mounts_state[0],
                    "State": {"Running": True, "Status": "running"},
                }
                return subprocess.CompletedProcess(
                    ["ssh"], 0, stdout=json.dumps(payload), stderr=""
                )
            if cmd.startswith("docker image inspect "):
                return subprocess.CompletedProcess(["ssh"], 0, stdout=IMG + "\n", stderr="")
            if cmd == "id -u":
                return subprocess.CompletedProcess(["ssh"], 0, stdout="0\n", stderr="")
            if "test -w" in cmd:
                return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")
            raise AssertionError(f"unexpected ssh: {host} {cmd}")

        env1, cmd1 = _envelope(new_pools, 1)
        with (
            patch("ci_core.transport.run", side_effect=fake_transport),
            patch("ci_core.config.run", side_effect=fake_transport),
            patch("scripts.preflight.run", side_effect=fake_transport),
        ):
            doc1 = pools_sync.verify("blue", workers, old_pools, env1, cmd1)

        node1 = doc1["pools"]["a5_pool"]["nodes"][0]
        self.assertTrue(node1.get("paused"))
        self.assertTrue(node1.get("probe_unavailable"))
        self.assertIn("STAGE_ROOT_NOT_MOUNTED", node1.get("probe_reason", ""))
        self.assertEqual(doc1["unavailable_nodes"][0]["host_id"], "192.0.2.51:22")

        # Mounting /var/lib/lite-actions/runs RW and re-probing restores the node.
        mounts_state[0] = [
            {"Destination": "/mnt", "RW": True},
            {"Destination": "/var/lib/lite-actions/runs", "RW": True},
        ]
        reprobed_pools = {
            "a5_pool": {
                **new_pools["a5_pool"],
                "nodes": [
                    {
                        **base_node,
                        "stage_root": "/var/lib/lite-actions/runs",
                    }
                ],
            }
        }
        env2, cmd2 = _envelope(reprobed_pools, 2)
        with (
            patch("ci_core.transport.run", side_effect=fake_transport),
            patch("ci_core.config.run", side_effect=fake_transport),
            patch("scripts.preflight.run", side_effect=fake_transport),
        ):
            doc2 = pools_sync.verify("blue", workers, doc1["pools"], env2, cmd2)

        node2 = doc2["pools"]["a5_pool"]["nodes"][0]
        self.assertFalse(node2.get("paused", False))
        self.assertFalse(node2.get("probe_unavailable", False))
        self.assertNotIn("unavailable_nodes", doc2)

    def test_st_low_stage_disk_prunes_then_defers_and_recovers(self) -> None:
        free_bytes = [5 * 1024**3]  # 5 GiB < 20 GiB watermark
        prune_called = []

        def fake_ssh(host, cmd, *, timeout=90, check=True):
            if "df -PB1" in cmd:
                return subprocess.CompletedProcess(
                    ["ssh"], 0, stdout=f"{free_bytes[0]}\n", stderr=""
                )
            if "find " in cmd and "-mtime +" in cmd:
                prune_called.append(cmd)
                return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")
            raise AssertionError(f"unexpected ssh: {cmd}")

        with patch("ci_core.ssh_runner.ssh", side_effect=fake_ssh):
            with self.assertRaises(Deferred) as ctx:
                ssh_runner.check_stage_disk(
                    "a5-281", "/var/lib/lite-actions/runs", min_free_gb=20, retention_days=3
                )
        self.assertIn("STAGE_DISK_LOW", str(ctx.exception))
        self.assertEqual(len(prune_called), 1)
        self.assertIn("-mtime +3", prune_called[0])

        # Once disk space is freed above watermark, check passes without pruning.
        free_bytes[0] = 50 * 1024**3
        with patch("ci_core.ssh_runner.ssh", side_effect=fake_ssh):
            ssh_runner.check_stage_disk(
                "a5-281", "/var/lib/lite-actions/runs", min_free_gb=20, retention_days=3
            )
        self.assertEqual(len(prune_called), 1)

    def test_st_stage_root_log_guard_and_runtime_env_injection(self) -> None:
        self.assertEqual(config.DEFAULT_STAGE_ROOT, "/var/lib/lite-actions/runs")
        self.assertTrue(
            logs.safe_log_path("/var/lib/lite-actions/runs").fullmatch(
                "/var/lib/lite-actions/runs/run_1/node0/run.log"
            )
        )
        self.assertIsNone(
            logs.safe_log_path("/var/lib/lite-actions/runs").fullmatch(
                "/mnt/share/ci_tests/run_1/node0/run.log"
            )
        )
        self.assertTrue(
            logs.safe_log_path("/mnt/share/ci_tests").fullmatch(
                "/mnt/share/ci_tests/run_1/node0/run.log"
            )
        )

        # runtime_env expands <run_dir> and never overrides dispatcher-owned vars.
        node = {
            "host_id": "192.0.2.51:22",
            "ssh": "a5-281",
            "node_ip": "10.200.0.51",
            "network_interface": "bond0",
            "devices": [0, 1, 2, 3, 4, 5, 6, 7],
            "position": 0,
        }
        runner = {
            "kind": "npu_smoke",
            "env_vars": {"ASCEND_SET_ENV_PATH": "/usr/local/Ascend/set_env.sh"},
            "runtime_env": {
                "ASCEND_CACHE_PATH": "/local_cache/ascend",
                "TMPDIR": "<run_dir>/tmp",
            },
        }
        cmd = ssh_runner.remote_command(
            node,
            [node],
            runner,
            "/var/lib/lite-actions/runs/task1/node0",
            "stamp1",
            600,
            "smoke_case",
        )
        self.assertIn("ASCEND_CACHE_PATH=/local_cache/ascend", cmd)
        self.assertIn("TMPDIR=/var/lib/lite-actions/runs/task1/node0/tmp", cmd)
        self.assertIn("ASCEND_RT_VISIBLE_DEVICES=0,1,2,3,4,5,6,7", cmd)

        # Pool validation rejects reserved runtime_env overrides.
        bad_pools = {
            "p1": {
                "owner": "blue",
                "runtime_env": {"ASCEND_RT_VISIBLE_DEVICES": "0"},
                "nodes": [],
            }
        }
        with self.assertRaises(ValueError):
            config.validate_pools(bad_pools, {"blue": {"enabled": True}})


if __name__ == "__main__":
    unittest.main()
