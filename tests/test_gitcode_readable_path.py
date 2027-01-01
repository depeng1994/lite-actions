"""GitCode execution folders use PR + workflow run numbers, not the random run id."""

import unittest

from ci_core.executor import remote_task_name
from ci_core.ssh_runner import STAMP

BASE = {
    "_ci_provider": "gitcode",
    "_ci_repo": "cann/torchtitan-npu",
    "_ci_pr_number": 1631,
    "run_number": 77,
    "run_attempt": 1,
    "id": "2fabaf150c16412eaeab8441055d8262",
    "name": "Per-PR Alltest",
    "created_at": "2026-12-27T08:00:00Z",
}


class GitCodeReadablePathTests(unittest.TestCase):
    def test_name_uses_pr_and_run_number(self):
        name = remote_task_name({**BASE, "_ci_pool": "a3_shared_yellow"})
        self.assertEqual(name, "a3_torchtitan_npu_1631_77")
        self.assertTrue(STAMP.fullmatch(name))

    def test_hardware_prefix_follows_target_pool(self):
        self.assertTrue(
            remote_task_name({**BASE, "_ci_pool": "a5_shared_yellow"}).startswith(
                "a5_torchtitan_npu_1631_77"
            )
        )
        self.assertTrue(
            remote_task_name({**BASE, "_ci_pool": "a3_shared_blue"}).startswith(
                "a3_torchtitan_npu_1631_77"
            )
        )

    def test_rerun_and_test_id_stay_distinct(self):
        first = remote_task_name(BASE)
        rerun = remote_task_name({**BASE, "run_attempt": 2})
        test = remote_task_name({**BASE, "_ci_test_id": "dsv4_flash_a3_8p"})
        self.assertEqual(len({first, rerun, test}), 3)
        self.assertEqual(rerun, "torchtitan_npu_1631_77_attempt-2")
        self.assertEqual(test, "torchtitan_npu_1631_77_test-dsv4_flash_a3_8p")

    def test_non_pr_run_omits_pr_number(self):
        run = {key: value for key, value in BASE.items() if key != "_ci_pr_number"}
        self.assertEqual(remote_task_name(run), "torchtitan_npu_77")

    def test_missing_run_number_keeps_legacy_uuid_name(self):
        run = {**BASE, "run_number": None}
        name = remote_task_name(run)
        self.assertIn(BASE["id"][:24], name)
        self.assertTrue(STAMP.fullmatch(name))

    def test_names_are_distinct_across_runs_and_attempts(self):
        variants = [
            BASE,
            {**BASE, "run_number": 78},
            {**BASE, "_ci_pr_number": 1632},
            {**BASE, "run_attempt": 2},
        ]
        names = [remote_task_name(run) for run in variants]
        self.assertEqual(len(set(names)), len(variants))
        self.assertTrue(all(STAMP.fullmatch(name) for name in names))


if __name__ == "__main__":
    unittest.main()
