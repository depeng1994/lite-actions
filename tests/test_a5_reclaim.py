"""A5 host-PID reclaim safety, evidence and cleanup regression tests."""

import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ci_core.executor import (
    ExternalNpuOccupancy,
    _process_rows,
    _verified_inventory,
    execute,
    process_evidence,
    remote_preflight,
    selected_processes,
)

A5 = """| NPU ID | Process id | Process name | Process memory(MB) | Process id in container |
+===========================+
| 0 | 2000219 | python3 | 345 | 46124 |
| 1 | 2000220 | python3 | 345 | 99887 |
"""
EXTERNAL = """| NPU ID | Process id | Process name | Process memory(MB) | Process id in container |
+===========================+
| 0 | 2341399 | VLLMWorker_TP | 82070 | NA |
| 1 | 2341884 | VLLMWorker_TP | 81877 | NA |
"""
RESPAWN = EXTERNAL.replace("2341399", "2341400")
EMPTY = """| NPU ID | Process id | Process name | Process memory(MB) | Process id in container |
| No running processes found in NPU 0 |
"""
A3 = """| NPU ID | Chip ID | Process id in container |
| 3 1 | 46124 |
+===========================+
"""

A5_950_PREFIX = """+--------+------------------+---------------+--------------------------------------------------------+
| NPU ID | Name             | Health        | Power(W)              Temp(C)                  Hugepages-Usage(page) |
|        |                  | Bus-Id        | NPU Util(%)           Memory-Usage(MB)         HBM-Usage(MB)         |
+========+==================+===============+========================================================+
"""
A5_950_SEPARATOR = "+===========================+===============+========================================================+\n"


def a5_950_output(process_pid=None):
    output = A5_950_PREFIX
    for card in range(8):
        output += (
            f"| {card:<6} | Ascend950DT      | OK            | 409.8                 62                       0     / 0             |\n"
            "|        |                  | NA            | 0                     0     / 0                95115 / 98304         |\n"
        )
        output += A5_950_SEPARATOR
    output += "| NPU ID | Process id | Process name | Process memory(MB) | Process id in container |\n"
    output += A5_950_SEPARATOR
    if process_pid is not None:
        output += f"| 0      | {process_pid}    | VLLMWorker_TP | 89915             | NA                      |\n"
    for card in range(8):
        if process_pid is None or card != 0:
            output += f"| No running processes found in NPU {card} |\n"
    output += A5_950_SEPARATOR
    return output


A5_950_BUSY = a5_950_output(4183608)
A5_950_EMPTY = a5_950_output()


