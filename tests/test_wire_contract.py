"""Fixed schema-3 wire fixture shared with the model producer; no source mirroring."""

import copy
import json
import unittest
from pathlib import Path

from ci_core import scheduler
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

    def test_case_can_name_the_share_pool_paired_with_a_private_pool(self):
        plan = json.loads(
            (
                Path(__file__).parent / "fixtures/lite_actions/schema3-plan.json"
            ).read_text()
        )
        plan["defaults"]["target_pool"] = "a5-share-blue"
        for case in plan["cases"]:
            if case["target_pool"] is not None:
                case["target_pool"] = "a5-share-blue"
        rebuilt = create_plan(
            plan["cases"],
            run_id=19,
            attempt=2,
            sha="a" * 40,
            workflow=plan["workflow"],
            defaults=plan["defaults"],
            repo=TORCHTITAN_REPO,
        )
        run = dict(id=19, run_attempt=2, head_sha="a" * 40)
        case = parse_plan(rebuilt, run, rebuilt["workflow"], repo=TORCHTITAN_REPO)[0]
        devices = list(range(8))
        pools = {
            "a5-share-blue": {
                "owner": "blue",
                "enabled": True,
                "type": "ascend-a5",
                "process_indexing": "card",
                "scheduling_mode": "lite-actions",
                "nodes": [
                    {
                        "host_id": "198.51.100.31:22",
                        "ssh": "198.51.100.31:22",
                        "node_ip": "192.0.2.31",
                        "network_interface": "eth0",
                        "machine_fingerprint": "b" * 64,
                        "occupancy_policy": "wait",
                        "device_ids": devices,
                        "allocation_groups": [{"devices": devices, "verified": True}],
                    }
                ],
                "verified_multinode_allocations": [],
            }
        }
        self.assertEqual(
            len(
                scheduler.candidates(
                    {"pool": case["target_pool"], "resources": case["resources"]},
                    pools,
                )
            ),
            1,
        )
