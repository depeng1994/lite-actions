"""Multi-repository worker and A5 multinode rootinfo fail-fast regressions."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ci_core.contract import (
    TORCHTITAN_REPO,
    VLLM_PRIVATE_REPO,
    VLLM_REPO,
    configured_repos,
    create_plan,
    normalize,
    parse_plan,
    polled_repositories,
)
from ci_core.executor import check_a5_multinode_rootinfo, task_dir
from ci_core.github import GitHubClient, MultiRepoGitHubClient
from ci_core.router import Router


def make_case(test_id, worker="yellow"):
    nodes = 4 if test_id.endswith("_32p") else 1
    defaults = dict(
        worker=worker, target_pool="a5_shared_yellow", docker="vllm-kimi-wangjinyin"
    )
    test = SimpleNamespace(
        test_name=test_id,
        test_descr="A5 smoke",
        nnodes=nodes,
        ngpu=8,
        ci_kind="npu_smoke",
        ci_overrides={},
        timeout=120,
    )
    return normalize(test, defaults, 0), defaults


class MultiRepoWorkerTests(unittest.TestCase):
    def test_migrated_torchtitan_identity_rejects_old_org(self):
        self.assertEqual(TORCHTITAN_REPO, "cann-framework/torchtitan-npu")
        with self.assertRaises(ValueError):
            GitHubClient("fake", "torchtitan-npu/torchtitan-npu")
        with patch.dict(
            os.environ, {"LITE_ACTIONS_MODEL_REPO": "bad/../repo"}, clear=True
        ):
            with self.assertRaises(ValueError):
                configured_repos()

    def test_executor_default_remains_torchtitan_under_vllm_environment(self):
        run = dict(id=7, run_attempt=1, created_at="2026-11-01T00:00:00Z")
        with patch.dict(os.environ, {"LITE_ACTIONS_MODEL_REPO": VLLM_REPO}):
            default = task_dir(run, Path("/tmp/work"))
            explicit = task_dir({**run, "_ci_repo": TORCHTITAN_REPO}, Path("/tmp/work"))
            self.assertEqual(default, explicit)
            self.assertNotEqual(
                default, task_dir({**run, "_ci_repo": VLLM_REPO}, Path("/tmp/work"))
            )

    def test_env_modes_reject_duplicate_and_unsupported(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(configured_repos(), (TORCHTITAN_REPO,))
        with patch.dict(os.environ, {"LITE_ACTIONS_MODEL_REPO": VLLM_REPO}, clear=True):
            self.assertEqual(configured_repos(), (VLLM_REPO,))
        with patch.dict(
            os.environ,
            {"LITE_ACTIONS_MODEL_REPO": "torchtitan-npu/vllm-ascend"},
            clear=True,
        ):
            self.assertEqual(configured_repos(), (VLLM_REPO,))
        with self.assertRaises(ValueError):
            GitHubClient("fake", "torchtitan-npu/vllm-ascend")
        with self.assertRaises(ValueError):
            parse_plan({}, {}, "", repo="torchtitan-npu/vllm-ascend")
        with patch.dict(
            os.environ,
            {"LITE_ACTIONS_MODEL_REPOS": TORCHTITAN_REPO + "," + VLLM_REPO},
            clear=True,
        ):
            self.assertEqual(configured_repos(), (TORCHTITAN_REPO, VLLM_REPO))
        with patch.dict(
            os.environ,
            {
                "LITE_ACTIONS_MODEL_REPOS": TORCHTITAN_REPO
                + ",torchtitan-npu/vllm-ascend"
            },
            clear=True,
        ):
            self.assertEqual(configured_repos(), (TORCHTITAN_REPO, VLLM_REPO))
        for invalid in (
            TORCHTITAN_REPO + "," + TORCHTITAN_REPO,
            VLLM_REPO + ",torchtitan-npu/vllm-ascend",
            "unknown/../x",
            "",
        ):
            with patch.dict(
                os.environ, {"LITE_ACTIONS_MODEL_REPOS": invalid}, clear=True
            ):
                with self.assertRaises(ValueError):
                    configured_repos()

    def test_private_vllm_repository_is_polled_by_blue_without_configuration(self):
        with patch.dict(
            os.environ, {"LITE_ACTIONS_MODEL_REPOS": VLLM_REPO}, clear=True
        ):
            self.assertEqual(
                polled_repositories("blue"), (VLLM_REPO, VLLM_PRIVATE_REPO)
            )
            self.assertEqual(
                polled_repositories("blue-test-id1a1"), (VLLM_REPO, VLLM_PRIVATE_REPO)
            )
            self.assertEqual(polled_repositories("yellow"), (VLLM_REPO,))
            self.assertEqual(polled_repositories(), (VLLM_REPO,))
        with patch.dict(
            os.environ,
            {"LITE_ACTIONS_MODEL_REPOS": VLLM_PRIVATE_REPO + "," + VLLM_REPO},
            clear=True,
        ):
            self.assertEqual(
                polled_repositories("blue"), (VLLM_PRIVATE_REPO, VLLM_REPO)
            )

    def test_private_repository_keeps_its_case_log_out_of_the_public_release(
        self,
    ):
        def published(repo):
            folder = tempfile.TemporaryDirectory()
            self.addCleanup(folder.cleanup)
            test = SimpleNamespace(
                test_name="smoke",
                test_descr="smoke",
                nnodes=1,
                ngpu=8,
                ci_kind="npu_smoke",
                ci_overrides={},
                timeout=90,
            )
            item = normalize(
                test,
                {"worker": "blue", "target_pool": "pool_blue", "docker": "training"},
                0,
            )
            router = Router.__new__(Router)
            router.worker = router.zone = "blue"
            router.deployment = {"address": "192.0.2.10", "state_dir": folder.name}
            router.release_logs = SimpleNamespace(
                deliver=Mock(return_value={"url": "https://example.invalid/log"})
            )
            updated = {}
            run = {
                "id": 7,
                "run_attempt": 1,
                "head_sha": "a" * 40,
                "path": ".github/workflows/smoke.yml",
                "name": "lite-ci-smoke",
                "_ci_repo": repo,
            }
            router.state = SimpleNamespace(
                read=lambda: {"key": {"run": run, "item": item, "digest": "d" * 64}},
                update=lambda key, **fields: updated.update(fields),
            )
            router.finish(
                "key", "FAIL", 1, ["failed"], True, diagnostic=(b"l" * 4096, False)
            )
            return updated["report"], router.release_logs.deliver

        report, deliver = published(VLLM_PRIVATE_REPO)
        self.assertEqual(report["attachment_status"], "unavailable")
        deliver.assert_not_called()
        report, deliver = published(VLLM_REPO)
        self.assertEqual(report["attachment_status"], "available")
        deliver.assert_called_once()

    def test_configured_repository_can_use_generic_workflow(self):
        repo = "example-org/new-model"
        with patch.dict(os.environ, {"LITE_ACTIONS_MODEL_REPOS": repo}, clear=True):
            self.assertEqual(configured_repos(), (repo,))
            self.assertEqual(GitHubClient("fake", repo).repo, repo)
            router = Router.__new__(Router)
            run = {
                "_ci_repo": repo,
                "name": "lite-ci-custom",
                "path": ".github/workflows/custom.yml",
                "event": "workflow_dispatch",
                "status": "in_progress",
            }
            self.assertTrue(router.eligible(run))
            self.assertFalse(router.eligible({**run, "name": "unrelated"}))

    def test_clients_use_repo_specific_api_and_queue_identity(self):
        first = GitHubClient("fake", TORCHTITAN_REPO)
        second = GitHubClient("fake", VLLM_REPO)
        self.assertNotEqual(first.api, second.api)
        clients = MultiRepoGitHubClient("fake", (TORCHTITAN_REPO, VLLM_REPO))
        self.assertEqual(set(clients.clients), {TORCHTITAN_REPO, VLLM_REPO})
        self.assertIs(clients.for_repo(VLLM_REPO), clients.clients[VLLM_REPO])

    def test_router_receives_two_repos_into_one_state(self):
        class FakeClient:
            def __init__(self, repo, run, plan):
                self.repo, self.run, self.plan = repo, run, plan
                self.posted = []

            def ci_request(self, run):
                return self.plan

            def send_result(self, sha, body, **kwargs):
                self.posted.append((sha, body))
                return {"id": len(self.posted)}

        class Combined:
            def __init__(self, clients):
                self.clients = clients

            def for_repo(self, repo):
                return self.clients[repo]

        sha = "a" * 40
        clients = {}
        runs = []
        for repo, event, test_id in (
            (TORCHTITAN_REPO, "pull_request", "dispatch_smoke_a5_8p"),
            (VLLM_REPO, "pull_request_target", "dispatch_smoke_a5_32p"),
        ):
            case, defaults = make_case(test_id)
            run = {
                "id": 33,
                "run_attempt": 1,
                "head_sha": sha,
                "_ci_repo": repo,
                "_ci_pr_number": 4,
                "path": ".github/workflows/lite-ci-dispatcher-smoke.yml",
                "actor": {"login": "depeng1994"},
                "event": event,
                "status": "in_progress",
                "created_at": "2026-10-31T00:00:00Z",
            }
            if repo == VLLM_REPO:
                run.update(name="lite-ci-smoke", event="workflow_dispatch")
            plan = create_plan(
                [case],
                run_id=33,
                attempt=1,
                sha=sha,
                workflow="lite-ci-dispatcher-smoke.yml",
                defaults=defaults,
                repo=repo,
            )
            clients[repo] = FakeClient(repo, run, plan)
            runs.append(run)
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch(
                    "ci_core.router.load_active_pools",
                    return_value=(
                        {"yellow": {"enabled": True}},
                        {"a5_shared_yellow": {"nodes": []}},
                        0,
                    ),
                ),
                patch.dict(
                    os.environ,
                    {
                        "LITE_ACTIONS_TORCHTITAN_ALLOWED_ACTORS": "depeng1994",
                    },
                ),
                patch.object(Router, "eligible", return_value=True),
                patch(
                    "ci_core.github_source.read_source_artifact",
                    return_value={"source_sha": sha},
                ),
                patch(
                    "ci_core.github_source.bind_request_source",
                    side_effect=lambda client, run, source: run,
                ),
                patch(
                    "ci_core.github_source.read_source",
                    return_value={"source_sha": sha},
                ),
            ):
                router = Router(Path(tmp), "yellow", Combined(clients), "depeng1994")
                try:
                    router.receive(runs)
                    stored = router.state.read()
                    self.assertEqual(len(stored), 2)
                    self.assertEqual(
                        {x["repo"] for x in stored.values()},
                        {TORCHTITAN_REPO, VLLM_REPO},
                    )
                    self.assertEqual(len(set(stored)), 2)
                    self.assertEqual(
                        {x["item"]["target_pool"] for x in stored.values()},
                        {"a5_shared_yellow"},
                    )
                    for client in clients.values():
                        self.assertEqual(len(client.posted), 1)
                finally:
                    router.close()

    def test_repo_source_paths_isolated(self):
        run = {"created_at": "2026-10-31T00:00:00Z", "id": 33, "run_attempt": 1}
        tt = task_dir({**run, "_ci_repo": TORCHTITAN_REPO}, Path("/tmp/ci"))
        vllm = task_dir({**run, "_ci_repo": VLLM_REPO}, Path("/tmp/ci"))
        self.assertNotEqual(tt, vllm)
        self.assertIn("vllm-ascend", str(vllm))


class RootinfoTests(unittest.TestCase):
    @staticmethod
    def fixture(nodes=2):
        selected = [
            {"host_id": f"node{i}", "devices": list(range(8))} for i in range(nodes)
        ]
        pools = {
            "a5_shared_yellow": {
                "type": "ascend-a5",
                "nodes": [
                    {
                        "host_id": x["host_id"],
                        "environments": {
                            "vllm-kimi-wangjinyin": {"container_id": "a" * 64}
                        },
                    }
                    for x in selected
                ],
            }
        }
        return {
            "pool": "a5_shared_yellow",
            "docker": "vllm-kimi-wangjinyin",
            "allocation": selected,
        }, pools

    def test_single_node_does_not_require_rootinfo(self):
        case, pools = self.fixture(1)
        with patch(
            "ci_core.config.execution_node",
            side_effect=AssertionError("must not be called"),
        ):
            check_a5_multinode_rootinfo(case, pools)

    def test_all_nodes_checked_and_missing_rootinfo_fails_with_remediation(self):
        case, pools = self.fixture()
        calls = []

        def fake_run(host, command, **_):
            calls.append((host, command))
            if "node1" in host:
                return SimpleNamespace(
                    returncode=1, stderr="FileNotFoundError: /etc/hccl_rootinfo.json"
                )
            return SimpleNamespace(returncode=0, stderr="")

        with (
            patch(
                "ci_core.config.execution_node",
                side_effect=lambda node, environment, **_: {
                    "ssh": node["host_id"] + "/pinned-container"
                },
            ),
            patch("ci_core.transport.run", side_effect=fake_run),
        ):
            with self.assertRaisesRegex(
                ValueError, "A5_MULTI_NODE_ROOTINFO_INVALID"
            ) as e:
                check_a5_multinode_rootinfo(case, pools)
        self.assertEqual(len(calls), 2)
        self.assertTrue(
            all("/etc/hccl_rootinfo.json" in command for _, command in calls)
        )
        self.assertTrue(all("rank_count" in command for _, command in calls))
        self.assertIn("node1", str(e.exception))
        self.assertIn("container=", str(e.exception))
        self.assertIn("FIX:", str(e.exception))

    def test_valid_all_nodes_pass(self):
        case, pools = self.fixture(4)
        with (
            patch(
                "ci_core.config.execution_node",
                side_effect=lambda node, environment, **_: {
                    "ssh": node["host_id"] + "/pinned-container"
                },
            ),
            patch(
                "ci_core.transport.run",
                return_value=SimpleNamespace(returncode=0, stderr=""),
            ) as run,
        ):
            check_a5_multinode_rootinfo(case, pools)
        self.assertEqual(run.call_count, 4)


if __name__ == "__main__":
    unittest.main()