class ReclaimTests(unittest.TestCase):
    def setUp(self):
        self.node = {
            "host_id": "192.0.2.1:22",
            "ssh": "worker-ssh:22",
            "host_ssh": "host-ssh:22",
        }
        self.pool = {
            "owner": "yellow",
            "type": "ascend-a5",
            "process_indexing": "card",
            "force_reclaim": True,
            "nodes": [self.node],
        }
        self.case = {
            "pool": "a5",
            "allocation": [{"host_id": self.node["host_id"], "devices": [0]}],
            "docker": "a5_ci_214",
        }
        self.container_ssh = "worker-ssh:22/" + ("a" * 64)

    def _run_with_outputs(self, outputs, *, kill_rc=0):
        commands = []
        snapshots = iter(outputs)

        def transport(host, script, **kwargs):
            commands.append((host, script))
            if script.startswith("kill -9 -- "):
                return SimpleNamespace(returncode=kill_rc, stdout="")
            self.assertEqual(host, self.container_ssh)
            self.assertIn("npu-smi info", script)
            return SimpleNamespace(returncode=0, stdout=next(snapshots))

        with (
            patch(
                "ci_core.config.execution_node",
                return_value={"ssh": self.container_ssh},
            ),
            patch("ci_core.transport.run", side_effect=transport),
        ):
            remote_preflight(
                self.case,
                {"a5": self.pool},
                ascend_env="/usr/local/Ascend/ascend-toolkit/set_env.sh",
            )
        return commands

    def test_missing_toolkit_setup_is_named_before_the_occupancy_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            table = Path(folder) / "npu-smi.txt"
            table.write_text(A5_950_EMPTY)

            def transport(host, script, **kwargs):
                # Run the whole probe as the container would, with a stand-in for npu-smi.
                probe = subprocess.run(
                    ["bash", "-c", 'npu-smi() { cat "$NPU_SMI_TABLE"; }; ' + script],
                    capture_output=True,
                    text=True,
                    env={**os.environ, "NPU_SMI_TABLE": str(table)},
                )
                return SimpleNamespace(returncode=probe.returncode, stdout=probe.stdout)

            with (
                patch(
                    "ci_core.config.execution_node",
                    return_value={"ssh": self.container_ssh},
                ),
                patch("ci_core.transport.run", side_effect=transport) as run,
            ):
                missing = "/nonexistent/set_env.sh"
                with self.assertRaisesRegex(
                    RuntimeError, "ASCEND_SET_ENV_PATH_MISSING .*" + re.escape(missing)
                ):
                    remote_preflight(self.case, {"a5": self.pool}, ascend_env=missing)
                setup = Path(folder) / "set_env.sh"
                setup.write_text("true\n")
                remote_preflight(self.case, {"a5": self.pool}, ascend_env=str(setup))
                self.assertIn("npu-smi info", run.call_args.args[1])

    def test_ascend950dt_inventory_and_host_pid_rows(self):
        _verified_inventory(A5_950_BUSY, "card", list(range(8)))
        self.assertEqual(
            _process_rows(
                A5_950_BUSY,
                list(range(8)),
                indexing="card",
                host_pids=True,
                coverage_devices=list(range(8)),
                require_end=True,
                require_coverage=True,
            ),
            [(0, 4183608, "NA")],
        )

    def test_ascend950dt_preemption_kills_host_pid_and_rechecks_idle(self):
        node = {
            "host_id": "192.0.2.50:22",
            "ssh": "host-ssh:22",
            "machine_fingerprint": "a" * 64,
            "device_ids": list(range(8)),
        }
        pool = {
            "owner": "yellow",
            "type": "ascend-a5",
            "process_indexing": "card",
            "force_reclaim": True,
            "nodes": [node],
        }
        case = {
            "pool": "a5",
            "allocation": [{"host_id": node["host_id"], "devices": list(range(8))}],
        }
        outputs = iter([A5_950_BUSY, A5_950_BUSY, A5_950_EMPTY])
        commands = []

        def transport(host, command, **kwargs):
            commands.append((host, command))
            if command.startswith("python3 -c "):
                return SimpleNamespace(returncode=0, stdout="SIGNALED")
            return SimpleNamespace(returncode=0, stdout=next(outputs))

        with patch("ci_core.transport.run", side_effect=transport):
            remote_preflight(case, {"a5": pool})
        self.assertTrue(
            any(
                host == "host-ssh:22" and command.startswith("python3 -c ")
                for host, command in commands
            )
        )
        self.assertEqual(
            sum(command.startswith("python3 -c ") for _, command in commands), 1
        )

    def test_a5_unknown_rows_fail_closed(self):
        for bad in (
            A5.replace("2000219", "NA"),
            A5.replace("2000219", "1"),
            A5.replace("46124 |", "46124 | extra |"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    process_evidence(bad, [0], indexing="card")

    def test_card_die_mapping_and_container_pid_are_unchanged(self):
        self.assertEqual(process_evidence(A3, [7], indexing="card-die"), [(7, 46124)])
        self.assertEqual(selected_processes(A3, [7]), ["chip 7: pid 46124"])

    def test_reclaim_targets_allocated_host_pid_not_container_pid(self):
        for output, host_pid in ((EXTERNAL, 2341399), (A5, 2000219)):
            with self.subTest(host_pid=host_pid):
                commands = self._run_with_outputs([output, output, EMPTY])
                self.assertEqual(
                    [call for call in commands if call[1].startswith("kill -9 --")],
                    [("host-ssh:22", f"kill -9 -- {host_pid}")],
                )

    def test_fallback_host_ssh_without_host_ssh_key(self):
        self.node.pop("host_ssh")
        commands = self._run_with_outputs([EXTERNAL, EXTERNAL, EMPTY])
        self.assertIn(("worker-ssh:22", "kill -9 -- 2341399"), commands)

    def test_reject_container_suffixed_kill_host(self):
        self.node["host_ssh"] = self.container_ssh
        with patch("ci_core.transport.run") as transport:
            with self.assertRaisesRegex(ValueError, "host-only"):
                remote_preflight(self.case, {"a5": self.pool})
        transport.assert_not_called()

    def test_no_kill_if_pid_changed_before_confirmation(self):
        commands = self._run_with_outputs([EXTERNAL, RESPAWN, RESPAWN, RESPAWN, EMPTY])
        kills = [cmd for _, cmd in commands if cmd.startswith("kill -9 --")]
        self.assertEqual(kills, ["kill -9 -- 2341400"])

    def test_respawn_is_bounded_to_allocated_host_pids(self):
        commands = self._run_with_outputs([EXTERNAL, EXTERNAL, RESPAWN, RESPAWN, EMPTY])
        self.assertEqual(
            [(host, cmd) for host, cmd in commands if cmd.startswith("kill -9 --")],
            [
                ("host-ssh:22", "kill -9 -- 2341399"),
                ("host-ssh:22", "kill -9 -- 2341400"),
            ],
        )
        self.assertFalse(
            any("2341884" in cmd for _, cmd in commands if "kill -9" in cmd)
        )

    def test_node_wait_overrides_legacy_pool_reclaim(self):
        self.node["occupancy_policy"] = "wait"
        with (
            patch(
                "ci_core.config.execution_node",
                return_value={"ssh": self.container_ssh},
            ),
            patch(
                "ci_core.transport.run",
                return_value=SimpleNamespace(returncode=0, stdout=EXTERNAL),
            ) as transport,
        ):
            with self.assertRaises(ExternalNpuOccupancy):
                remote_preflight(self.case, {"a5": self.pool})
        self.assertFalse(
            any(call.args[1].startswith("kill") for call in transport.call_args_list)
        )

    def test_cancel_stops_legacy_preemption_in_preflight_and_cleanup(self):
        for cleanup in (False, True):
            cancel, scans = threading.Event(), []
            if cleanup:
                cancel.set()

            def transport(host, command, **kwargs):
                scans.append(command)
                if len(scans) == 2 and not cleanup:
                    cancel.set()
                return SimpleNamespace(returncode=0, stdout=EXTERNAL)

            with (
                self.subTest(cleanup=cleanup),
                patch(
                    "ci_core.config.execution_node",
                    return_value={"ssh": self.container_ssh},
                ),
                patch("ci_core.transport.run", side_effect=transport),
                self.assertRaises(
                    ExternalNpuOccupancy if cleanup else InterruptedError
                ),
            ):
                remote_preflight(
                    self.case, {"a5": self.pool}, cleanup=cleanup, cancel=cancel
                )
            self.assertFalse(any(command.startswith("kill") for command in scans))

    def test_nonzero_host_kill_with_exited_pid_is_not_failure(self):
        # Process exits after confirm but before host kill: ESRCH (rc=1).
        # Re-scan confirms no selected-card occupancy, so reclaim succeeds.
        commands = self._run_with_outputs([EXTERNAL, EXTERNAL, EMPTY, EMPTY], kill_rc=1)
        self.assertEqual(
            [call for call in commands if call[1].startswith("kill -9 --")],
            [("host-ssh:22", "kill -9 -- 2341399")],
        )

    def test_nonzero_host_kill_with_same_pid_still_allocated_fails_closed(self):
        # A nonzero kill is a real failure if the *same host PID* remains.
        with self.assertRaisesRegex(RuntimeError, "kill failed"):
            self._run_with_outputs([EXTERNAL, EXTERNAL, EXTERNAL], kill_rc=1)

    def test_shared_host_pid_on_unallocated_chip_never_killed(self):
        shared = EXTERNAL.replace("2341884", "2341399")
        with patch(
            "ci_core.transport.run",
            return_value=SimpleNamespace(returncode=0, stdout=shared),
        ) as transport:
            with self.assertRaisesRegex(ExternalNpuOccupancy, "spans allocated"):
                remote_preflight({**self.case, "docker": None}, {"a5": self.pool})
        self.assertFalse(
            any(call.args[1].startswith("kill") for call in transport.call_args_list)
        )

    def test_cleanup_checks_only_owned_processes_without_host_kill(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config").mkdir()
            (root / "config/pools.json").write_text(json.dumps({"a5": self.pool}))
            case = {
                **self.case,
                "enabled": True,
                "kind": "npu_smoke",
                "resources": {"nodes": 1, "devices_per_node": 1},
                "execution_timeout_seconds": 30,
                "verified_env": {"ASCEND_SET_ENV_PATH": "/cann"},
            }
            run = {
                "created_at": "2026-10-31T00:00:00Z",
                "id": 42,
                "name": "Smoke",
                "run_number": 1,
                "head_sha": "a" * 40,
                "_ci_test_id": "smoke",
            }
            child = Mock()
            child.poll.return_value = 0
            child.returncode = 0
            commands = []

            def transport(host, script, **kwargs):
                commands.append((host, script))
                return SimpleNamespace(
                    returncode=0,
                    stdout=EMPTY if len(commands) == 1 else EXTERNAL,
                )

            with ExitStack() as stack:
                stack.enter_context(patch("ci_core.scheduler.validate_allocation"))
                stack.enter_context(
                    patch(
                        "ci_core.config.execution_node",
                        return_value={"ssh": self.container_ssh},
                    )
                )
                stack.enter_context(
                    patch("ci_core.transport.run", side_effect=transport)
                )
                stack.enter_context(
                    patch("ci_core.executor.broadcast_job", return_value=[])
                )
                stack.enter_context(
                    patch("ci_core.executor.subprocess.Popen", return_value=child)
                )
                stack.enter_context(patch("ci_core.executor.time.sleep"))
                stack.enter_context(
                    patch(
                        "ci_core.ssh_runner.allocations",
                        return_value=[
                            {
                                "position": 0,
                                "ssh": self.container_ssh,
                                "host_id": "host-ssh:22",
                            }
                        ],
                    )
                )
                cancel_owned = stack.enter_context(patch("ci_core.ssh_runner.cancel"))
                owned_gone = stack.enter_context(
                    patch("ci_core.ssh_runner.owned_processes_gone")
                )
                stack.enter_context(
                    patch(
                        "ci_core.executor.metadata",
                        return_value={"host": self.container_ssh, "path": "/log"},
                    )
                )
                stack.enter_context(
                    patch("ci_core.executor.select_remote", return_value=["PASS"])
                )
                result = execute(case, run, root=root)

            self.assertEqual(result.exit_code, 0)
            self.assertTrue(result.release_verified)
            cancel_owned.assert_called_once()
            owned_gone.assert_called_once()
            # Preemptible reclaim is deferred to post-stage inside ssh_runner, and
            # cleanup never runs host preflight or host kills.
            self.assertEqual(len(commands), 0)
            self.assertFalse(any(cmd.startswith("kill -9") for _, cmd in commands))

    def test_st_eight_pid_single_ssh_batch_reclaim_and_parallel_nodes(self):
        import hashlib
        import io
        import os
        import shlex
        import signal
        import sys
        import threading
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from ci_core.executor import _bound_host_batch_signal, remote_preflight

        host_id_bytes = b"batch-reclaim-host-id"
        fp = hashlib.sha256(host_id_bytes).hexdigest()
        inv_block = (
            "| NPU   Name | Health | Detail |\n| Chip  Phy-ID | Bus-Id | Detail |\n"
            "+===========================+===============+==================================+\n"
            + "".join(
                f"| {c} Ascend910 | OK | 100 |\n| {d} {c * 2 + d} | 0000:9{c}:00.{d} | 0 |\n"
                "+---------------------------+---------------+----------------------------------+\n"
                for c in range(4)
                for d in range(2)
            )
            + "+===========================+===============+==================================+\n"
            "| NPU     Chip | Process id | Process name | Process memory(MB) | Process id in container |\n"
            "+===========================+===============+==================================+\n"
        )

        def a3_table(pid_map):
            rows = []
            for c in range(4):
                card_rows = [
                    f"| {c} {d} | {pid_map[c * 2 + d]} | python3 | 40000 | NA |\n"
                    for d in range(2)
                    if (c * 2 + d) in pid_map
                ]
                rows.extend(
                    card_rows or [f"| No running processes found in NPU {c} |\n"]
                )
            return inv_block + "".join(rows) + "+---------------------------+\n"

        busy_by_host = {
            "node0:22": {i: 1000 + i for i in range(8)},
            "node1:22": {i: 2000 + i for i in range(4)},
        }
        scan_barrier = threading.Barrier(2, timeout=5)
        reclaim_barrier = threading.Barrier(2, timeout=5)
        exec_lock = threading.Lock()
        batch_ssh_calls, signalled_pids, npu_smi_in_batch = [], [], []

        def fake_transport(host, command, *, timeout=60, check=False, stdin=None):
            if command == "npu-smi info":
                if busy_by_host[host]:
                    try:
                        scan_barrier.wait()
                    except threading.BrokenBarrierError:
                        pass
                return SimpleNamespace(
                    returncode=0, stdout=a3_table(busy_by_host[host]), stderr=""
                )
            if command.startswith("python3 -c "):
                reclaim_barrier.wait()
                batch_ssh_calls.append((host, command))
                _, _, program, *args = shlex.split(command)
                snapshot = a3_table(busy_by_host[host])
                poller = Mock(poll=Mock(return_value=[]))
                fd_to_pid = {}
                out = io.StringIO()
                with (
                    exec_lock,
                    patch.object(sys, "argv", ["-c", *args]),
                    patch.object(
                        os,
                        "pidfd_open",
                        side_effect=lambda p, _f: (
                            fd_to_pid.setdefault(10000 + p, p) and 10000 + p
                        ),
                        create=True,
                    ),
                    patch.object(os, "close"),
                    patch.object(
                        signal,
                        "pidfd_send_signal",
                        side_effect=lambda fd, _s: signalled_pids.append(
                            (host, fd_to_pid[fd])
                        ),
                        create=True,
                    ),
                    patch("select.poll", return_value=poller),
                    patch("pathlib.Path.read_bytes", return_value=host_id_bytes),
                    patch("pathlib.Path.read_text", side_effect=FileNotFoundError),
                    patch(
                        "subprocess.run",
                        side_effect=lambda argv, **_kw: (
                            npu_smi_in_batch.append((host, argv))
                            or SimpleNamespace(returncode=0, stdout=snapshot)
                        ),
                    ),
                    redirect_stdout(out),
                ):
                    exec(
                        compile(program, "<batch-reclaim>", "exec", dont_inherit=True),
                        {},
                    )
                busy_by_host[host] = {}
                return SimpleNamespace(returncode=0, stdout=out.getvalue(), stderr="")
            raise AssertionError((host, command))

        pool = {
            "type": "ascend-a3",
            "force_reclaim": True,
            "process_indexing": "card-die",
            "nodes": [
                {
                    "host_id": f"node{i}:22",
                    "ssh": f"node{i}:22",
                    "device_ids": list(range(8)),
                    "machine_fingerprint": fp,
                }
                for i in range(2)
            ],
        }
        case = {
            "pool": "p",
            "allocation": [
                {"host_id": "node0:22", "devices": list(range(8))},
                {"host_id": "node1:22", "devices": list(range(8))},
            ],
        }
        with patch("ci_core.transport.run", side_effect=fake_transport):
            remote_preflight(case, {"p": pool}, prepare_nodes=False)

        self.assertEqual(len(batch_ssh_calls), 2)
        self.assertEqual(len(npu_smi_in_batch), 2)
        self.assertEqual(
            sorted(signalled_pids),
            sorted(
                [("node0:22", 1000 + i) for i in range(8)]
                + [("node1:22", 2000 + i) for i in range(4)]
            ),
        )

        # Verify task_cgroup batch dedup never caches a transient "GONE" for live siblings.
        cg_calls = []

        def fake_cg_reclaim(pid, scope, _check, _open, _send):
            cg_calls.append(pid)
            return False if pid == 3000 else "TASK_SIGNALED"

        poller = Mock(poll=Mock(return_value=[]))
        cg_table = a3_table({0: 3000, 1: 3001, 2: 3002})
        with (
            patch.object(os, "pidfd_open", side_effect=lambda p, _f: p, create=True),
            patch.object(os, "close"),
            patch.object(signal, "pidfd_send_signal", create=True),
            patch("select.poll", return_value=poller),
            patch("pathlib.Path.read_bytes", return_value=host_id_bytes),
            patch(
                "subprocess.run",
                return_value=SimpleNamespace(returncode=0, stdout=cg_table),
            ),
            patch("ci_core.executor.task_cgroup", return_value="/sys/fs/cgroup/t1"),
            patch("ci_core.executor.reclaim_task_cgroup", side_effect=fake_cg_reclaim),
        ):
            statuses = _bound_host_batch_signal(
                [3000, 3001, 3002], list(range(8)), fp, "card-die", list(range(8))
            )
        # PID 3000 returned GONE (not cached); PID 3001 ran TASK_SIGNALED (cached for 3002).
        self.assertEqual(cg_calls, [3000, 3001])
        self.assertEqual(
            statuses, {"3000": "GONE", "3001": "TASK_SIGNALED", "3002": "TASK_SIGNALED"}
        )


if __name__ == "__main__":
    unittest.main()
