"""End-to-end failure-mode STs for stage_root localization, disk watermark, and runtime_env."""

from __future__ import annotations

import copy
import hashlib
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
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ci_core import config, executor, logs, pools_sync, ssh_runner
from ci_core.egress_policy import Deferred
from ci_core.router import Router, task_key
from ci_core.ssh_runner import StageDiskLow
from tests.scenarios import Service, definition, write_workspace
from tests.test_node_occupancy import EMPTY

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
    def test_st_unmounted_stage_root_pauses_on_upgrade_and_guards_runtime_execution(
        self,
    ) -> None:
        workers = {"blue": {"enabled": True}}
        base_node = {
            "host_id": "192.0.2.51:22",
            "ssh": "192.0.2.51",
            "host_ssh": "192.0.2.51",
            "node_ip": "10.200.0.51",
            "network_interface": "bond0",
            "device_ids": [0, 1, 2, 3, 4, 5, 6, 7],
            "allocation_groups": [
                {"devices": [0, 1, 2, 3, 4, 5, 6, 7], "verified": True}
            ],
            "machine_fingerprint": FP,
            "environments": {
                "env_a5": {
                    "container_id": CID,
                    "image_id": IMG,
                    "image_ref": "registry.internal:5000/a5:v1",
                }
            },
        }
        # Path traversal / root-collapsing stage_root values are rejected before any probe.
        for bad_root in (
            "/",
            "//",
            "/.",
            "/./",
            "/var/./runs",
            "/var/../etc",
            "/var//runs",
            "//var/runs",
            "/var/runs//",
            "/var/runs\n",
        ):
            bad_pools = {
                "a5_pool": {
                    "type": "ascend-a5",
                    "owner": "blue",
                    "enabled": True,
                    "process_indexing": "card",
                    "stage_root": bad_root,
                    "nodes": [copy.deepcopy(base_node)],
                }
            }
            env_bad, cmd_bad = _envelope(bad_pools, 1)
            with self.subTest(bad_root=bad_root):
                with self.assertRaises(ValueError):
                    pools_sync.verify("blue", workers, {}, env_bad, cmd_bad)

        # Upgrade scenario: both old_pools (pre-upgrade) and new_pools omit stage_root,
        # so both resolve to DEFAULT_STAGE_ROOT; verify() must still probe the mount.
        old_pools = {
            "a5_pool": {
                "type": "ascend-a5",
                "owner": "blue",
                "enabled": True,
                "process_indexing": "card",
                "nodes": [copy.deepcopy(base_node)],
            }
        }
        new_pools = copy.deepcopy(old_pools)
        mounts_state = [[{"Destination": "/mnt", "RW": True}]]
        probe_calls = []

        def fake_transport(host, cmd, timeout=45, check=True, stdin=None):
            probe_calls.append((host, cmd))
            if "/etc/machine-id" in cmd:
                return subprocess.CompletedProcess(
                    ["ssh"], 0, stdout=FP + "\n", stderr=""
                )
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
                return subprocess.CompletedProcess(
                    ["ssh"], 0, stdout=IMG + "\n", stderr=""
                )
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
        self.assertNotIn("probe_stage_root", node1)
        self.assertEqual(doc1["unavailable_nodes"][0]["host_id"], "192.0.2.51:22")

        # Mounting /var/lib/lite-actions/runs RW and re-syncing the SAME config recovers
        # the node without requiring a dummy stage_root edit.
        mounts_state[0] = [
            {"Destination": "/mnt", "RW": True},
            {"Destination": "/var/lib/lite-actions/runs", "RW": True},
        ]
        env2, cmd2 = _envelope(copy.deepcopy(new_pools), 2)
        with (
            patch("ci_core.transport.run", side_effect=fake_transport),
            patch("ci_core.config.run", side_effect=fake_transport),
            patch("scripts.preflight.run", side_effect=fake_transport),
        ):
            doc2 = pools_sync.verify("blue", workers, doc1["pools"], env2, cmd2)

        node2 = doc2["pools"]["a5_pool"]["nodes"][0]
        self.assertFalse(node2.get("paused", False))
        self.assertFalse(node2.get("probe_unavailable", False))
        self.assertEqual(node2.get("probe_stage_root"), config.DEFAULT_STAGE_ROOT)
        self.assertNotIn("unavailable_nodes", doc2)

        # A subsequent unrelated change (pausing a group) must NOT re-probe over SSH.
        probe_calls.clear()
        unrelated = copy.deepcopy(new_pools)
        unrelated["a5_pool"]["nodes"][0]["allocation_groups"][0]["paused"] = True
        env3, cmd3 = _envelope(unrelated, 3)
        with (
            patch("ci_core.transport.run", side_effect=fake_transport),
            patch("ci_core.config.run", side_effect=fake_transport),
            patch("scripts.preflight.run", side_effect=fake_transport),
        ):
            doc3 = pools_sync.verify("blue", workers, doc2["pools"], env3, cmd3)
        self.assertEqual(probe_calls, [])
        self.assertEqual(
            doc3["pools"]["a5_pool"]["nodes"][0].get("probe_stage_root"),
            config.DEFAULT_STAGE_ROOT,
        )

        # Runtime safety: executor.execute() verifies _has_rw_mount via execution_node()
        # before check_stage_disk (mkdir/df) or launching any subprocess.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_workspace(root)
            pools_path = root / "config/pools.json"
            pools = json.loads(pools_path.read_text())
            pools["pool_blue"]["stage_min_free_gb"] = 20
            pools_path.write_text(json.dumps(pools))
            service = Service([definition("smoke", kind="npu_smoke")], root)
            run = {**service.runs[20], "_ci_test_id": "smoke"}
            case = {
                "enabled": True,
                "pool": "pool_blue",
                "kind": "npu_smoke",
                "docker": "training",
                "resources": {"nodes": 1, "devices_per_node": 2},
                "allocation": [{"host_id": "192.0.2.10:22", "devices": [0, 1]}],
                "execution_timeout_seconds": 90,
                "verified_env": {"ASCEND_SET_ENV_PATH": "/fixture/cann"},
            }
            mounts_state[0] = [{"Destination": "/mnt", "RW": True}]
            df_called = []

            def runtime_transport(host, cmd, timeout=45, check=True, stdin=None):
                if "df -PB1" in cmd:
                    df_called.append(cmd)
                return fake_transport(host, cmd, timeout=timeout, check=check)

            with (
                patch("ci_core.config.run", side_effect=runtime_transport),
                patch("ci_core.transport.run", side_effect=runtime_transport),
                patch("ci_core.executor.broadcast_job", return_value=[]),
                patch("ci_core.executor.subprocess.Popen") as popen_mock,
            ):
                result = executor.execute(case, run, root=root)
            self.assertEqual(result.exit_code, 125)
            self.assertEqual(df_called, [])
            popen_mock.assert_not_called()
            self.assertIn("STAGE_ROOT_NOT_MOUNTED", result.log.read_text())

    def test_st_low_stage_disk_prunes_cache_protects_active_run_and_defers_via_router(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            stage_root = Path(tmp) / "stage_runs"
            stage_root.mkdir(parents=True)

            # Populate stage_root with an expired run, an active long-running job whose
            # parent dir is old but run.log is fresh, and .archive-cache entries.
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
            # Pick a watermark strictly above the test filesystem's actual free space so
            # both df -PB1 and shutil.disk_usage() trigger .archive-cache eviction.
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
            simulated_free = [5 * 1024**3]
            prune_invocations = []

            def fake_transport(host, cmd, timeout=45, check=True, stdin=None):
                if "df -PB1" in cmd:
                    return subprocess.CompletedProcess(
                        ["ssh"], 0, stdout=f"{simulated_free[0]}\n", stderr=""
                    )
                if "python3 -c " in cmd and str(stage_root) in cmd:
                    prune_invocations.append(cmd)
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
            ):
                # Direct check confirms StageDiskLow is distinct from egress_policy.Deferred.
                with self.assertRaises(StageDiskLow) as exc_ctx:
                    ssh_runner.check_stage_disk(
                        "192.0.2.10:22/" + CID,
                        str(stage_root),
                        min_free_gb=watermark_gb,
                        retention_days=3,
                    )
                self.assertNotIsInstance(exc_ctx.exception, Deferred)
                self.assertIn("STAGE_DISK_LOW", str(exc_ctx.exception))

                # End-to-end Router.pump() -> Router.work() defers and requeues without failing.
                with ExitStack() as stack:
                    router = Router(root, "blue", service, "reporter")
                    stack.callback(router.close)
                    router.receive([service.runs[20]])
                    key = task_key(service.runs[20], service.plans[20]["cases"][0])
                    router.pump()
                    for future, _, _ in list(router.active.values()):
                        deferral = future.result(10)
                    router.pump()
                    record = router.state.read()[key]

            self.assertIsInstance(deferral, dict)
            self.assertGreater(deferral["until"], time.time())
            self.assertEqual(record["phase"], "QUEUED")
            self.assertEqual(record["allocation"], [])
            self.assertFalse(record.get("report"))
            self.assertGreaterEqual(len(prune_invocations), 1)
            # Expired run and stale/expired archive cache entries were reclaimed.
            self.assertFalse(expired_dir.exists())
            self.assertFalse(expired_cache.exists())
            self.assertFalse(stale_cache.exists())
            # Active run (fresh run.log despite old parent dir) and in-flight cache survived.
            self.assertTrue((active_dir / "node0" / "run.log").is_file())
            self.assertTrue(inflight_cache.is_file())

            # Once disk space recovers above watermark, check_stage_disk passes without pruning.
            before_count = len(prune_invocations)
            simulated_free[0] = (watermark_gb + 10) * 1024**3
            with patch("ci_core.transport.run", side_effect=fake_transport):
                ssh_runner.check_stage_disk(
                    "192.0.2.10:22/" + CID,
                    str(stage_root),
                    min_free_gb=watermark_gb,
                    retention_days=3,
                )
            self.assertEqual(len(prune_invocations), before_count)

    def test_st_runtime_env_injection_and_log_locator_mismatch_end_to_end(self) -> None:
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

            # Pool validation must still reject reserved runtime_env overrides.
            bad_pools = copy.deepcopy(pools)
            bad_pools["pool_blue"]["runtime_env"]["ASCEND_RT_VISIBLE_DEVICES"] = "0"
            with self.assertRaises(ValueError):
                config.validate_pools(bad_pools, {"blue": {"enabled": True}})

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

            def fake_stage(node, base, archive, sha, test_case=None):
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

            def fake_log_runner(argv, **kwargs):
                return SimpleNamespace(returncode=0, stdout=b"smoke ok\n", stderr=b"")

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

            # Forged / mismatched RESULT_LOG outside configured stage_root must fail
            # end-to-end with LOG_LOCATOR_MISMATCH and never trust the forged locator.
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

            # Backward compatibility: omitting stage_root accepts both DEFAULT_STAGE_ROOT
            # and legacy /mnt/share/ci_tests, while explicit stage_root enforces exact root.
            self.assertEqual(
                logs.remote_excerpt(
                    container_ssh,
                    forged_path,
                    approved_hosts={container_ssh},
                    runner=fake_log_runner,
                ),
                "smoke ok\n",
            )
            self.assertEqual(
                logs.blue_remote(
                    container_ssh,
                    forged_path,
                    {container_ssh},
                    runner=fake_log_runner,
                ),
                (b"smoke ok\n", False),
            )
            with self.assertRaises(ValueError):
                logs.remote_excerpt(
                    container_ssh,
                    forged_path,
                    approved_hosts={container_ssh},
                    runner=fake_log_runner,
                    stage_root=config.DEFAULT_STAGE_ROOT,
                )
            with self.assertRaises(ValueError):
                logs.blue_remote(
                    container_ssh,
                    forged_path,
                    {container_ssh},
                    runner=fake_log_runner,
                    stage_root=config.DEFAULT_STAGE_ROOT,
                )


if __name__ == "__main__":
    unittest.main()
