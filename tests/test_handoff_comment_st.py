"""A repository whose artifact storage is exhausted still hands its runs to the worker."""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ci_core.contract import digest
from ci_core.github import HANDOFF
from ci_core.github_source import read_source_artifact
from ci_core.router import Router
from tests.scenarios import Service, completed_execution, definition, write_workspace


def handoff(key, run, document):
    """The commit comment that a workflow run publishes for one of its documents."""
    encoded = base64.b64encode(json.dumps(document).encode()).decode()
    commit = run.get("_ci_platform_run_sha") or run["head_sha"]
    return {
        "sha": commit,
        "body": f"{HANDOFF} {key} {run['id']} {run['run_attempt']}\n\n{encoded}\n",
    }


class HandoffCommentST(unittest.TestCase):
    def test_run_without_artifacts_is_received_from_its_commit_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_workspace(root)
            github = Service([definition("smoke", kind="npu_smoke")], root)
            run, plan = github.runs[20], github.plans[20]
            source = {"source_sha": "a" * 40}
            # The storage quota of the repository is exhausted: the preparation job could
            # not upload its artifacts and published the same documents as commit comments.
            github.artifacts = False
            rerun = {**run, "run_attempt": 2}
            github.comments = [handoff("lite-ci-request", rerun, plan)]
            self.assertIsNone(github.ci_request(run))
            github.comments.append(handoff("lite-ci-request", run, plan))
            github.comments.append(handoff("lite-ci-source", run, source))
            self.assertEqual(github.ci_request(run), plan)
            self.assertEqual(read_source_artifact(github, run), source)
            # A run that tests the head of a pull request keeps its plan on its own commit.
            pull_run, pull_plan = github.add_run(21)
            pull_head = "b" * 40
            pull_plan = {**pull_plan, "sha": pull_head}
            pull_plan["plan_digest"] = digest(
                {k: v for k, v in pull_plan.items() if k != "plan_digest"}
            )
            pull_run = {
                **pull_run,
                "head_sha": pull_head,
                "_ci_platform_run_sha": github.runs[21]["head_sha"],
            }
            github.comments.append(handoff("lite-ci-request", pull_run, pull_plan))
            self.assertEqual(github.ci_request(pull_run), pull_plan)
            environment = {
                "LITE_ACTIONS_ALLOWED_ACTORS": "maintainer",
                "LITE_ACTIONS_STATE_DIR": "",
                "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "leases"),
            }
            with (
                patch.dict(os.environ, environment),
                github.connected(),
                patch(
                    "ci_core.router.execute",
                    side_effect=lambda case, current, **_: completed_execution(
                        root, case, current
                    ),
                ),
            ):
                router = Router(root, "blue", github, "reporter")
                try:
                    router.receive([run])
                    for _ in range(10):
                        router.pump()
                        for future, _, _ in list(router.active.values()):
                            future.result(10)
                        router.flush()
                        if github.results():
                            break
                finally:
                    router.close()
            self.assertEqual(
                [result["status"] for result in github.results()], ["PASS"]
            )
