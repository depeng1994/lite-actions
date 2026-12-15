"""CPU checks for cancellation and external occupancy through the real executor."""

import os
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ci_core.executor import execute
from ci_core.resources import reserve
from ci_core.router import Router, task_key
from tests.scenarios import Service, definition, write_workspace


class ExecutorSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        write_workspace(self.root)
        self.service = Service([definition("smoke", kind="npu_smoke")], self.root)
        self.cancel = threading.Event()
        self.run = {
            **self.service.runs[20],
            "_ci_test_id": "smoke",
            "_ci_cancel_event": self.cancel,
        }
        self.case = {
            "enabled": True,
            "pool": "pool_blue",
            "kind": "npu_smoke",
            "docker": "training",
            "resources": {"nodes": 1, "devices_per_node": 2},
            "allocation": [{"host_id": "192.0.2.10:22", "devices": [0, 1]}],
            "execution_timeout_seconds": 90,
            "verified_env": {"ASCEND_SET_ENV_PATH": "/cann"},
        }

    def boundaries(self, *, stub_preflight=True):
        stack = ExitStack()
        mocks = SimpleNamespace()
        if stub_preflight:
            stack.enter_context(patch("ci_core.executor.remote_preflight"))
        mocks.broadcast = stack.enter_context(
            patch("ci_core.executor.broadcast_job", return_value=[])
        )
        mocks.launch = stack.enter_context(patch("ci_core.executor.subprocess.Popen"))
        mocks.owned = stack.enter_context(
            patch("ci_core.ssh_runner.owned_processes_gone")
        )
        mocks.revoke = stack.enter_context(
            patch("ci_core.ssh_runner.revoke_remote_lease", return_value={"fixture"})
        )
        mocks.cancel = stack.enter_context(patch("ci_core.ssh_runner.cancel"))
        stack.enter_context(
            patch(
                "ci_core.ssh_runner.allocations",
                return_value=[{"position": 0, "ssh": "fixture", "host_id": "fixture"}],
            )
        )
        stack.enter_context(
            patch("ci_core.config.execution_node", return_value={"ssh": "fixture"})
        )
        stack.enter_context(
            patch(
                "ci_core.executor.metadata",
                return_value={"host": "fixture", "path": "/log"},
            )
        )
        stack.enter_context(
            patch("ci_core.executor.select_remote", return_value=["fixture PASS"])
        )
        stack.enter_context(patch("ci_core.executor.time.sleep"))
        return stack, mocks

    def test_stopped_bound_container_starts_before_case_launch(self):
        import json

        from ci_core.config import execution_node
        from tests.test_node_occupancy import EMPTY

        container = "a" * 64
        expected_image = "sha256:" + "b" * 64
        wrong_image = "sha256:" + "c" * 64
        for initial, actual_image, tag_image, start_result, error in (
            (False, expected_image, expected_image, "running", None),
            (True, expected_image, expected_image, "running", None),
            (False, wrong_image, expected_image, "running", "CONTAINER_IMAGE_MISMATCH"),
            (False, expected_image, wrong_image, "running", "IMAGE_TAG_CHANGED"),
            (False, expected_image, expected_image, "error", "CONTAINER_START_FAILED"),
            (
                False,
                expected_image,
                expected_image,
                "exited",
                "CONTAINER_NOT_RUNNING_AFTER_START",
            ),
        ):
            with self.subTest(
                running=initial,
                image_matches=actual_image == expected_image,
                tag_matches=tag_image == expected_image,
                start_result=start_result,
            ):
                running = initial
                calls = []

                def config_run(host, command, **kwargs):
                    nonlocal running
                    if command.startswith("docker inspect "):
                        calls.append("inspect")
                        return SimpleNamespace(
                            stdout=json.dumps(
                                {
                                    "Name": "/fixture-ci",
                                    "Id": container,
                                    "Image": actual_image,
                                    "State": {
                                        "Running": running,
                                        "Status": "running" if running else "exited",
                                    },
                                }
                            )
                        )
                    if command.startswith("docker image inspect "):
                        calls.append("tag")
                        return SimpleNamespace(stdout=tag_image)
                    if command == "docker start " + container:
                        calls.append("start")
                        if start_result == "error":
                            raise RuntimeError("SSH operation failed: exit=1")
                        running = start_result == "running"
                        return SimpleNamespace(stdout=container)
                    if command.startswith("python3 -c "):
                        self.assertTrue(running)
                        calls.append("exec")
                        return SimpleNamespace(returncode=0, stdout="")
                    raise AssertionError(command)

                def occupancy(host, command, **kwargs):
                    self.assertTrue(running)
                    calls.append("occupancy")
                    return SimpleNamespace(returncode=0, stdout=EMPTY)

                def launch(*args, **kwargs):
                    self.assertTrue(running)
                    calls.append("launch")
                    kwargs["stdout"].write("CASE_RESULT smoke PASS 0\n")
                    return Mock(poll=Mock(return_value=0), returncode=0)

                stack, mocks = self.boundaries(stub_preflight=False)
                with stack:
                    stack.enter_context(
                        patch("ci_core.config.execution_node", wraps=execution_node)
                    )
                    stack.enter_context(
                        patch("ci_core.config.run", side_effect=config_run)
                    )
                    stack.enter_context(
                        patch("ci_core.transport.run", side_effect=occupancy)
                    )
                    mocks.launch.side_effect = launch
                    result = execute(self.case, self.run, root=self.root)
                log = result.log.read_text()
                if error is None:
                    self.assertEqual(result.exit_code, 0)
                    self.assertTrue(result.release_verified)
                    self.assertEqual(calls.count("start"), int(not initial))
                    self.assertLess(calls.index("occupancy"), calls.index("launch"))
                    self.assertIn("CONTAINER_READY", log)
                    if not initial:
                        self.assertLess(calls.index("start"), calls.index("occupancy"))
                        self.assertIn("CONTAINER_START host=", log)
                        self.assertIn("CONTAINER_START_OK host=", log)
                    else:
                        self.assertNotIn("CONTAINER_START host=", log)
                else:
                    self.assertEqual(result.exit_code, 125)
                    mocks.launch.assert_not_called()
                    self.assertNotIn("occupancy", calls)
                    self.assertEqual(
                        calls.count("start"),
                        int(
                            actual_image == expected_image
                            and tag_image == expected_image
                        ),
                    )
                    self.assertIn("192.0.2.10:22", log)
                    self.assertIn("/fixture-ci", log)
                    self.assertIn("status=exited", log)
                    self.assertIn(error, log)

    def test_bound_container_needs_the_directories_of_the_platform(self):
        import json
        import subprocess
        import sys

        from ci_core.config import (
            DEFAULT_STAGE_ROOT,
            LEASE_ROOT,
            WRITABLE_CHECK,
            execution_node,
        )
        from tests.test_node_occupancy import EMPTY

        with tempfile.TemporaryDirectory() as folder:
            # A directory that does not exist yet is writable through its nearest existing ancestor;
            # a path without any existing ancestor ends the search instead of turning forever.
            for paths, code, reported in (
                ((folder, folder + "/not/created/yet"), 0, ""),
                ((folder, "/dev/null/under-a-file"), 3, "/dev/null"),
                (("relative/leases",), 3, ""),
            ):
                with self.subTest(paths=paths):
                    probe = subprocess.run(
                        [sys.executable, "-c", WRITABLE_CHECK, *paths],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(probe.returncode, code)
                    self.assertEqual(probe.stdout.strip(), reported)
        container = "a" * 64
        image = "sha256:" + "b" * 64
        # A lost SSH connection is tried again; a directory that cannot be used and a failing
        # interpreter of the container are told apart.
        for exits, error in (
            ([0], None),
            ([255, 0], None),
            ([3], "CONTAINER_DIRECTORIES_NOT_WRITABLE"),
            ([127], "CONTAINER_EXEC_CHECK_FAILED"),
        ):
            with self.subTest(probe_exits=exits):
                calls = []

                def config_run(host, command, **kwargs):
                    if command.startswith("docker inspect "):
                        return SimpleNamespace(
                            stdout=json.dumps(
                                {
                                    "Name": "/fixture-ci",
                                    "Id": container,
                                    "Image": image,
                                    "State": {"Running": True, "Status": "running"},
                                }
                            )
                        )
                    if command.startswith("docker image inspect "):
                        return SimpleNamespace(stdout=image)
                    if command.startswith("python3 -c "):
                        calls.append("exec")
                        # A pool without a stage root has its cases below the default one.
                        self.assertTrue(
                            command.endswith(f" {DEFAULT_STAGE_ROOT} {LEASE_ROOT}")
                        )
                        code = exits[min(calls.count("exec"), len(exits)) - 1]
                        return SimpleNamespace(
                            returncode=code, stdout="/mnt" if code == 3 else ""
                        )
                    raise AssertionError(command)

                def launch(*args, **kwargs):
                    calls.append("launch")
                    kwargs["stdout"].write("CASE_RESULT smoke PASS 0\n")
                    return Mock(poll=Mock(return_value=0), returncode=0)

                def occupancy(host, command, **kwargs):
                    return SimpleNamespace(returncode=0, stdout=EMPTY)

                stack, mocks = self.boundaries(stub_preflight=False)
                with stack:
                    stack.enter_context(
                        patch("ci_core.config.execution_node", wraps=execution_node)
                    )
                    stack.enter_context(
                        patch("ci_core.config.run", side_effect=config_run)
                    )
                    stack.enter_context(
                        patch("ci_core.transport.run", side_effect=occupancy)
                    )
                    stack.enter_context(patch("time.sleep"))
                    mocks.launch.side_effect = launch
                    result = execute(self.case, self.run, root=self.root)
                log = result.log.read_text()
                self.assertIn("exec", calls)
                if error is None:
                    self.assertEqual(result.exit_code, 0)
                    self.assertIn("launch", calls)
                    self.assertGreaterEqual(calls.count("exec"), len(exits))
                else:
                    self.assertEqual(result.exit_code, 125)
                    self.assertIn(error, log)
                    mocks.launch.assert_not_called()
                    if exits == [3]:
                        self.assertIn("path=/mnt", log)

    def test_stage_root_of_the_pool_is_the_directory_the_probe_checks(self):
        import json

        from ci_core.config import execution_node
        from tests.test_node_occupancy import EMPTY

        # A pool that does not keep its cases below the default names its own stage root.
        path = self.root / "config" / "pools.json"
        pools = json.loads(path.read_text())
        for pool in pools.values():
            pool["stage_root"] = "/var/lib/lite-actions/other"
        path.write_text(json.dumps(pools))
        container = "a" * 64
        image = "sha256:" + "b" * 64
        probes = []

        def config_run(host, command, **kwargs):
            if command.startswith("docker inspect "):
                return SimpleNamespace(
                    stdout=json.dumps(
                        {
                            "Name": "/fixture-ci",
                            "Id": container,
                            "Image": image,
                            "State": {"Running": True, "Status": "running"},
                        }
                    )
                )
            if command.startswith("docker image inspect "):
                return SimpleNamespace(stdout=image)
            if command.startswith("python3 -c "):
                probes.append(command)
                return SimpleNamespace(returncode=0, stdout="")
            raise AssertionError(command)

        def launch(*args, **kwargs):
            kwargs["stdout"].write("CASE_RESULT smoke PASS 0\n")
            return Mock(poll=Mock(return_value=0), returncode=0)

        stack, mocks = self.boundaries(stub_preflight=False)
        with stack:
            stack.enter_context(
                patch("ci_core.config.execution_node", wraps=execution_node)
            )
            stack.enter_context(patch("ci_core.config.run", side_effect=config_run))
            stack.enter_context(
                patch(
                    "ci_core.transport.run",
                    side_effect=lambda host, command, **kwargs: SimpleNamespace(
                        returncode=0, stdout=EMPTY
                    ),
                )
            )
            mocks.launch.side_effect = launch
            result = execute(self.case, self.run, root=self.root)
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(probes)
        for command in probes:
            self.assertTrue(
                command.endswith("/var/lib/lite-actions/other /run/lite-actions-leases")
            )

    def test_relative_lease_directory_is_refused_before_the_container_is_asked(self):
        import json

        from ci_core.config import execution_node

        node = {
            "host_id": "node-154",
            "ssh": "node-154",
            "environments": {
                "training": {
                    "container_id": "a" * 64,
                    "image_id": "sha256:" + "b" * 64,
                    "image_ref": "fixture:tag",
                }
            },
        }

        def transport(host, command, **kwargs):
            if command.startswith("docker inspect "):
                return SimpleNamespace(
                    stdout=json.dumps(
                        {
                            "Name": "/fixture-ci",
                            "Id": "a" * 64,
                            "Image": "sha256:" + "b" * 64,
                            "State": {"Running": True, "Status": "running"},
                        }
                    )
                )
            if command.startswith("docker image inspect "):
                return SimpleNamespace(stdout="sha256:" + "b" * 64)
            raise AssertionError(f"unexpected command: {command}")

        with (
            patch.dict(
                os.environ, {"LITE_ACTIONS_REMOTE_LEASE_DIR": "relative/leases"}
            ),
            patch("ci_core.config.run", side_effect=transport) as probes,
            self.assertRaisesRegex(ValueError, "unsafe remote lease directory"),
        ):
            execution_node(node, "training")
        self.assertEqual(probes.call_count, 2)

    def test_stopped_container_is_not_started_by_read_only_resolution(self):
        import json

        from ci_core.config import execution_node

        node = {
            "host_id": "node-154",
            "ssh": "node-154",
            "environments": {
                "training": {
                    "container_id": "a" * 64,
                    "image_id": "sha256:" + "b" * 64,
                    "image_ref": "fixture:tag",
                }
            },
        }

        def transport(host, command, **kwargs):
            if command.startswith("docker inspect "):
                return SimpleNamespace(
                    stdout=json.dumps(
                        {
                            "Name": "/fixture-ci",
                            "Id": "a" * 64,
                            "Image": "sha256:" + "b" * 64,
                            "State": {"Running": False, "Status": "exited"},
                        }
                    )
                )
            if command.startswith("docker image inspect "):
                return SimpleNamespace(stdout="sha256:" + "b" * 64)
            raise AssertionError(f"unexpected mutation: {command}")

        with patch("ci_core.config.run", side_effect=transport):
            with self.assertRaisesRegex(
                ValueError,
                r"CONTAINER_NOT_RUNNING.*node-154.*fixture-ci.*status=exited",
            ):
                execution_node(node, "training")

    def test_cancel_during_preparation_never_starts_child(self):
        for stage in ("before", "broadcast"):
            with self.subTest(stage=stage):
                self.cancel.clear()
                stack, mocks = self.boundaries()
                with stack:
                    if stage == "before":
                        self.cancel.set()
                    else:

                        def broadcast(case, pools, run, phase, **kwargs):
                            if phase == "begin":
                                self.cancel.set()
                            return []

                        mocks.broadcast.side_effect = broadcast
                    result = execute(self.case, self.run, root=self.root)
                self.assertEqual(result.exit_code, 130)
                self.assertTrue(result.release_verified)
                mocks.launch.assert_not_called()
                mocks.owned.assert_not_called()
                if stage == "broadcast":
                    self.assertEqual(mocks.broadcast.call_args.kwargs["released"], True)

    def test_cancel_at_exit_never_reports_success_and_cleanup_remains_required(self):
        for cleanup_verified in (True, False):
            with self.subTest(cleanup_verified=cleanup_verified):
                self.cancel.clear()
                stack, mocks = self.boundaries()
                with stack:
                    child = Mock(returncode=0)
                    child.poll.side_effect = lambda: (self.cancel.set(), 0)[1]
                    mocks.launch.return_value = child
                    if not cleanup_verified:
                        mocks.owned.side_effect = RuntimeError("cleanup unknown")
                    result = execute(self.case, self.run, root=self.root)
                self.assertEqual(result.exit_code, 130 if cleanup_verified else 125)
                self.assertEqual(result.release_verified, cleanup_verified)
                mocks.launch.assert_called_once()
                self.assertEqual(
                    mocks.broadcast.call_args.kwargs["released"], cleanup_verified
                )
                self.assertEqual(mocks.cancel.call_count, 1 if cleanup_verified else 3)

    def test_external_occupancy_requeues_and_tries_another_allocation(self):
        busy = True
        stack, mocks = self.boundaries(stub_preflight=False)
        with stack:
            stack.enter_context(
                patch.dict(
                    "os.environ",
                    LITE_ACTIONS_ALLOWED_ACTORS="maintainer",
                    LITE_ACTIONS_RESOURCE_LOCK_ROOT=str(self.root / "leases"),
                    LITE_ACTIONS_STATE_DIR="",
                )
            )
            stack.enter_context(self.service.connected())
            stack.enter_context(
                patch(
                    "ci_core.router.verify_definition",
                    return_value={"env_vars": {"ASCEND_SET_ENV_PATH": "/fixture/cann"}},
                )
            )
            router = Router(self.root, "blue", self.service, "reporter")
            stack.callback(router.close)
            header = "| NPU ID | Chip ID | Process id in container |\n"

            def transport(*args, **kwargs):
                output = (
                    header
                    + (
                        "| 0 0 | 2341399 |\n"
                        if busy
                        else "| No running processes found in NPU 0 |\n"
                    )
                    + "+===========================+\n"
                )
                return SimpleNamespace(returncode=0, stdout=output)

            def launch(*args, **kwargs):
                kwargs["stdout"].write("CASE_RESULT smoke PASS 0\n")
                return Mock(poll=Mock(return_value=0), returncode=0)

            mocks.launch.side_effect = launch
            with patch("ci_core.transport.run", side_effect=transport):
                router.receive([self.service.runs[20]])
                router.pump()
                for future, _, _ in router.active.values():
                    future.result(10)
                key = task_key(
                    self.service.runs[20], self.service.plans[20]["cases"][0]
                )
                router.state.update(key, unavailable=[{"until": 0, "allocation": []}])
                devices = [
                    {"host_id": host, "devices": [0, 1, 2, 3]}
                    for host in ("192.0.2.10:22", "192.0.2.11:22")
                ]
                with reserve(self.root / "leases/devices", devices):
                    router.pump()
                    record = router.state.read()[key]
                    self.assertEqual(record["phase"], "QUEUED")
                    self.assertFalse(record["quarantined"])
                    self.assertEqual(record["allocation"], [])
                    self.assertEqual(len(record["unavailable"]), 1)
                    avoided = record["unavailable"][0]["allocation"]
                    mocks.launch.assert_not_called()

                busy = False
                router.pump()
                for future, _, _ in router.active.values():
                    future.result(10)
                router.pump()
                router.flush()
                record = router.state.read()[key]
                self.assertNotEqual(record["allocation"], avoided)
                self.assertEqual(record["report"]["status"], "PASS")
                self.assertFalse(record["quarantined"])
                mocks.launch.assert_called_once()

    def test_plan_image_is_built_before_the_case_and_its_container_removed_after(self):
        import json

        from ci_core.config import load
        from ci_core.executor import task_dir

        binding = {
            "container_id": "c" * 64,
            "image_id": "sha256:" + "d" * 64,
            "image_ref": "team/vllm-ascend:aaaaaaaaaaaa",
        }
        commands = []

        def node_run(host, script, **kwargs):
            commands.append((host, script))
            if "docker create" in script:
                return SimpleNamespace(
                    returncode=0,
                    stdout=f"IMAGE BUILT {binding['image_id']} {binding['container_id']}\n",
                )
            return SimpleNamespace(returncode=0, stdout="")

        def launch(*args, **kwargs):
            kwargs["stdout"].write("CASE_RESULT smoke PASS 0\n")
            return Mock(poll=Mock(return_value=0), returncode=0)

        case = {
            **self.case,
            "image": {
                "dockerfile": "Dockerfile.model",
                "reference": "team/vllm-ascend",
                "build_args": {"SOC_VERSION": "ascend950dt_9582"},
                "mounts": ["/models"],
            },
            "_ci_stage_archive": "/tmp/source.tar.gz",
        }
        stack, mocks = self.boundaries()
        with (
            stack,
            patch(
                "ci_core.ssh_runner.stage",
                return_value="/var/lib/lite-actions/runs/task/node0",
            ),
            patch("ci_core.image_build.ssh_run", side_effect=node_run),
        ):
            mocks.launch.side_effect = launch
            result = execute(case, self.run, root=self.root)

        self.assertEqual(result.exit_code, 0)
        self.assertIn("IMAGE_BUILT host=192.0.2.10:22", result.log.read_text())
        # The source of the case is the build context; the workspace and the lease directory
        # of the platform are mounted into the container that the case launches in.
        build = commands[0][1]
        self.assertIn(
            "-f /var/lib/lite-actions/runs/task/node0/repo/Dockerfile.model", build
        )
        self.assertIn("--build-arg SOC_VERSION=ascend950dt_9582", build)
        self.assertIn("team/vllm-ascend:aaaaaaaaaaaa", build)
        self.assertIn(
            "--mount type=bind,src=/var/lib/lite-actions/runs,"
            "target=/var/lib/lite-actions/runs",
            build,
        )
        self.assertIn("target=/run/lite-actions-leases", build)
        # The cards of the node and the read-only host paths of the plan reach the container.
        _, node_pools = load(self.root, "blue")
        cards = node_pools["pool_blue"]["nodes"][0]["device_ids"]
        self.assertIn(f"for card in {' '.join(map(str, cards))}; do", build)
        self.assertIn('if [ -e "/dev/davinci$card" ]', build)
        self.assertIn(" /models", build)
        self.assertEqual(
            [script for _, script in commands if script.startswith("docker rm -f")],
            ["docker rm -f " + "c" * 64 + " >/dev/null"],
        )
        # The launch works with the container as with any container registered on the node.
        runtime = json.loads(
            (task_dir(self.run, self.root) / "runtime-case.json").read_text()
        )
        self.assertEqual(
            runtime["pools_snapshot"]["pool_blue"]["nodes"][0]["environments"][
                "training"
            ],
            binding,
        )

    def test_failed_plan_image_build_ends_the_case_before_the_launch(self):
        commands = []

        def node_run(host, script, **kwargs):
            commands.append(script)
            return SimpleNamespace(returncode=1, stdout="", stderr="Step 2 : RUN pip\n")

        case = {
            **self.case,
            "image": {"dockerfile": "Dockerfile.model"},
            "_ci_stage_archive": "/tmp/source.tar.gz",
        }
        stack, mocks = self.boundaries()
        with (
            stack,
            patch(
                "ci_core.ssh_runner.stage",
                return_value="/var/lib/lite-actions/runs/task/node0",
            ),
            patch("ci_core.image_build.ssh_run", side_effect=node_run),
        ):
            result = execute(case, self.run, root=self.root)

        self.assertEqual(result.exit_code, 125)
        self.assertIn("IMAGE_BUILD_FAILED host=192.0.2.10:22", result.log.read_text())
        self.assertIn("Step 2 : RUN pip", result.log.read_text())
        mocks.launch.assert_not_called()
        self.assertFalse(any(script.startswith("docker rm -f") for script in commands))


class TestTransientSshRetry(unittest.TestCase):
    def test_transport_command_uses_30s_connect_timeout(self):
        from ci_core import transport

        cmd = transport.command("node-a", "echo ok")
        self.assertIn("ConnectTimeout=30", cmd)

    def test_execution_node_retries_once_on_timeout(self):
        import json
        import subprocess
        from unittest.mock import patch

        from ci_core.config import execution_node

        node = {
            "ssh": "node-a",
            "environments": {
                "img": {
                    "container_id": "a" * 64,
                    "image_id": "sha256:1234",
                    "image_ref": "repo/img:tag",
                }
            },
        }
        calls = []

        def fake_run(host, script, *, timeout=90, check=True, stdin=None):
            calls.append((host, script, timeout))
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(["ssh"], timeout)
            if "docker inspect" in script:
                return subprocess.CompletedProcess(
                    ["ssh"],
                    0,
                    stdout=json.dumps(
                        {
                            "Name": "/c",
                            "Id": "a" * 64,
                            "Image": "sha256:1234",
                            "State": {"Running": True},
                        }
                    ),
                    stderr="",
                )
            if "docker image inspect" in script:
                return subprocess.CompletedProcess(
                    ["ssh"], 0, stdout="sha256:1234\n", stderr=""
                )
            return subprocess.CompletedProcess(["ssh"], 0, stdout="0\n", stderr="")

        with patch("ci_core.config.run", side_effect=fake_run):
            bound = execution_node(node, "img")

        self.assertEqual(bound["ssh"], "node-a/" + ("a" * 64))
        self.assertEqual(len(calls), 4)

    def test_stage_retries_archive_upload_once_on_timeout(self):
        import hashlib
        import subprocess
        from unittest.mock import patch

        from ci_core import ssh_runner

        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "src.tar.gz"
            payload = b"dummy-tar-payload"
            archive.write_bytes(payload)
            expected_sha256 = hashlib.sha256(payload).hexdigest()
            upload_attempts = []

            def fake_transport_run(host, cmd, *, timeout=90, check=True, stdin=None):
                upload_attempts.append((host, timeout, stdin.read()))
                if len(upload_attempts) == 1:
                    raise subprocess.TimeoutExpired(["ssh"], timeout)
                return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")

            def fake_ssh(host, cmd, timeout=90, check=True):
                if cmd.startswith("test -f "):
                    raise RuntimeError("cache miss")
                self.assertTrue(
                    "mkdir -p" in cmd
                    or expected_sha256 in cmd
                    or "tar -xzf" in cmd
                    or ".archive-cache" in cmd
                )
                return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")

            with (
                patch("ci_core.transport.run", side_effect=fake_transport_run),
                patch("ci_core.ssh_runner.ssh", side_effect=fake_ssh),
            ):
                dest = ssh_runner.stage(
                    {"host_id": "h1", "ssh": "h1", "position": 0},
                    "/tmp/base",
                    archive,
                    "abc123def456",
                )

        self.assertEqual(dest, "/tmp/base/node0")
        self.assertEqual(len(upload_attempts), 2)
        self.assertEqual(upload_attempts[1][2], payload)

    def test_stage_skips_upload_on_verified_cache_hit(self):
        import hashlib
        import subprocess
        from unittest.mock import patch

        from ci_core import ssh_runner

        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "src.tar.gz"
            payload = b"cached-tar-payload"
            archive.write_bytes(payload)
            expected_sha256 = hashlib.sha256(payload).hexdigest()
            seen_cmds = []

            def fake_transport_run(host, cmd, *, timeout=90, check=True, stdin=None):
                raise AssertionError("upload should be skipped on verified cache hit")

            def fake_ssh(host, cmd, timeout=90, check=True):
                seen_cmds.append(cmd)
                return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")

            with (
                patch("ci_core.transport.run", side_effect=fake_transport_run),
                patch("ci_core.ssh_runner.ssh", side_effect=fake_ssh),
            ):
                dest = ssh_runner.stage(
                    {"host_id": "h1", "ssh": "h1", "position": 0},
                    "/tmp/base",
                    archive,
                    "abc123def456",
                )

        self.assertEqual(dest, "/tmp/base/node0")
        self.assertTrue(any(expected_sha256 in cmd for cmd in seen_cmds))

    def test_stage_refuses_launched_workspace_and_sanitizes_stderr(self):
        import subprocess
        from unittest.mock import patch

        from ci_core import ssh_runner

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "src.tar.gz"
            archive.write_bytes(b"payload")
            dest = root / "base" / "node0"
            dest.mkdir(parents=True)
            (dest / "run.log").write_text("keep-log\n")

            def fake_ssh(host, cmd, timeout=90, check=True):
                result = subprocess.run(
                    ["bash", "-c", cmd], text=True, capture_output=True
                )
                stderr = "\nWarning: Permanently added host\n" + result.stderr
                return subprocess.CompletedProcess(
                    ["ssh"], result.returncode, stdout=result.stdout, stderr=stderr
                )

            with patch("ci_core.ssh_runner.ssh", side_effect=fake_ssh):
                with self.assertRaises(RuntimeError) as ctx:
                    ssh_runner.stage(
                        {"host_id": "h1", "ssh": "h1", "position": 0},
                        str(root / "base"),
                        archive,
                        "abc123def456",
                    )

            self.assertIn(
                "prepare workspace: exit=1 workspace already launched",
                str(ctx.exception),
            )
            self.assertEqual((dest / "run.log").read_text(), "keep-log\n")

    def test_owned_processes_gone_retries_on_timeout(self):
        import subprocess
        from unittest.mock import patch

        from ci_core import ssh_runner

        calls = []

        def fake_ssh(host, cmd, timeout=90):
            calls.append((host, timeout))
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(["ssh"], timeout)
            return subprocess.CompletedProcess(["ssh"], 0, stdout="", stderr="")

        with (
            patch("ci_core.ssh_runner.ssh", side_effect=fake_ssh),
            patch("time.sleep"),
        ):
            ssh_runner.owned_processes_gone(
                {"host_id": "h1", "ssh": "h1/c1"}, "/tmp/dest", "stamp1"
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], 60)


if __name__ == "__main__":
    unittest.main()
