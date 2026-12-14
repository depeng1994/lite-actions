"""End-to-end failure-mode STs for stage_root localization, disk watermark, and runtime_env."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from ci_core import executor, ssh_runner
from ci_core.router import Router, task_key
from tests.scenarios import Service, definition, write_workspace
from tests.test_node_occupancy import EMPTY

CID = "a" * 64


class StageRootAndRuntimeEnvST(unittest.TestCase):
    def test_low_stage_disk_prunes_cache_protects_active_run_and_defers_via_router(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            stage_root = Path(tmp) / "stage_runs"
            stage_root.mkdir(parents=True)

            now = time.time()
            old_ts = now - 5 * 86400
            stale_cache_ts = now - 2 * 3600

            expired_dir = stage_root / "expired_run"
            (expired_dir / "node0").mkdir(parents=True)
            (expired_dir / "node0" / "run.log").write_text("done\n")
            (expired_dir / "node0" / "exit_code.txt").write_text("0\n")
            for p in (
                expired_dir / "node0" / "run.log",
                expired_dir / "node0" / "exit_code.txt",
                expired_dir / "node0",
                expired_dir,
            ):
                os.utime(p, (old_ts, old_ts))

            active_dir = stage_root / "active_run"
            (active_dir / "node0").mkdir(parents=True)
            (active_dir / "node0" / "job.intent").write_text("active-marker")
            (active_dir / "node0" / "run.log").write_text("step 999 running\n")
            os.utime(active_dir / "node0" / "job.intent", (old_ts, old_ts))
            os.utime(active_dir / "node0" / "run.log", (now, now))
            os.utime(active_dir / "node0", (old_ts, old_ts))
            os.utime(active_dir, (old_ts, old_ts))

            cache_dir = stage_root / ".archive-cache"
            cache_dir.mkdir()
            expired_cache = cache_dir / "expired.tar.gz"
            stale_cache = cache_dir / "stale.tar.gz"
            inflight_cache = cache_dir / "inflight.tar.gz"
            for f in (expired_cache, stale_cache, inflight_cache):
                f.write_bytes(b"archive-payload")
            os.utime(expired_cache, (old_ts, old_ts))
            os.utime(stale_cache, (stale_cache_ts, stale_cache_ts))
            os.utime(inflight_cache, (now, now))

            write_workspace(root)
            actual_free_gb = int(shutil.disk_usage(stage_root).free // (1024**3))
            watermark_gb = actual_free_gb + 50
            pools_path = root / "config/pools.json"
            pools = json.loads(pools_path.read_text())
            node0 = pools["pool_blue"]["nodes"][0]
            node0["allocation_groups"] = [{"devices": [0, 1], "verified": True}]
            pools["pool_blue"]["nodes"] = [node0]
            pools["pool_blue"]["verified_multinode_allocations"] = []
            pools["pool_blue"]["stage_root"] = str(stage_root)
            pools["pool_blue"]["stage_min_free_gb"] = watermark_gb
            pools["pool_blue"]["stage_retention_days"] = 3
            pools_path.write_text(json.dumps(pools))

            service = Service([definition("smoke", kind="npu_smoke")], root)
            disk_check_calls = []

            def fake_transport(host, cmd, timeout=45, check=True, stdin=None):
                if "python3 -c " in cmd and str(stage_root) in cmd:
                    disk_check_calls.append(cmd)
                    return subprocess.run(
                        cmd, shell=True, text=True, capture_output=True, check=check
                    )
                if "npu-smi info" in cmd:
                    return subprocess.CompletedProcess(
                        ["ssh"], 0, stdout=EMPTY, stderr=""
                    )
                raise AssertionError(f"unexpected transport: {host} {cmd}")

            with (
                patch.dict(
                    os.environ,
                    {
                        "LITE_ACTIONS_ALLOWED_ACTORS": "maintainer",
                        "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(Path(tmp) / "leases"),
                        "LITE_ACTIONS_STATE_DIR": "",
                    },
                    clear=False,
                ),
                service.connected(),
                patch(
                    "ci_core.config.execution_node",
                    side_effect=lambda node, _env, **_: {
                        **node,
                        "ssh": f"{node['ssh']}/{CID}",
                    },
                ),
                patch("ci_core.transport.run", side_effect=fake_transport),
                patch("ci_core.executor.broadcast_job", return_value=[]),
                patch.object(ssh_runner, "model_archive", return_value=service.archive),
                patch(
                    "ci_core.router.verify_definition",
                    return_value={"env_vars": {"ASCEND_SET_ENV_PATH": "/fixture/cann"}},
                ),
                ExitStack() as stack,
            ):
                router = Router(root, "blue", service, "reporter")
                stack.callback(router.close)
                router.receive([service.runs[20]])
                key = task_key(service.runs[20], service.plans[20]["cases"][0])
                router.pump()
                for future, _, _ in list(router.active.values()):
                    deferral = future.result(10)
                router.pump()
                record = router.state.read()[key]

            self.assertEqual(len(disk_check_calls), 1)
            self.assertIsInstance(deferral, dict)
            self.assertGreater(deferral["until"], time.time())
            self.assertEqual(record["phase"], "QUEUED")
            self.assertEqual(record["allocation"], [])
            self.assertFalse(record.get("report"))
            self.assertFalse(expired_dir.exists())
            self.assertFalse(expired_cache.exists())
            self.assertFalse(stale_cache.exists())
            self.assertTrue((active_dir / "node0" / "run.log").is_file())
            self.assertTrue(inflight_cache.is_file())

    def test_runtime_env_injection_and_log_locator_mismatch_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            stage_root = Path(tmp) / "local_stage"
            stage_root.mkdir(parents=True)
            write_workspace(root)

            pools_path = root / "config/pools.json"
            pools = json.loads(pools_path.read_text())
            pools["pool_blue"]["stage_root"] = str(stage_root)
            pools["pool_blue"]["runtime_env"] = {
                "ASCEND_CACHE_PATH": "/local_cache/ascend",
                "TMPDIR": "<run_dir>/tmp",
            }
            pools_path.write_text(json.dumps(pools))

            service = Service([definition("smoke", kind="npu_smoke")], root)
            run = {
                **service.runs[20],
                "_ci_test_id": "smoke",
                "_ci_zone": "blue",
                "_ci_worker_address": "192.0.2.99",
            }
            case = {
                "enabled": True,
                "pool": "pool_blue",
                "kind": "npu_smoke",
                "docker": "training",
                "resources": {"nodes": 1, "devices_per_node": 2},
                "allocation": [{"host_id": "192.0.2.10:22", "devices": [0, 1]}],
                "port_slot": 0,
                "master_port": 16000,
                "hccl_if_base_port": 20000,
                "hccl_host_port_range": "24000-24063",
                "hccl_npu_port_range": "28000-28063",
                "timeout_seconds": 600,
                "execution_timeout_seconds": 90,
                "verified_env": {"ASCEND_SET_ENV_PATH": "/fixture/cann"},
                "pools_snapshot": pools,
            }
            container_ssh = f"192.0.2.10:22/{CID}"
            launched_commands: list[str] = []

            def fake_transport(host, cmd, timeout=45, check=True, stdin=None):
                if "npu-smi info" in cmd:
                    return subprocess.CompletedProcess(
                        ["ssh"], 0, stdout=EMPTY, stderr=""
                    )
                if "LITE_CI_JOB_ID=" in cmd and "python3 -c" in cmd:
                    launched_commands.append(cmd)
                    return subprocess.CompletedProcess(
                        ["ssh"], 0, stdout="NODE_EXIT: 0\n", stderr=""
                    )
                return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")

            def fake_stage(node, base, archive, sha, test_case=None, **_kwargs):
                dest = f"{base}/node{node['position']}"
                Path(dest).mkdir(parents=True, exist_ok=True)
                (Path(dest) / "run.log").write_text("smoke ok\n", encoding="utf-8")
                return dest

            def in_process_dispatcher(command, stdout=None, **kwargs):
                if "ci_core.ssh_runner" in command:
                    with (
                        patch.object(sys, "argv", ["ssh_runner", *command[4:]]),
                        patch.object(ssh_runner, "ROOT", root),
                        redirect_stdout(stdout),
                    ):
                        rc = ssh_runner.main()
                    stdout.flush()
                    return Mock(returncode=rc, poll=Mock(return_value=rc))
                proc = Mock(returncode=0)
                proc.poll.return_value = 0
                proc.communicate.return_value = (b"smoke ok\n", b"")
                proc.__enter__ = Mock(return_value=proc)
                proc.__exit__ = Mock(return_value=False)
                return proc

            with (
                patch(
                    "ci_core.config.execution_node",
                    side_effect=lambda node, _env, **_: {
                        **node,
                        "ssh": container_ssh,
                    },
                ),
                patch("ci_core.transport.run", side_effect=fake_transport),
                patch("ci_core.executor.broadcast_job", return_value=[]),
                patch(
                    "ci_core.executor.subprocess.Popen",
                    side_effect=in_process_dispatcher,
                ),
                patch.object(ssh_runner, "model_archive", return_value=service.archive),
                patch.object(ssh_runner, "stage", side_effect=fake_stage),
                patch.object(ssh_runner, "cancel"),
                patch.object(ssh_runner, "owned_processes_gone"),
                patch.object(ssh_runner.signal, "signal"),
            ):
                ok_result = executor.execute(case, run, root=root)

            self.assertEqual(ok_result.exit_code, 0)
            self.assertEqual(len(launched_commands), 1)
            expected_dest = f"{stage_root}/{executor.remote_task_name(run)}/node0"
            self.assertIn("ASCEND_CACHE_PATH=/local_cache/ascend", launched_commands[0])
            self.assertIn(f"TMPDIR={expected_dest}/tmp", launched_commands[0])
            self.assertIn("ASCEND_RT_VISIBLE_DEVICES=0,1", launched_commands[0])
            self.assertEqual(
                ok_result.locator,
                {"host": "192.0.2.10:22", "path": f"{expected_dest}/run.log"},
            )
            self.assertEqual(ok_result.diagnostic, (b"smoke ok\n", False))

            # Mismatched RESULT_LOG pointing outside configured stage_root is rejected end-to-end.
            forged_path = (
                f"/mnt/share/ci_tests/{executor.remote_task_name(run)}/node0/run.log"
            )

            def forged_dispatcher(command, stdout, **kwargs):
                stdout.write(
                    f"RESULT_HOST: {container_ssh}\n"
                    f"RESULT_LOG: {forged_path}\n"
                    "CASE_RESULT smoke PASS 0\n"
                )
                stdout.flush()
                return Mock(returncode=0, poll=Mock(return_value=0))

            with (
                patch(
                    "ci_core.config.execution_node",
                    side_effect=lambda node, _env, **_: {
                        **node,
                        "ssh": container_ssh,
                    },
                ),
                patch("ci_core.transport.run", side_effect=fake_transport),
                patch("ci_core.executor.broadcast_job", return_value=[]),
                patch(
                    "ci_core.executor.subprocess.Popen",
                    side_effect=forged_dispatcher,
                ),
                patch.object(ssh_runner, "cancel"),
                patch.object(ssh_runner, "owned_processes_gone"),
            ):
                mismatch_result = executor.execute(case, run, root=root)

            self.assertEqual(mismatch_result.exit_code, 125)
            self.assertTrue(
                any(
                    "Log collection failed: ValueError" in line
                    for line in mismatch_result.tail
                )
            )
            self.assertEqual(
                mismatch_result.locator,
                {"host": "192.0.2.99", "path": str(mismatch_result.log)},
            )
            self.assertIsNone(mismatch_result.diagnostic)


if __name__ == "__main__":
    unittest.main()
