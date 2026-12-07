import unittest
from types import SimpleNamespace

from ci_core import host_retire


def completed(stdout, returncode=0):
    return SimpleNamespace(stdout=stdout, stderr="", returncode=returncode)


class HostRetireTests(unittest.TestCase):
    def test_execute_reports_one_verdict_per_host_and_keeps_partial_failures(self):
        calls = []

        def runner(host, script, timeout=180, check=False):
            calls.append(host)
            if host == "a5-290":
                return completed(
                    "LITE_STEP autostart_root_workspace 0 skipped\n"
                    "LITE_STEP autostart_npu_collector 0\n"
                    "LITE_STEP qrun_only_off 0\n"
                    "LITE_STEP stop_root_workspace 0 exited\n"
                )
            return completed("LITE_STEP stop_root_workspace 1 exited\n")

        result = host_retire.execute(
            "retire",
            [
                {"host_id": "123.60.114.238:10290", "ssh": "a5-290"},
                {"host_id": "123.60.114.238:10291"},
            ],
            runner=runner,
        )
        self.assertEqual(calls, ["a5-290", "123.60.114.238:10291"])
        self.assertEqual(result["st"], "FAILED")
        self.assertEqual(
            result["hosts"][0], {"h": "123.60.114.238:10290", "st": "APPLIED"}
        )
        self.assertEqual(result["hosts"][1]["st"], "FAILED")
        self.assertEqual(result["hosts"][1]["err"], "stop_root_workspace")

    def test_execute_turns_ssh_errors_and_empty_output_into_failed_hosts(self):
        def runner(host, script, timeout=180, check=False):
            if host == "boom":
                raise RuntimeError("ssh timeout")
            if host == "empty":
                return completed("")
            return completed("LITE_STEP stop_root_workspace 0 exited\n")

        applied = host_retire.execute(
            "retire", [{"host_id": "h1", "ssh": "ok"}], runner=runner
        )
        self.assertEqual(
            applied, {"st": "APPLIED", "hosts": [{"h": "h1", "st": "APPLIED"}]}
        )
        failed = host_retire.execute(
            "retire",
            [{"host_id": "h2", "ssh": "boom"}, {"host_id": "h3", "ssh": "empty"}],
            runner=runner,
        )
        self.assertEqual(failed["st"], "FAILED")
        self.assertEqual(
            [row["err"] for row in failed["hosts"]], ["RuntimeError", "NO_STEPS"]
        )
        self.assertEqual(
            host_retire.execute("retire", [{}, {"host_id": ""}], runner=runner),
            {"st": "FAILED", "hosts": []},
        )


if __name__ == "__main__":
    unittest.main()
