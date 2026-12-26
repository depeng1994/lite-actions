"""Unit tests for Blue-zone GitCode PR start and result comment reporting."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ci_core.contract import digest
from ci_core.gitcode import GitCodeClient
from ci_core.gitcode_pr_reporter import (
    GitCodePRReporter,
    format_result_comment,
    format_start_comment,
    infer_suite,
    sanitize_public_line,
)
from ci_core.router import Router


class _FakeClock:
    def __init__(self, now: float = 1_700_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeGitCodeClient:
    def __init__(self, repo: str = "cann/torchtitan-npu"):
        self.repo = repo
        self.commit_comment_rows: list[dict] = []
        self.pr_comment_rows: list[dict] = []
        self.posted_pr_comments: list[tuple[str, str, str | None]] = []
        self.wf_status: dict = {"status": "in_progress", "run_attempt": 1}

    def for_run(self, run: dict):
        assert run["_ci_provider"] == "gitcode"
        assert run["_ci_repo"] == self.repo
        return self

    def commit_comments(self, sha: str):
        return list(self.commit_comment_rows)

    def pr_comments(self, pr_number: str):
        return list(self.pr_comment_rows)

    def post_pr_comment(self, pr_number: str, body: str, *, token=None):
        self.posted_pr_comments.append((str(pr_number), body, token))
        self.pr_comment_rows.append({"user": {"login": "Messi8"}, "body": body})
        return {"id": len(self.pr_comment_rows)}

    def workflow_status(self, run_id: str):
        return dict(self.wf_status)


def _v3_comment(
    author: str,
    *,
    run_id: str,
    attempt: int,
    dispatch_id: str,
    sha: str,
    case_id: str,
    test_id: str,
    worker: str,
    status: str,
    exit_code: int = 0,
    cleanup_verified: bool = True,
    last_20_lines: list[str] | None = None,
) -> dict:
    payload = {
        "schema": 3,
        "repo": "cann/torchtitan-npu",
        "workflow": "per_pr_alltest.yml",
        "run_id": run_id,
        "attempt": attempt,
        "dispatch_id": dispatch_id,
        "sha": sha,
        "case_id": case_id,
        "test_id": test_id,
        "worker": worker,
        "status": status,
        "exit_code": exit_code,
        "cleanup_verified": cleanup_verified,
        "last_20_lines": list(last_20_lines or []),
    }
    marker = f"Lite-CI-V3 {run_id}:{attempt}:{dispatch_id}:{case_id}"
    return {
        "user": {"login": author},
        "body": marker + "\n" + json.dumps(payload, separators=(",", ":")),
    }


def _ack_comment(
    author: str,
    *,
    run_id: str,
    attempt: int,
    dispatch_id: str,
    case_id: str,
    worker: str,
) -> dict:
    payload = {
        "run_id": run_id,
        "attempt": attempt,
        "dispatch_id": dispatch_id,
        "case_id": case_id,
        "worker": worker,
        "plan_digest": "a" * 64,
        "phase": "QUEUED",
    }
    return {
        "user": {"login": author},
        "body": "Lite-CI-PROGRESS " + json.dumps(payload, separators=(",", ":")),
    }


class GitCodePRReporterTests(unittest.TestCase):
    def test_yellow_and_test_workers_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with self.assertRaisesRegex(ValueError, "production blue"):
                GitCodePRReporter(tmp_path, zone="yellow")
            with self.assertRaisesRegex(ValueError, "production blue"):
                GitCodePRReporter(tmp_path, zone="blue", is_test=True)

            yellow_policy = SimpleNamespace(zone="yellow")
            gc = GitCodeClient("tok", "cann/torchtitan-npu", policy=yellow_policy)
            with self.assertRaisesRegex(ValueError, "yellow zone"):
                gc.pr_comments("1683")
            with self.assertRaisesRegex(ValueError, "yellow zone"):
                gc.post_pr_comment("1683", "hello", token="tok")

    def test_from_env_reuses_gitcode_token_and_supports_opt_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with mock.patch.dict("os.environ", {}, clear=True):
                self.assertIsNone(GitCodePRReporter.from_env(tmp_path, zone="blue"))
                self.assertIsNone(GitCodePRReporter.from_env(tmp_path, zone="yellow"))

            with mock.patch.dict(
                "os.environ",
                {
                    "LITE_ACTIONS_GITCODE_REPOS": "cann/torchtitan-npu",
                    "LITE_ACTIONS_GITCODE_TOKEN": "gc-tok",
                    "LITE_ACTIONS_GITCODE_RESULT_AUTHOR": "Messi8",
                },
                clear=True,
            ):
                rep = GitCodePRReporter.from_env(
                    tmp_path, zone="blue", local_author="depeng1994"
                )
                self.assertIsNotNone(rep)
                self.assertTrue(
                    {"depeng1994", "weixin_69877254", "hitwdy", "messi8"}
                    <= rep.result_authors
                )

            with mock.patch.dict(
                "os.environ",
                {
                    "LITE_ACTIONS_GITCODE_REPOS": "cann/torchtitan-npu",
                    "LITE_ACTIONS_GITCODE_TOKEN": "gc-tok",
                    "LITE_ACTIONS_GITCODE_PR_COMMENTS": "0",
                },
                clear=True,
            ):
                self.assertIsNone(GitCodePRReporter.from_env(tmp_path, zone="blue"))

    def test_yellow_a3_run_reports_start_and_silent_failure_and_ignores_spoof(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clock = _FakeClock(1_700_000_000.0)
            client = _FakeGitCodeClient()
            reporter = GitCodePRReporter(
                tmp_path,
                zone="blue",
                result_authors={"depeng1994", "weixin_69877254", "hitwdy", "Messi8"},
                clock=clock,
                poll_interval=0.0,
            )
            sha = "1" * 40
            run = {
                "_ci_provider": "gitcode",
                "_ci_repo": "cann/torchtitan-npu",
                "_ci_pr_number": 1683,
                "_ci_execution_sha": sha,
                "_ci_dispatch_id": "disp_1",
                "id": "run_a3_1",
                "run_attempt": 1,
            }
            plan = {
                "sha": sha,
                "attempt": 1,
                "cases": [
                    {
                        "case_id": "case_000_a3_one",
                        "test_id": "a3_one",
                        "worker": "yellow",
                    },
                    {
                        "case_id": "case_001_a3_two",
                        "test_id": "a3_two",
                        "worker": "yellow",
                    },
                ],
            }

            reporter.observe_plan(client, run, plan)
            self.assertEqual(len(client.posted_pr_comments), 1)
            pr_num, start_body, used_token = client.posted_pr_comments[0]
            self.assertEqual(pr_num, "1683")
            self.assertIsNone(used_token)
            self.assertIn("lite-ci a3 流水线已启动", start_body)
            self.assertIn(
                "<!-- lite-ci:start run_id=run_a3_1 attempt=1 suite=a3 ", start_body
            )

            # Untrusted attacker spoofing PASS must be ignored.
            client.commit_comment_rows.append(
                _v3_comment(
                    "attacker",
                    run_id="run_a3_1",
                    attempt=1,
                    dispatch_id="disp_1",
                    sha=sha,
                    case_id="case_000_a3_one",
                    test_id="a3_one",
                    worker="yellow",
                    status="PASS",
                )
            )
            reporter.tick(client)
            self.assertEqual(len(client.posted_pr_comments), 1)

            # Trusted yellow worker (hitwdy) posts 1 PASS + 1 FAIL (even with unexpected lines).
            clock.advance(125.0)
            client.commit_comment_rows.extend(
                [
                    _v3_comment(
                        "hitwdy",
                        run_id="run_a3_1",
                        attempt=1,
                        dispatch_id="disp_1",
                        sha=sha,
                        case_id="case_000_a3_one",
                        test_id="a3_one",
                        worker="yellow",
                        status="PASS",
                    ),
                    _v3_comment(
                        "hitwdy",
                        run_id="run_a3_1",
                        attempt=1,
                        dispatch_id="disp_1",
                        sha=sha,
                        case_id="case_001_a3_two",
                        test_id="a3_two",
                        worker="yellow",
                        status="FAIL",
                        exit_code=1,
                        last_20_lines=["SECRET_YELLOW_LINE_MUST_NEVER_LEAK"],
                    ),
                ]
            )
            reporter.tick(client)
            self.assertEqual(len(client.posted_pr_comments), 2)
            _, result_body, _ = client.posted_pr_comments[1]
            self.assertIn("lite-ci a3 执行结果（1/2 通过）", result_body)
            self.assertIn("黄区用例仅反馈执行状态", result_body)
            self.assertNotIn("SECRET_YELLOW_LINE_MUST_NEVER_LEAK", result_body)
            self.assertNotIn("<details>", result_body)

            # Restarting reporter with same state_dir must remain strictly idempotent.
            reporter2 = GitCodePRReporter(
                tmp_path,
                zone="blue",
                result_authors={"depeng1994", "weixin_69877254", "hitwdy", "Messi8"},
                clock=clock,
                poll_interval=0.0,
            )
            reporter2.observe_plan(client, run, plan)
            reporter2.tick(client)
            self.assertEqual(len(client.posted_pr_comments), 2)

    def test_blue_a5_failure_includes_redacted_excerpt(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clock = _FakeClock(1_700_000_000.0)
            client = _FakeGitCodeClient()
            reporter = GitCodePRReporter(
                tmp_path,
                zone="blue",
                result_authors={"depeng1994", "Messi8"},
                clock=clock,
                poll_interval=0.0,
            )
            sha = "2" * 40
            run = {
                "_ci_provider": "gitcode",
                "_ci_repo": "cann/torchtitan-npu",
                "_ci_pr_number": 1684,
                "_ci_execution_sha": sha,
                "_ci_dispatch_id": "disp_2",
                "id": "run_a5_1",
                "run_attempt": 1,
            }
            plan = {
                "sha": sha,
                "attempt": 1,
                "cases": [
                    {
                        "case_id": "case_000_a5_one",
                        "test_id": "a5_one",
                        "worker": "blue",
                    },
                ],
            }
            reporter.observe_plan(client, run, plan)
            clock.advance(42.0)
            client.commit_comment_rows.append(
                _v3_comment(
                    "depeng1994",
                    run_id="run_a5_1",
                    attempt=1,
                    dispatch_id="disp_2",
                    sha=sha,
                    case_id="case_000_a5_one",
                    test_id="a5_one",
                    worker="blue",
                    status="FAIL",
                    exit_code=1,
                    last_20_lines=[
                        "File /var/lib/lite-actions/runs/r1/node0/repo/model.py",
                        "Host 10.20.30.40 path /mnt/share/users/w00952141/tok",
                        "RuntimeError: shape mismatch ```bad```",
                    ],
                )
            )
            reporter.tick(client)
            self.assertEqual(len(client.posted_pr_comments), 2)
            _, body, _ = client.posted_pr_comments[1]
            self.assertIn("lite-ci a5 执行结果（0/1 通过）", body)
            self.assertIn("RuntimeError: shape mismatch", body)
            self.assertIn("<details>", body)
            self.assertNotIn("10.20.30.40", body)
            self.assertNotIn("w00952141", body)
            self.assertIn("<repo>/model.py", body)
            self.assertIn("` ` `bad` ` `", body)

    def test_workflow_completed_early_waits_grace_then_marks_offline_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clock = _FakeClock(1_700_000_000.0)
            client = _FakeGitCodeClient()
            reporter = GitCodePRReporter(
                tmp_path,
                zone="blue",
                result_authors={"depeng1994", "hitwdy"},
                clock=clock,
                poll_interval=0.0,
            )
            sha = "3" * 40
            run = {
                "_ci_provider": "gitcode",
                "_ci_repo": "cann/torchtitan-npu",
                "_ci_pr_number": 1685,
                "_ci_execution_sha": sha,
                "_ci_dispatch_id": "disp_3",
                "id": "run_early_1",
                "run_attempt": 1,
            }
            plan = {
                "sha": sha,
                "attempt": 1,
                "cases": [
                    {
                        "case_id": "case_000_acked",
                        "test_id": "acked_case",
                        "worker": "blue",
                    },
                    {
                        "case_id": "case_001_offline",
                        "test_id": "offline_case",
                        "worker": "blue",
                    },
                ],
            }
            reporter.observe_plan(client, run, plan)
            client.commit_comment_rows.append(
                _ack_comment(
                    "depeng1994",
                    run_id="run_early_1",
                    attempt=1,
                    dispatch_id="disp_3",
                    case_id="case_000_acked",
                    worker="blue",
                )
            )
            client.wf_status = {"status": "completed", "run_attempt": 1}
            reporter.tick(client)
            self.assertEqual(len(client.posted_pr_comments), 1)
            clock.advance(20.0)
            reporter.tick(client)
            self.assertEqual(len(client.posted_pr_comments), 2)
            _, body, _ = client.posted_pr_comments[1]
            self.assertIn("⏱️ TIMEOUT", body)
            self.assertIn("❌ OFFLINE", body)

    def test_helper_formatting_and_sanitization(self):
        self.assertEqual(infer_suite([{"worker": "yellow"}]), "a3")
        self.assertEqual(infer_suite([{"worker": "blue"}]), "a5")
        self.assertEqual(
            infer_suite([{"worker": "blue"}, {"worker": "yellow"}]), "nightly"
        )
        cleaned = sanitize_public_line(
            "\x1b[31m/mnt/share/users/w00952141/x 192.168.1.5\x1b[0m"
        )
        self.assertNotIn("w00952141", cleaned)
        self.assertNotIn("192.168.1.5", cleaned)
        start = format_start_comment(
            repo="cann/torchtitan-npu",
            run_id="r1",
            attempt=1,
            suite="a3",
            sha="a" * 40,
        )
        self.assertIn("https://gitcode.com/cann/torchtitan-npu/actions/runs/r1", start)
        res = format_result_comment(
            repo="cann/torchtitan-npu",
            run_id="r1",
            attempt=1,
            suite="a3",
            sha="a" * 40,
            cases=[{"case_id": "case_000_x", "test_id": "x", "worker": "yellow"}],
            results={
                "case_000_x": {
                    "status": "PASS",
                    "exit_code": 0,
                    "cleanup_verified": True,
                    "last_20_lines": [],
                }
            },
            acked={"case_000_x"},
            elapsed_seconds=65,
        )
        self.assertIn("✅ lite-ci a3 执行结果（1/1 通过）", res)

    def test_router_blue_reports_yellow_only_gitcode_pr_run_without_admitting_local_jobs(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clock = _FakeClock(1_700_000_000.0)
            sha = "4" * 40
            run = {
                "_ci_provider": "gitcode",
                "_ci_repo": "cann/torchtitan-npu",
                "_ci_pr_number": 1686,
                "_ci_execution_sha": sha,
                "_ci_dispatch_id": "disp_r1",
                "id": "run_router_a3",
                "run_attempt": 1,
                "head_sha": sha,
                "path": ".gitcode/workflows/per_pr_alltest.yml",
                "name": "lite-ci-per-pr-alltest",
                "status": "in_progress",
                "created_at": "2026-12-26T00:00:00+00:00",
            }
            plan = {
                "schema": 3,
                "repo": "cann/torchtitan-npu",
                "workflow": "per_pr_alltest.yml",
                "run_id": "run_router_a3",
                "attempt": 1,
                "sha": sha,
                "defaults": {"worker": "", "target_pool": "", "docker": ""},
                "cases": [
                    {
                        "case_id": "case_000_a3_demo",
                        "order": 0,
                        "test_id": "a3_demo",
                        "label": "a3 demo",
                        "kind": "train",
                        "worker": "yellow",
                        "target_pool": "a3_shared_yellow",
                        "docker": None,
                        "env_vars": {},
                        "resources": {"nodes": 1, "devices_per_node": 8},
                        "execution_timeout_seconds": 3600,
                    }
                ],
            }
            plan["plan_digest"] = digest(plan)

            class _RouterFakeClient(_FakeGitCodeClient):
                def ci_request(self, r):
                    assert r["id"] == "run_router_a3"
                    return plan

            client = _RouterFakeClient()
            reporter = GitCodePRReporter(
                tmp_path,
                zone="blue",
                result_authors={"depeng1994", "hitwdy", "Messi8"},
                clock=clock,
                poll_interval=0.0,
            )

            fake_router = SimpleNamespace(
                worker="blue",
                zone="blue",
                is_test=False,
                _broker_active=False,
                deployment=None,
                client=client,
                plans={},
                pr_reporter=reporter,
                state=SimpleNamespace(has_all=lambda keys: False),
                probe_rule=lambda r: None,
                eligible=lambda r: True,
                client_for=lambda r: client,
                _admit_plan=mock.Mock(),
            )
            Router._receive_one(fake_router, run)
            self.assertEqual(len(client.posted_pr_comments), 1)
            self.assertIn("lite-ci a3 流水线已启动", client.posted_pr_comments[0][1])

            clock.advance(75.0)
            client.commit_comment_rows.append(
                _v3_comment(
                    "hitwdy",
                    run_id="run_router_a3",
                    attempt=1,
                    dispatch_id="disp_r1",
                    sha=sha,
                    case_id="case_000_a3_demo",
                    test_id="a3_demo",
                    worker="yellow",
                    status="PASS",
                )
            )
            reporter.tick(client)
            self.assertEqual(len(client.posted_pr_comments), 2)
            self.assertIn(
                "✅ lite-ci a3 执行结果（1/1 通过）", client.posted_pr_comments[1][1]
            )


if __name__ == "__main__":
    unittest.main()
