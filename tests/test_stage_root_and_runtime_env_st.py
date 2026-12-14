"""Unit/ST checks for stage_root disk watermark and pool runtime_env injection."""

from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from ci_core import ssh_runner


class StageRootAndRuntimeEnvST(unittest.TestCase):
    def test_check_stage_disk_raises_when_free_bytes_below_watermark(self) -> None:
        low_bytes = 10 * 1024**3
        ok_bytes = 80 * 1024**3
        with patch(
            "ci_core.ssh_runner.ssh",
            return_value=subprocess.CompletedProcess(
                ["ssh"], 0, stdout=f"{low_bytes}\n", stderr=""
            ),
        ):
            with self.assertRaises(ssh_runner.StageDiskLow):
                ssh_runner.check_stage_disk(
                    "a5-281", "/var/lib/lite-actions/runs", 50, 3
                )

        with patch(
            "ci_core.ssh_runner.ssh",
            return_value=subprocess.CompletedProcess(
                ["ssh"], 0, stdout=f"{ok_bytes}\n", stderr=""
            ),
        ):
            ssh_runner.check_stage_disk("a5-281", "/var/lib/lite-actions/runs", 50, 3)

    def test_remote_command_injects_pool_runtime_env(self) -> None:
        node = {
            "host_id": "192.0.2.10:22",
            "ssh": "a5-281",
            "node_ip": "10.200.0.51",
            "devices": [0, 1],
            "position": 0,
        }
        runner = {
            "kind": "train",
            "env_vars": {
                "ASCEND_SET_ENV_PATH": "/usr/local/Ascend/ascend-toolkit/set_env.sh",
                "USER_FLAG": "1",
            },
            "runtime_env": {
                "ASCEND_CACHE_PATH": "/local_cache/ascend",
                "HF_HOME": "/local_cache/hf",
            },
        }
        cmd = ssh_runner.remote_command(
            node,
            [node],
            runner,
            "/var/lib/lite-actions/runs/r1/node0",
            "job-1",
            60,
            "smoke",
        )
        self.assertIn("ASCEND_CACHE_PATH=/local_cache/ascend", cmd)
        self.assertIn("HF_HOME=/local_cache/hf", cmd)
        self.assertIn("USER_FLAG=1", cmd)
