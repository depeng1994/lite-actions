"""Fixed schema-3 wire fixture shared with the model producer; no source mirroring."""

import copy
import json
import unittest
from pathlib import Path

from ci_core.contract import TORCHTITAN_REPO, create_plan, parse_plan


class WireContractTests(unittest.TestCase):
    def test_model_fixture_is_accepted_and_digest_is_stable(self):
        plan = json.loads(
            (
                Path(__file__).parent / "fixtures/lite_actions/schema3-plan.json"
            ).read_text()
        )
        run = dict(id=19, run_attempt=2, head_sha="a" * 40)
        self.assertEqual(
            parse_plan(plan, run, plan["workflow"], repo=TORCHTITAN_REPO), plan["cases"]
        )
        self.assertEqual(
            create_plan(
                plan["cases"],
                run_id=19,
                attempt=2,
                sha="a" * 40,
                workflow=plan["workflow"],
                defaults=plan["defaults"],
                repo=TORCHTITAN_REPO,
            ),
            plan,
        )
        changed = copy.deepcopy(plan)
        changed["cases"][1]["execution_timeout_seconds"] += 1
        with self.assertRaisesRegex(ValueError, "digest"):
            parse_plan(changed, run, plan["workflow"], repo=TORCHTITAN_REPO)

    def test_plan_image_stays_inside_the_source_and_needs_a_docker_name(self):
        plan = json.loads(
            (
                Path(__file__).parent / "fixtures/lite_actions/schema3-plan.json"
            ).read_text()
        )
        run = dict(id=19, run_attempt=2, head_sha="a" * 40)
        identity = dict(
            run_id=19,
            attempt=2,
            sha="a" * 40,
            workflow=plan["workflow"],
            defaults=plan["defaults"],
        )
        # A Dockerfile of the source is built; one that leaves the source is refused.
        for image, error in (
            ({"dockerfile": "Dockerfile.model"}, None),
            (
                {
                    "dockerfile": "Dockerfile.model",
                    "context": ".",
                    "build_args": {"SOC_VERSION": "ascend950dt_9582"},
                    "reference": "10.200.0.209:5000/team/vllm-ascend",
                    "mounts": ["/models", "/datasets"],
                },
                None,
            ),
            ({"context": "."}, "invalid plan image"),
            ({"dockerfile": "../Dockerfile"}, "invalid plan image"),
            ({"dockerfile": "Dockerfile", "mounts": ["models"]}, "invalid plan image"),
            (
                {"dockerfile": "Dockerfile", "build_args": {"A B": "x"}},
                "invalid plan image",
            ),
        ):
            with self.subTest(image=image):
                if error is None:
                    built = create_plan(
                        plan["cases"], repo=TORCHTITAN_REPO, image=image, **identity
                    )
                    self.assertEqual(
                        parse_plan(built, run, built["workflow"], repo=TORCHTITAN_REPO),
                        built["cases"],
                    )
                else:
                    with self.assertRaisesRegex(ValueError, error):
                        create_plan(
                            plan["cases"], repo=TORCHTITAN_REPO, image=image, **identity
                        )
        nameless = copy.deepcopy(plan["cases"])
        nameless[0]["docker"] = None
        with self.assertRaisesRegex(ValueError, "requires a docker name"):
            create_plan(
                nameless,
                repo=TORCHTITAN_REPO,
                image={"dockerfile": "Dockerfile.model"},
                **identity,
            )
