"""Tests for blue-zone failure excerpt extraction, PII/IP redaction, and yellow silence."""

import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from ci_core.contract import VLLM_PRIVATE_REPO, VLLM_REPO, normalize
from ci_core.logs import redact_public_line, sanitized_lines, select_lines
from ci_core.router import Router
from tests.scenarios import definition


class BlueFailureExcerptAndYellowSilenceTests(unittest.TestCase):
    def test_select_lines_extracts_torchrun_root_cause_and_user_code_frames(self):
        raw = "\n".join(
            [
                "[case:0] Root Cause (first observed failure):",
                "[case:0] [0]:",
                "[case:0]   rank      : 0 (local_rank: 0)",
                "[case:0]   exitcode  : 1",
                '[case:0]     File "/usr/local/lib/python3.12/site-packages/torch/_subclasses/meta_utils.py", line 1302, in empty_create_subclass',
                "[case:0]       raise AssertionError(",
                "[case:0]   AssertionError: Expected return value from <class 'torchao_npu.wrapper_tensors.block_mx_wrapper_tensor.BlockMXTrainingWeightWrapperTensor'>__tensor_unflatten__() to have shape equal to (2, 2048, 4096), but got: torch.Size([16, 256, 4096])",
                "[case:0]   from user code:",
                '[case:0]     File "/usr/local/lib/python3.12/site-packages/torch/nn/modules/module.py", line 1787, in _wrapped_call_impl',
                "[case:0]       return self._call_impl(*args, **kwargs)",
                "[case:0]              ~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^",
                '[case:0]     File "/var/lib/lite-actions/runs/gitcode_repo-1234abcd/node0/repo/torchtitan_npu/models/feed_forward.py", line 73, in forward',
                "[case:0]       gate_up_T2F = self.w13(x)",
                "[case:0]   Set TORCHDYNAMO_VERBOSE=1 for the internal stack trace",
                "[case:0] [1]:",
                "[case:0]   rank      : 1 (local_rank: 1)",
                "[case:0]   exitcode  : -15 (SIGTERM)",
                "CI_FAILURE dsv4_compile: RuntimeError: phase 0 failed with rc=1",
            ]
        )
        lines = select_lines(raw, 1)
        joined = "\n".join(lines)
        self.assertLessEqual(len(lines), 20)
        self.assertTrue(all(len(line) <= 180 for line in lines))
        self.assertIn("BlockMXTrainingWeightWrapperTensor", joined)
        self.assertIn("(2, 2048, 4096)", joined)
        self.assertIn("torch.Size([16, 256, 4096])", joined)
        self.assertIn("from user code:", joined)
        self.assertIn("<repo>/torchtitan_npu/models/feed_forward.py", joined)
        self.assertIn("gate_up_T2F = self.w13(x)", joined)
        self.assertNotIn("SIGTERM", joined)
        self.assertNotIn("^^^^^", joined)
        self.assertNotIn("/var/lib/lite-actions/runs/", joined)

    def test_select_lines_falls_back_when_torchrun_root_cause_has_no_error_file(self):
        raw = "\n".join(
            [
                "Traceback (most recent call last):",
                '  File "/var/lib/lite-actions/runs/gitcode_demo-deadbeef/node0/repo/tests/smoke.py", line 42, in main',
                "    raise RuntimeError(",
                "RuntimeError: Simulated A5 failure: log=/mnt/share/users/a00000000/err.log host=123.60.1.2:10283 shape mismatch",
                "torch.distributed.elastic.multiprocessing.errors.ChildFailedError:",
                "Root Cause (first observed failure):",
                "[0]:",
                "  rank      : 0 (local_rank: 0)",
                "  exitcode  : 1 (pid: 226)",
                "  error_file: <N/A>",
                "  traceback : To enable traceback see: https://pytorch.org/docs/stable/elastic/errors.html",
                "============================================================",
                "CI_FAILURE smoke: CalledProcessError: Command ['python3', '-m', 'torch.distributed.run', '--master-addr', '10.200.0.59']",
            ]
        )
        lines = select_lines(raw, 1)
        joined = "\n".join(lines)
        self.assertIn("<repo>/tests/smoke.py", joined)
        self.assertIn(
            "RuntimeError: Simulated A5 failure: log=/mnt/share/users/[REDACTED]/err.log host=[REDACTED_IP] shape mismatch",
            joined,
        )
        self.assertNotIn("a00000000", joined)
        self.assertNotIn("123.60.1.2", joined)
        self.assertNotIn("10.200.0.59", joined)
        self.assertEqual(sum("CI_FAILURE smoke:" in line for line in lines), 1)

    def test_redact_public_line_strips_user_ids_stage_paths_and_internal_ips(self):
        sample = (
            "path=/var/lib/lite-actions/runs/gitcode_demo-deadbeef/node0/repo/a/b.py "
            "tok=/mnt/share/users/w00952141/tokenizers/dsv4 "
            "res=/mnt/share/lite-actions/results/a00123456/t1/node0/run.log "
            "hosts=123.60.114.238:10275,10.200.0.27,7.246.124.108:22"
        )
        redacted = redact_public_line(sample)
        self.assertIn("<repo>/a/b.py", redacted)
        self.assertIn("/mnt/share/users/[REDACTED]/tokenizers/dsv4", redacted)
        self.assertIn(
            "/mnt/share/lite-actions/results/[REDACTED]/t1/node0/run.log", redacted
        )
        self.assertNotIn("w00952141", redacted)
        self.assertNotIn("a00123456", redacted)
        self.assertNotIn("123.60.114.238", redacted)
        self.assertNotIn("10.200.0.27", redacted)
        self.assertNotIn("7.246.124.108", redacted)
        self.assertEqual(list(sanitized_lines([sample])), [redacted])

    def _finish_report(self, *, zone, repo, status, rc, lines, with_release=False):
        with tempfile.TemporaryDirectory() as folder:
            test = definition("case_a", kind="train", worker=zone)
            item = normalize(
                test,
                {"worker": zone, "target_pool": f"pool_{zone}", "docker": None},
                0,
            )
            router = Router.__new__(Router)
            router.worker = router.zone = zone
            router.deployment = {"address": "192.0.2.10", "state_dir": folder}
            router.release_logs = (
                SimpleNamespace(
                    deliver=Mock(return_value={"url": "https://example.invalid/log"})
                )
                if with_release
                else None
            )
            updated = {}
            run = {
                "id": "run123",
                "run_attempt": 1,
                "head_sha": "a" * 40,
                "path": ".gitcode/workflows/per_pr_alltest.yml",
                "_ci_repo": repo,
            }
            router.state = SimpleNamespace(
                read=lambda: {"key": {"run": run, "item": item, "digest": "d" * 64}},
                update=lambda key, **fields: updated.update(fields),
            )
            router.finish(
                "key",
                status,
                rc,
                lines,
                True,
                diagnostic=(b"x" * 4096, False) if zone == "blue" else None,
            )
            return updated["report"]

    def test_blue_public_failure_preserves_excerpt_when_no_release_attachment(self):
        fail_lines = ["AssertionError: shape mismatch", "CI_FAILURE case_a: rc=1"]
        report = self._finish_report(
            zone="blue",
            repo="cann/torchtitan-npu",
            status="FAIL",
            rc=1,
            lines=fail_lines,
            with_release=False,
        )
        self.assertEqual(report["attachment_status"], "unavailable")
        self.assertEqual(report["last_20_lines"], fail_lines)

        pass_report = self._finish_report(
            zone="blue",
            repo="cann/torchtitan-npu",
            status="PASS",
            rc=0,
            lines=["step: 10 loss: 1.23"],
            with_release=False,
        )
        self.assertEqual(pass_report["last_20_lines"], [])

        private_report = self._finish_report(
            zone="blue",
            repo=VLLM_PRIVATE_REPO,
            status="FAIL",
            rc=1,
            lines=fail_lines,
            with_release=False,
        )
        self.assertEqual(private_report["last_20_lines"], [])

        attached_report = self._finish_report(
            zone="blue",
            repo=VLLM_REPO,
            status="FAIL",
            rc=1,
            lines=fail_lines,
            with_release=True,
        )
        self.assertEqual(attached_report["attachment_status"], "available")
        self.assertEqual(attached_report["last_20_lines"], [])

    def test_yellow_deployment_always_strips_diagnostics(self):
        report = self._finish_report(
            zone="yellow",
            repo="cann/torchtitan-npu",
            status="FAIL",
            rc=1,
            lines=["RuntimeError: internal yellow failure"],
            with_release=False,
        )
        self.assertEqual(report["last_20_lines"], [])
        self.assertNotIn("diagnostics", report)


if __name__ == "__main__":
    unittest.main()
