"""RFC #19 AU-10/11/13/14: integration contracts without production systemctl."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import unified_router
from auto_update.update import _run, exclusive
from auto_update.update_log import record
from ci_core.contract import PR_SMOKE_WORKFLOW, SELF_REPO
from ci_core.router import Router
from ci_core.self_smoke import prepare_pr, prepare_pr_cleanup
from ci_core.test_broker import BrokerClient
from ci_core.test_supervisor import TestSupervisor
from tests.test_auto_update_version_switch import checkout, settings
from tests.test_supervisor_fault_injection import FakeGitHubClient

ROOT = Path(__file__).resolve().parents[1]


class IntegrationTests(unittest.TestCase):
    def test_au10_exclusive_lock_and_idempotent_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "exclusive.lock"
            with exclusive(path):
                with self.assertRaisesRegex(Exception, "update_already_running"):
                    with exclusive(path):
                        pass
            with exclusive(path):
                pass
            root = Path(tmp)
            version, sha = checkout(root, "idempotent")
            with (
                patch(
                    "auto_update.update.current_release", return_value=(version, sha)
                ),
                patch("auto_update.update.check_source", return_value=sha),
                patch("auto_update.update.stop_worker") as stopped,
            ):
                self.assertEqual(_run(settings(root)), 0)
                stopped.assert_not_called()

    def test_update_waits_for_pr_deploy_and_broker_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, old_sha = checkout(root, "running")
            new, new_sha = checkout(root, "candidate")
            (root / "current").symlink_to(old)
            config = settings(root)
            plan_env = {
                "GITHUB_REPOSITORY": SELF_REPO,
                "GITHUB_RUN_ID": "45765918150",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": old_sha,
                "PR_NUMBER": "64",
                "PR_HEAD_SHA": "a" * 40,
                "SELF_SMOKE_PROFILE": "blue-only",
            }
            plan = prepare_pr({**plan_env, "SELF_SMOKE_PLAN": str(root / "plan.json")})
            cleanup = prepare_pr_cleanup(
                {**plan_env, "SELF_SMOKE_PLAN": str(root / "cleanup.json")}
            )
            run = {
                "id": plan["run_id"],
                "run_attempt": plan["attempt"],
                "head_sha": old_sha,
                "name": "lite-ci-pr-smoke",
                "path": f".github/workflows/{PR_SMOKE_WORKFLOW}",
                "status": "in_progress",
                "_ci_repo": SELF_REPO,
                "_ci_pr_number": 64,
            }
            client = FakeGitHubClient(head_sha=plan_env["PR_HEAD_SHA"])
            cleanup_requested = False
            client.running_workflows = lambda: [run]
            client.ci_request = lambda run: plan
            client.ci_cleanup_request = lambda run: (
                cleanup if cleanup_requested else None
            )

            preparing = threading.Event()
            allow_deploy = threading.Event()
            sockets = []
            routers = []
            stop, start = Mock(), Mock()
            now = 0

            def prepare_code(_client, _run, _lifecycle, code_dir):
                preparing.set()
                if not allow_deploy.wait(10):
                    raise TimeoutError("test did not release the PR deployment")
                code_dir.mkdir(parents=True, exist_ok=True)

            def launch_test_worker(_record, *, broker_sock, **kwargs):
                sockets.append(broker_sock)
                return {"pid": os.getpid(), "skip_ready_check": True}

            def supervisor(**kwargs):
                return TestSupervisor(
                    **kwargs,
                    runtime_root=root / "rt",
                    worktree_root=root / "worktrees",
                    code_preparer=prepare_code,
                    launcher=launch_test_worker,
                    stopper=lambda _worker, _record: None,
                    alive_checker=lambda _record: True,
                    enforce_peercred=False,
                )

            def router_factory(*args, **kwargs):
                worker = Router(*args, **kwargs)
                routers.append(worker)
                return worker

            def finish_active_job():
                ((future, _, _),) = routers[0].active.values()
                future.result(timeout=10)

            def assert_deferred():
                self.assertEqual(_run(config), 0)
                stop.assert_not_called()
                self.assertEqual((root / "current").resolve(), old)

            def during_deploy():
                try:
                    self.assertTrue(preparing.wait(10))
                    assert_deferred()
                finally:
                    allow_deploy.set()
                finish_active_job()

            def between_cases():
                nonlocal cleanup_requested
                self.assertFalse(routers[0].active)
                broker = BrokerClient(sockets[0])
                target = plan["cases"][0]["lifecycle"]["target_worker"]
                self.assertEqual(broker.hello()["worker_id"], target)
                assert_deferred()
                self.assertEqual(broker.hello()["worker_id"], target)
                cleanup_requested = True

            def after_cleanup():
                self.assertFalse(sockets[0].exists())
                self.assertEqual(_run(config), 0)
                stop.assert_called_once_with(config.unit)
                start.assert_called_once_with(config.unit)
                self.assertEqual((root / "current").resolve(), new)
                raise KeyboardInterrupt

            polls = iter(
                (during_deploy, between_cases, finish_active_job, after_cleanup)
            )

            def advance_poll(_seconds):
                nonlocal now
                next(polls)()
                now += 61
                return False

            with (
                patch.dict(
                    os.environ,
                    {
                        "LITE_ACTIONS_READY_FILE": str(config.ready_file),
                        "LITE_ACTIONS_AGENT_LOCK": str(root / "agent.lock"),
                        "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "resources"),
                        "LITE_ACTIONS_RESULT_AUTHOR": "depeng1994",
                        "LITE_ACTIONS_PR_MAINTAINERS": "depeng1994",
                    },
                    clear=True,
                ),
                patch.object(sys, "argv", ["unified_router.py", "--worker-id", "blue"]),
                patch.object(signal, "signal"),
                patch.object(os, "umask"),
                patch.multiple(
                    unified_router,
                    time=SimpleNamespace(monotonic=lambda: now),
                    threading=SimpleNamespace(Event=lambda: Mock(wait=advance_poll)),
                    polled_repositories=lambda worker: (SELF_REPO,),
                    deployment=lambda _worker: (
                        "blue",
                        {
                            "state_dir": str(root / "worker"),
                            "case_environments": {},
                            "address": "192.0.2.10",
                        },
                    ),
                    authorization=lambda: "fixture",
                    GitHubClient=lambda *args, **kwargs: client,
                    Router=router_factory,
                ),
                patch("ci_core.test_supervisor.TestSupervisor", side_effect=supervisor),
                patch("ci_core.router.progress", return_value=1),
                patch("ci_core.router.post") as post,
                patch.multiple(
                    "auto_update.update",
                    check_source=lambda *_: new_sha,
                    stage_source=lambda *_: new,
                    _validate_candidate=lambda _: None,
                    prepare_release=lambda *_: new,
                    stop_worker=stop,
                    start_worker=start,
                    wait_ready=lambda *args, **kwargs: (
                        1001,
                        time.monotonic() - kwargs["switch_time"],
                        time.monotonic() - kwargs["switch_time"] + 0.01,
                    ),
                ),
            ):
                try:
                    unified_router.main()
                finally:
                    if sockets and sockets[0].exists():
                        target = plan["cases"][0]["lifecycle"]["target_worker"]
                        routers[0].supervisor.cleanup_worker(target)

            self.assertEqual(
                [
                    (call.args[2]["kind"], call.args[3]["status"])
                    for call in post.call_args_list
                ],
                [("test_worker_deploy", "PASS"), ("test_worker_cleanup", "PASS")],
            )
            events = [
                json.loads(line)["event"]
                for line in config.log_file.read_text().splitlines()
            ]
            self.assertEqual(events, ["DEFERRED_BUSY", "DEFERRED_BUSY", "UPDATED"])

    def test_au13_bootstrap_pins_source_and_new_install_will_load_next(self):
        script = (ROOT / "auto_update/bootstrap.sh").read_text()
        self.assertIn('readlink -f "$ROOT/current"', script)
        self.assertIn('cd "$code_dir"', script)
        self.assertIn(
            'configured_python="$(printenv LITE_ACTIONS_UPDATE_PYTHON || true)"', script
        )
        self.assertIn('exec "$PYTHON" -u -m auto_update.update', script)
        self.assertIn("for name in python3 python3.11 python3.12", script)
        self.assertNotIn("kill -9", script)

    def test_au14_install_logging_timer_and_genericity(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "management" / "updates.jsonl"
            record(
                p,
                "UPDATED",
                old_sha="a" * 40,
                target_sha="b" * 40,
                switch_to_start_ms=12,
            )
            rows = p.read_text().splitlines()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0])["switch_to_start_ms"], 12)
            self.assertEqual(p.stat().st_mode & 0o777, 0o644)
        for shell in ("auto_update/bootstrap.sh", "scripts/install_auto_update.sh"):
            subprocess.run(["bash", "-n", str(ROOT / shell)], check=True)
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/install_auto_update.sh"), "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--worker-unit", result.stdout)
        timer = (ROOT / "deploy/lite-actions-auto-update.timer").read_text()
        self.assertIn("OnUnitInactiveSec=3min", timer)
        self.assertIn("AccuracySec=10s", timer)
        paths = [
            ROOT / "auto_update" / p
            for p in (
                "check_source.py",
                "update.py",
                "version_switch.py",
                "update_log.py",
            )
        ]
        for path in paths:
            text = path.read_text().lower()
            self.assertNotIn("blue", text)
            self.assertNotIn("yellow", text)

    def test_worker_setup_failure_rolls_back_without_permanently_blocking_sha(
        self,
    ):
        from auto_update.version_switch import SwitchError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, _ = checkout(root, "old")
            new, new_sha = checkout(root, "candidate")
            (root / "current").symlink_to(old)
            stage = root / "staging" / "candidate"
            stage.mkdir(parents=True)
            cfg = settings(root)
            cfg.state_dir.mkdir()

            def restore(root_arg, old_arg, unit, ready_file):
                from auto_update.version_switch import switch_current

                switch_current(root_arg, old_arg)
                return "old_ready"

            with (
                patch("auto_update.update.check_source", return_value=new_sha),
                patch("auto_update.update.stage_source", return_value=stage),
                patch("auto_update.update._validate_candidate"),
                patch("auto_update.update.prepare_release", return_value=new),
                patch("auto_update.update.stop_worker"),
                patch("auto_update.update.start_worker"),
                patch(
                    "auto_update.update.wait_ready",
                    side_effect=SwitchError("worker_not_active"),
                ),
                patch("auto_update.update.restore_old", side_effect=restore),
            ):
                self.assertEqual(_run(cfg), 3)
            self.assertEqual((root / "current").resolve(), old)
            self.assertFalse((cfg.state_dir / "blocked.json").exists())
            txn = json.loads((cfg.state_dir / "transaction.json").read_text())
            self.assertEqual(txn["phase"], "ROLLED_BACK")

    def test_candidate_failure_still_permanently_blocks_sha(self):
        from auto_update.version_switch import SwitchError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, old_sha = checkout(root, "old")
            new, new_sha = checkout(root, "candidate")
            (root / "current").symlink_to(old)
            stage = root / "staging" / "candidate"
            stage.mkdir(parents=True)
            cfg = settings(root)
            cfg.state_dir.mkdir()
            with (
                patch("auto_update.update.check_source", return_value=new_sha),
                patch("auto_update.update.stage_source", return_value=stage),
                patch("auto_update.update._validate_candidate"),
                patch("auto_update.update.prepare_release", return_value=new),
                patch("auto_update.update.stop_worker"),
                patch("auto_update.update.start_worker"),
                patch(
                    "auto_update.update.wait_ready",
                    side_effect=SwitchError("candidate_runtime_invalid"),
                ),
                patch("auto_update.update.restore_old", return_value="old_ready"),
            ):
                self.assertEqual(_run(cfg), 3)
            blocked = json.loads((cfg.state_dir / "blocked.json").read_text())
            self.assertEqual(blocked["sha"], new_sha)

    def _run_upgrade_drain_scenario(
        self, root: Path, *, drain_timeout: float, release_during_drain: bool
    ):
        from dataclasses import replace

        from ci_core.self_smoke import CPU_TITLE, SELF_WORKFLOW
        from ci_core.self_smoke import prepare as prepare_self
        from ci_core.worker_activity import upgrade_lock, upgrade_requested

        old, old_sha = checkout(root, "old")
        new, new_sha = checkout(root, "new")
        (root / "current").symlink_to(old)
        cfg = replace(settings(root), drain_timeout=drain_timeout)
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        worker_state_dir = root / "worker"

        # Two queued cpu-only self-smoke runs on the 1-slot light executor:
        # 9001 starts running immediately while 9002 remains QUEUED in SQLite.
        runs = [
            {
                "id": 9001,
                "run_attempt": 1,
                "head_sha": old_sha,
                "name": "lite-ci-self-smoke",
                "display_title": CPU_TITLE,
                "path": f".github/workflows/{SELF_WORKFLOW}",
                "status": "in_progress",
                "_ci_repo": SELF_REPO,
            },
            {
                "id": 9002,
                "run_attempt": 1,
                "head_sha": old_sha,
                "name": "lite-ci-self-smoke",
                "display_title": CPU_TITLE,
                "path": f".github/workflows/{SELF_WORKFLOW}",
                "status": "in_progress",
                "_ci_repo": SELF_REPO,
            },
        ]
        plans = {
            r["id"]: prepare_self(
                {
                    "GITHUB_REPOSITORY": SELF_REPO,
                    "GITHUB_RUN_ID": str(r["id"]),
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": old_sha,
                    "SELF_SMOKE_PROFILE": "cpu-only",
                    "SELF_SMOKE_PLAN": str(root / f"plan-{r['id']}.json"),
                }
            )
            for r in runs
        }

        client = FakeGitHubClient(head_sha=old_sha)
        client.running_workflows = lambda: list(runs)
        client.ci_request = lambda run: plans[run["id"]]
        client.workflow_status = lambda _rid: {"status": "in_progress"}

        task1_started = threading.Event()
        allow_task1_finish = threading.Event()
        task2_started_on_old = threading.Event()
        stop_requested = threading.Event()
        executed_old: list[int] = []
        posted: list[tuple[int, str]] = []
        worker_exc: list[BaseException] = []
        wake_ref: list[threading.Event] = []

        def fake_execute(self_router, key, case, lease, cancel_event, preflight):
            run_id = int(self_router.state.get(key)["run"]["id"])
            executed_old.append(run_id)
            if run_id == 9001:
                task1_started.set()
                if not allow_task1_finish.wait(10):
                    raise TimeoutError("task_1 was never released")
            elif run_id == 9002:
                task2_started_on_old.set()
            self_router.finish(key, "PASS", 0, [f"ok {run_id}"], True)

        def fake_post(_client, run, _item, report_obj, *_args, **_kwargs):
            posted.append((int(run["id"]), report_obj["status"]))

        orig_event = threading.Event

        class StoppableEvent:
            def __init__(self):
                self._ev = orig_event()
                wake_ref.append(self._ev)

            def set(self):
                self._ev.set()

            def clear(self):
                self._ev.clear()

            def is_set(self):
                return self._ev.is_set()

            def wait(self, timeout=None):
                if stop_requested.is_set():
                    raise KeyboardInterrupt
                res = self._ev.wait(timeout)
                if stop_requested.is_set():
                    raise KeyboardInterrupt
                return res

        def fake_stop_worker(_unit):
            stop_requested.set()
            for ev in wake_ref:
                ev.set()
            worker_thread.join(timeout=10)
            self.assertFalse(worker_thread.is_alive(), "worker thread did not stop")

        start_mock = Mock()

        def run_worker():
            try:
                unified_router.main()
            except BaseException as exc:  # pragma: no cover - surfaced below
                worker_exc.append(exc)

        with (
            patch.dict(
                os.environ,
                {
                    "LITE_ACTIONS_READY_FILE": str(cfg.ready_file),
                    "LITE_ACTIONS_AGENT_LOCK": str(root / "agent.lock"),
                    "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "resources"),
                    "LITE_ACTIONS_RESULT_AUTHOR": "depeng1994",
                    "LITE_ACTIONS_POLL_SECONDS": "15",
                },
                clear=True,
            ),
            patch.object(sys, "argv", ["unified_router.py", "--worker-id", "blue"]),
            patch.object(signal, "signal"),
            patch.object(os, "umask"),
            patch.multiple(
                unified_router,
                threading=SimpleNamespace(Event=StoppableEvent),
                polled_repositories=lambda _worker: (SELF_REPO,),
                deployment=lambda _worker: (
                    "blue",
                    {
                        "state_dir": str(worker_state_dir),
                        "case_environments": {},
                        "address": "192.0.2.10",
                    },
                ),
                authorization=lambda: "fixture",
                GitHubClient=lambda *args, **kwargs: client,
            ),
            patch.object(Router, "work", fake_execute),
            patch("ci_core.router.progress", return_value=1),
            patch("ci_core.router.post", side_effect=fake_post),
            patch.multiple(
                "auto_update.update",
                check_source=lambda *_: new_sha,
                stage_source=lambda *_: new,
                _validate_candidate=lambda _: None,
                prepare_release=lambda *_: new,
                stop_worker=fake_stop_worker,
                start_worker=start_mock,
                wait_ready=lambda *args, **kwargs: (2002, 0.05, 0.06),
            ),
        ):
            worker_thread = threading.Thread(target=run_worker, daemon=True)
            worker_thread.start()
            self.assertTrue(task1_started.wait(10), "task_1 did not start")

            updater_rc: list[int] = []

            def run_updater():
                updater_rc.append(_run(cfg))

            updater_thread = threading.Thread(target=run_updater, daemon=True)
            updater_thread.start()

            deadline = time.monotonic() + 5.0
            locked = False
            while time.monotonic() < deadline:
                with upgrade_lock(cfg.ready_file) as ulock:
                    if upgrade_requested(ulock):
                        locked = True
                        break
                time.sleep(0.02)
            self.assertTrue(locked, "updater did not acquire upgrade.lock")

            if release_during_drain:
                allow_task1_finish.set()
                updater_thread.join(timeout=10)
                self.assertFalse(updater_thread.is_alive(), "updater thread hung")
                worker_thread.join(timeout=10)
                self.assertFalse(worker_thread.is_alive(), "worker thread hung")
            else:
                # Let drain_timeout expire while task_1 is still running; verify
                # task_2 stayed frozen during drain and resumes right after DEFERRED_BUSY.
                updater_thread.join(timeout=10)
                self.assertFalse(updater_thread.is_alive(), "updater thread hung")
                self.assertFalse(task2_started_on_old.is_set())
                allow_task1_finish.set()
                self.assertTrue(
                    task2_started_on_old.wait(10),
                    "old worker stayed frozen after DEFERRED_BUSY",
                )
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and len(posted) < 2:
                    time.sleep(0.05)
                stop_requested.set()
                for ev in wake_ref:
                    ev.set()
                worker_thread.join(timeout=10)
                self.assertFalse(worker_thread.is_alive(), "worker thread hung")

        self.assertEqual(worker_exc, [])
        self.assertEqual(updater_rc, [0])
        events = [json.loads(line) for line in cfg.log_file.read_text().splitlines()]
        return {
            "root": root,
            "old": old,
            "new": new,
            "worker_state_dir": worker_state_dir,
            "executed_old": executed_old,
            "posted": posted,
            "events": events,
            "start_mock": start_mock,
            "client": client,
        }

    def test_st_upgrade_freezes_admission_drains_inflight_and_resumes_queued_after_restart(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            res = self._run_upgrade_drain_scenario(
                root, drain_timeout=10.0, release_during_drain=True
            )
            # Old worker finished only task_1 and froze task_2 instead of starving the upgrade.
            self.assertEqual(res["executed_old"], [9001])
            self.assertEqual(res["posted"], [(9001, "PASS")])
            self.assertEqual([e["event"] for e in res["events"]], ["UPDATED"])
            self.assertIn("drain_wait_ms", res["events"][0])
            self.assertEqual((res["root"] / "current").resolve(), res["new"])
            res["start_mock"].assert_called_once()

            # New worker instance resumes task_2 directly from SQLite QUEUED state after restart.
            resumed: list[int] = []

            def fake_execute_new(
                self_router, key, case, lease, cancel_event, preflight
            ):
                run_id = int(self_router.state.get(key)["run"]["id"])
                resumed.append(run_id)
                self_router.finish(key, "PASS", 0, [f"resumed {run_id}"], True)

            new_posted: list[tuple[int, str]] = []
            with (
                patch.dict(
                    os.environ,
                    {
                        "LITE_ACTIONS_STATE_DIR": str(res["worker_state_dir"]),
                        "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(
                            res["root"] / "resources"
                        ),
                    },
                    clear=False,
                ),
                patch.object(Router, "work", fake_execute_new),
                patch("ci_core.router.progress", return_value=1),
                patch(
                    "ci_core.router.post",
                    side_effect=lambda _c, r, _i, rep, *a, **kw: new_posted.append(
                        (int(r["id"]), rep["status"])
                    ),
                ),
            ):
                new_router = Router(
                    ROOT,
                    "blue",
                    res["client"],
                    "depeng1994",
                    deployment_config={
                        "state_dir": str(res["worker_state_dir"]),
                        "case_environments": {},
                        "address": "192.0.2.10",
                    },
                )
                try:
                    queued_keys = list(new_router.state.read_active(phases={"QUEUED"}))
                    self.assertEqual(len(queued_keys), 1)
                    new_router.pump()
                    for fut, _, _ in list(new_router.active.values()):
                        fut.result(timeout=10)
                    new_router.pump()
                    new_router.flush()
                finally:
                    new_router.close()
            self.assertEqual(resumed, [9002])
            self.assertEqual(new_posted, [(9002, "PASS")])

    def test_st_upgrade_drain_timeout_releases_lock_and_unfreezes_queued_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            res = self._run_upgrade_drain_scenario(
                root, drain_timeout=0.3, release_during_drain=False
            )
            # Drain timed out cleanly with DEFERRED_BUSY, released upgrade.lock, and
            # the old worker automatically resumed and completed queued task_2.
            self.assertEqual([e["event"] for e in res["events"]], ["DEFERRED_BUSY"])
            self.assertEqual((res["root"] / "current").resolve(), res["old"])
            self.assertEqual(res["executed_old"], [9001, 9002])
            self.assertEqual(res["posted"], [(9001, "PASS"), (9002, "PASS")])

    def test_st_upgrade_succeeds_during_slow_idle_poll_without_deferred_busy(self):
        from dataclasses import replace

        from ci_core.self_smoke import CPU_TITLE, SELF_WORKFLOW
        from ci_core.self_smoke import prepare as prepare_self

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            old, old_sha = checkout(root, "old")
            new, new_sha = checkout(root, "new")
            (root / "current").symlink_to(old)
            cfg = replace(settings(root), drain_timeout=0)
            cfg.state_dir.mkdir(parents=True, exist_ok=True)
            worker_state_dir = root / "worker"

            run = {
                "id": 9101,
                "run_attempt": 1,
                "head_sha": old_sha,
                "name": "lite-ci-self-smoke",
                "display_title": CPU_TITLE,
                "path": f".github/workflows/{SELF_WORKFLOW}",
                "status": "in_progress",
                "_ci_repo": SELF_REPO,
            }
            plan = prepare_self(
                {
                    "GITHUB_REPOSITORY": SELF_REPO,
                    "GITHUB_RUN_ID": "9101",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_SHA": old_sha,
                    "SELF_SMOKE_PROFILE": "cpu-only",
                    "SELF_SMOKE_PLAN": str(root / "plan-9101.json"),
                }
            )
            poll_entered = threading.Event()
            allow_poll_finish = threading.Event()
            stop_requested = threading.Event()
            executed_old: list[int] = []
            worker_exc: list[BaseException] = []
            wake_ref: list[threading.Event] = []

            def slow_running_workflows():
                poll_entered.set()
                allow_poll_finish.wait(10)
                return [run]

            client = FakeGitHubClient(head_sha=old_sha)
            client.running_workflows = slow_running_workflows
            client.ci_request = lambda _r: plan
            client.workflow_status = lambda _rid: {"status": "in_progress"}

            orig_event = threading.Event

            class StoppableEvent:
                def __init__(self):
                    self._ev = orig_event()
                    wake_ref.append(self._ev)

                def set(self):
                    self._ev.set()

                def clear(self):
                    self._ev.clear()

                def is_set(self):
                    return self._ev.is_set()

                def wait(self, timeout=None):
                    if stop_requested.is_set():
                        raise KeyboardInterrupt
                    res = self._ev.wait(timeout)
                    if stop_requested.is_set():
                        raise KeyboardInterrupt
                    return res

            def fake_stop_worker(_unit):
                stop_requested.set()
                allow_poll_finish.set()
                for ev in wake_ref:
                    ev.set()
                worker_thread.join(timeout=10)
                self.assertFalse(worker_thread.is_alive(), "worker thread did not stop")

            def run_worker():
                try:
                    unified_router.main()
                except BaseException as exc:  # pragma: no cover - surfaced below
                    worker_exc.append(exc)

            with (
                patch.dict(
                    os.environ,
                    {
                        "LITE_ACTIONS_READY_FILE": str(cfg.ready_file),
                        "LITE_ACTIONS_AGENT_LOCK": str(root / "agent.lock"),
                        "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(root / "resources"),
                        "LITE_ACTIONS_RESULT_AUTHOR": "depeng1994",
                        "LITE_ACTIONS_POLL_SECONDS": "15",
                    },
                    clear=True,
                ),
                patch.object(sys, "argv", ["unified_router.py", "--worker-id", "blue"]),
                patch.object(signal, "signal"),
                patch.object(os, "umask"),
                patch.multiple(
                    unified_router,
                    threading=SimpleNamespace(Event=StoppableEvent),
                    polled_repositories=lambda _worker: (SELF_REPO,),
                    deployment=lambda _worker: (
                        "blue",
                        {
                            "state_dir": str(worker_state_dir),
                            "case_environments": {},
                            "address": "192.0.2.10",
                        },
                    ),
                    authorization=lambda: "fixture",
                    GitHubClient=lambda *args, **kwargs: client,
                ),
                patch.object(
                    Router,
                    "work",
                    lambda self_r, key, *a: executed_old.append(
                        int(self_r.state.get(key)["run"]["id"])
                    ),
                ),
                patch("ci_core.router.progress", return_value=1),
                patch("ci_core.router.post"),
                patch.multiple(
                    "auto_update.update",
                    check_source=lambda *_: new_sha,
                    stage_source=lambda *_: new,
                    _validate_candidate=lambda _: None,
                    prepare_release=lambda *_: new,
                    stop_worker=fake_stop_worker,
                    start_worker=Mock(),
                    wait_ready=lambda *args, **kwargs: (2003, 0.05, 0.06),
                ),
            ):
                worker_thread = threading.Thread(target=run_worker, daemon=True)
                worker_thread.start()
                self.assertTrue(poll_entered.wait(10), "idle poll did not start")
                # Even with drain_timeout=0 while idle worker is mid-poll_external(),
                # activity.lock is NOT held -> updater upgrades immediately without DEFERRED_BUSY,
                # and the newly discovered run 9101 is NOT launched by the old worker.
                self.assertEqual(_run(cfg), 0)

            self.assertEqual(worker_exc, [])
            self.assertEqual(executed_old, [])
            events = [
                json.loads(line)["event"]
                for line in cfg.log_file.read_text().splitlines()
            ]
            self.assertEqual(events, ["UPDATED"])
            self.assertEqual((root / "current").resolve(), new)

    def test_st_upgrade_drain_clears_production_waiters_and_allows_test_worker_cleanup(
        self,
    ):
        from ci_core.resources import PhysicalResourceCoordinator, ResourceBusy

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            coord_root = root / "resources"
            client = FakeGitHubClient(head_sha="a" * 40)
            with patch.dict(
                os.environ,
                {
                    "LITE_ACTIONS_STATE_DIR": str(root / "worker"),
                    "LITE_ACTIONS_RESOURCE_LOCK_ROOT": str(coord_root),
                },
                clear=False,
            ):
                router = Router(
                    ROOT,
                    "blue",
                    client,
                    "depeng1994",
                    deployment_config={
                        "state_dir": str(root / "worker"),
                        "case_environments": {},
                        "address": "192.0.2.10",
                    },
                )
                try:
                    coord = router.coordinator
                    self.assertIsInstance(coord, PhysicalResourceCoordinator)
                    alloc = [{"host_id": "10.0.0.1:22", "devices": list(range(8))}]
                    res_keys = [("10.0.0.1:22", d) for d in range(8)]
                    coord.register_production_waiter(
                        "prod-wait-key",
                        owner_worker="blue",
                        pool="a3_shared_blue",
                        resources=res_keys,
                    )
                    # Before drain, Test Worker is blocked by PRODUCTION_PRIORITY.
                    with self.assertRaises(ResourceBusy):
                        coord.acquire(
                            alloc,
                            owner_worker="blue-test-id1a1",
                            pool="a3_shared_blue",
                            is_production=False,
                            task_key="tw-task",
                        )
                    # Queue a cleanup item alongside a normal probe item; while frozen,
                    # production waiters are cleared and ONLY test_worker_cleanup launches.
                    cleanup_plan = prepare_pr_cleanup(
                        {
                            "GITHUB_REPOSITORY": SELF_REPO,
                            "GITHUB_RUN_ID": "45765918151",
                            "GITHUB_RUN_ATTEMPT": "1",
                            "GITHUB_SHA": "a" * 40,
                            "PR_NUMBER": "64",
                            "PR_HEAD_SHA": "b" * 40,
                            "SELF_SMOKE_PROFILE": "blue-only",
                            "SELF_SMOKE_PLAN": str(root / "cleanup.json"),
                        }
                    )
                    cleanup_run = {
                        "id": cleanup_plan["run_id"],
                        "run_attempt": 1,
                        "head_sha": "a" * 40,
                        "name": "lite-ci-pr-smoke",
                        "path": f".github/workflows/{PR_SMOKE_WORKFLOW}",
                        "status": "in_progress",
                        "_ci_repo": SELF_REPO,
                    }
                    probe_run = {
                        "id": 9202,
                        "run_attempt": 1,
                        "head_sha": "a" * 40,
                        "name": "lite-ci-probe",
                        "path": ".github/workflows/probe.yml",
                        "status": "in_progress",
                        "_ci_repo": SELF_REPO,
                    }
                    router.state.admit(
                        [
                            (
                                "cleanup-key",
                                {
                                    "phase": "QUEUED",
                                    "repo": SELF_REPO,
                                    "run": cleanup_run,
                                    "item": cleanup_plan["cases"][0],
                                    "digest": cleanup_plan["plan_digest"],
                                    "defaults": cleanup_plan["defaults"],
                                    "queued_at": time.time(),
                                    "admitted_at": time.time(),
                                    "ready_at": time.time(),
                                },
                            )
                        ]
                    )
                    router.state.admit(
                        [
                            (
                                "probe-key",
                                {
                                    "phase": "QUEUED",
                                    "repo": SELF_REPO,
                                    "run": probe_run,
                                    "item": {
                                        "case_id": "case_probe",
                                        "test_id": "t_probe",
                                        "label": "probe",
                                        "worker": "blue",
                                        "kind": "worker_probe",
                                        "target_pool": "",
                                        "order": 0,
                                    },
                                    "digest": "d-probe",
                                    "defaults": {},
                                    "queued_at": time.time(),
                                    "admitted_at": time.time(),
                                    "ready_at": time.time(),
                                },
                            )
                        ]
                    )
                    launched: list[str] = []
                    with patch.object(
                        router,
                        "work",
                        side_effect=lambda key, *a: (
                            launched.append(key),
                            router.finish(key, "PASS", 0, ["ok"], True),
                        ),
                    ):
                        router.admit_new = False
                        router.pump()
                        for fut, _, _ in list(router.active.values()):
                            fut.result(timeout=10)
                        router.pump()

                    # Production waiter was cleared -> Test Worker lease succeeds cleanly!
                    lease = coord.acquire(
                        alloc,
                        owner_worker="blue-test-id1a1",
                        pool="a3_shared_blue",
                        is_production=False,
                        task_key="tw-task",
                    )
                    self.assertIsNotNone(lease)
                    lease.close()
                    # Only test_worker_cleanup launched; normal probe stayed QUEUED.
                    self.assertEqual(launched, ["cleanup-key"])
                    self.assertEqual(router.state.get("probe-key")["phase"], "QUEUED")
                finally:
                    router.close()


if __name__ == "__main__":
    unittest.main()
