"""Tests for Control Center backend auto-update via shared releases/<sha> + current."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from auto_update import update as update_mod
from auto_update import version_switch as vs_mod
from auto_update.update import Settings, UpdateError, _recover, _run
from auto_update.version_switch import (
    DEFAULT_CC_HEALTH_URL,
    SwitchError,
    build_control_center,
    control_center_changed,
    has_built_control_center,
    restart_control_center,
    wait_http_ready,
)

SHA_OLD = "a" * 40
SHA_NEW = "b" * 40
CC_UNIT = "lite-actions-control-center.service"


def _seed_release(rel: Path, *, built: bool = False, marker: str = "v1") -> None:
    for rel_path in (
        "unified_router.py",
        "ci_core/config.py",
        "ci_core/router.py",
        "ci_core/worker_ready.py",
        "auto_update/update.py",
        "auto_update/version_switch.py",
    ):
        p = rel / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x = 1\n", encoding="utf-8")
    cc = rel / "control-center" / "worker"
    for rel_path, content in {
        "src/app.ts": f'export const V = "{marker}";\n',
        "src/adapters/nodeServer.ts": "export function startNodeServer() {}\n",
        "scripts/seed.mjs": "console.log('seed');\n",
        "scripts/start-node-server.mjs": "console.log('start');\n",
        "migrations/0001_init.sql": "CREATE TABLE IF NOT EXISTS t(id INT);\n",
    }.items():
        p = cc / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    cli_contract = rel / "lite_actions_cli" / "contract.json"
    cli_contract.parent.mkdir(parents=True, exist_ok=True)
    cli_contract.write_text('{"max_nnodes": 16}\n', encoding="utf-8")
    if built:
        dist = cc / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "app.mjs").write_text(f"// {marker}\n", encoding="utf-8")


def _fake_build(cmd, **_kw):
    if "--bundle" in cmd:
        out = Path(next(a for a in cmd if a.startswith("--outfile=")).split("=", 1)[1])
        out.write_text("// bundled\n", encoding="utf-8")
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


class TestControlCenterSharedReleaseUpdate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.install_root = self.root / "prod"
        self.old_rel = self.install_root / "releases" / SHA_OLD
        self.stage_rel = self.install_root / "staging" / "cand"
        _seed_release(self.old_rel, built=True, marker="v1")
        _seed_release(self.stage_rel, built=False, marker="v2")
        (self.install_root / "current").symlink_to(self.old_rel)
        self.state_dir = self.root / "state"
        self.log_file = self.root / "logs" / "updates.jsonl"
        self.ready_file = self.root / "worker-ready.json"
        self.settings = Settings(
            root=self.install_root,
            source="https://github.com/depeng1994/lite-actions.git",
            ref="refs/heads/main",
            unit="lite-actions-native-pilot.service",
            state_dir=self.state_dir,
            ready_file=self.ready_file,
            log_file=self.log_file,
            lock_file=self.root / "update.lock",
            ready_timeout=60,
            control_center_unit=CC_UNIT,
            control_center_health_url=DEFAULT_CC_HEALTH_URL,
            control_center_ready_timeout=10,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _events(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.log_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _patch_run(
        self,
        *,
        stage: Path | None = None,
        target_rel: Path | None = None,
        cc_changed: bool = True,
        restart_mock=None,
        wait_ready_se=None,
        restore_mock=None,
        build_se=_fake_build,
    ) -> ExitStack:
        target = target_rel or (self.install_root / "releases" / SHA_NEW)
        src_stage = stage or self.stage_rel

        def fake_prepare(_root, stg, _sha, _old):
            if not target.exists():
                os.replace(stg, target)
            return target

        stack = ExitStack()
        stack.enter_context(
            patch.object(
                update_mod, "current_release", return_value=(self.old_rel, SHA_OLD)
            )
        )
        stack.enter_context(
            patch.object(update_mod, "check_source", return_value=SHA_NEW)
        )
        stack.enter_context(
            patch.object(update_mod, "stage_source", return_value=src_stage)
        )
        stack.enter_context(
            patch.object(update_mod, "prepare_release", side_effect=fake_prepare)
        )
        stack.enter_context(patch.object(update_mod, "switch_current"))
        stack.enter_context(patch.object(update_mod, "stop_worker"))
        stack.enter_context(patch.object(update_mod, "start_worker"))
        if wait_ready_se is None:
            stack.enter_context(
                patch.object(update_mod, "wait_ready", return_value=(1234, 0.1, 0.2))
            )
        else:
            stack.enter_context(
                patch.object(update_mod, "wait_ready", side_effect=wait_ready_se)
            )
        stack.enter_context(
            patch.object(update_mod, "control_center_changed", return_value=cc_changed)
        )
        stack.enter_context(patch.object(update_mod, "is_active", return_value=True))
        if restart_mock is not None:
            stack.enter_context(
                patch.object(update_mod, "restart_control_center", restart_mock)
            )
        if restore_mock is not None:
            stack.enter_context(patch.object(update_mod, "restore_old", restore_mock))
        stack.enter_context(
            patch.object(
                vs_mod.shutil,
                "which",
                side_effect=lambda name, **_k: f"/usr/local/bin/{name}",
            )
        )
        stack.enter_context(
            patch.object(vs_mod.subprocess, "run", side_effect=build_se)
        )
        return stack

    def test_settings_validation_and_dangling_symlink(self) -> None:
        base = {
            "LITE_ACTIONS_UPDATE_ROOT": str(self.install_root),
            "LITE_ACTIONS_UPDATE_WORKER_UNIT": "worker.service",
        }
        # Empty timeout env on pure worker host succeeds with default 30
        with patch.dict(
            os.environ,
            {**base, "LITE_ACTIONS_UPDATE_CONTROL_CENTER_READY_TIMEOUT": ""},
            clear=True,
        ):
            cfg = Settings.from_env()
        self.assertEqual(cfg.control_center_unit, "")
        self.assertEqual(cfg.control_center_ready_timeout, 30)

        cc_base = {**base, "LITE_ACTIONS_UPDATE_CONTROL_CENTER_UNIT": CC_UNIT}
        for overrides in (
            {"LITE_ACTIONS_UPDATE_CONTROL_CENTER_UNIT": "worker.service"},
            {
                "LITE_ACTIONS_UPDATE_CONTROL_CENTER_HEALTH_URL": "https://127.0.0.1:8788/ok"
            },
            {
                "LITE_ACTIONS_UPDATE_CONTROL_CENTER_HEALTH_URL": "http://example.com:8788/ok"
            },
            {
                "LITE_ACTIONS_UPDATE_CONTROL_CENTER_HEALTH_URL": "http://u:p@127.0.0.1:8788/ok"
            },
            {
                "LITE_ACTIONS_UPDATE_CONTROL_CENTER_HEALTH_URL": "http://127.0.0.1:8788/ok#frag"
            },
            {
                "LITE_ACTIONS_UPDATE_CONTROL_CENTER_HEALTH_URL": "http://127.0.0.1:8788/ok\nx"
            },
            {"LITE_ACTIONS_UPDATE_CONTROL_CENTER_READY_TIMEOUT": "0"},
        ):
            with patch.dict(os.environ, {**cc_base, **overrides}, clear=True):
                with self.assertRaises((UpdateError, SwitchError)):
                    Settings.from_env()

        self.state_dir.mkdir(parents=True, exist_ok=True)
        dangling = self.state_dir / "transaction.json"
        dangling.symlink_to(self.root / "nonexistent.json")
        with self.assertRaises(UpdateError):
            update_mod._read_json(dangling)

    def test_build_env_isolation_recursive_symlinks_and_has_built(self) -> None:
        seen_envs: list[dict] = []

        def capture(cmd, **kw):
            seen_envs.append(dict(kw.get("env") or {}))
            return _fake_build(cmd, **kw)

        with (
            patch.dict(os.environ, {"HTTPS_PROXY": "http://secret:pw@proxy:8080"}),
            patch.object(
                vs_mod.shutil,
                "which",
                side_effect=lambda name, **_k: f"/usr/local/bin/{name}",
            ),
            patch.object(vs_mod.subprocess, "run", side_effect=capture),
        ):
            out = build_control_center(self.stage_rel)
        self.assertTrue(has_built_control_center(self.stage_rel))
        self.assertTrue(all(env == {"PATH": vs_mod._BUILD_PATH} for env in seen_envs))

        # 0-byte or symlinked dist/app.mjs fails has_built_control_center
        out.write_text("", encoding="utf-8")
        self.assertFalse(has_built_control_center(self.stage_rel))
        out.unlink()
        out.symlink_to("/etc/passwd")
        self.assertFalse(has_built_control_center(self.stage_rel))

        # Recursive nested symlink inside src/sub/ rejected before build
        nested = self.stage_rel / "control-center" / "worker" / "src" / "sub"
        nested.mkdir()
        (nested / "evil.ts").symlink_to("/etc/passwd")
        with self.assertRaises(SwitchError) as ctx:
            build_control_center(self.stage_rel)
        self.assertEqual(str(ctx.exception), "control_center_missing_files")
        self.assertTrue(control_center_changed(self.stage_rel, "--bad-flag", SHA_NEW))

        # Editing only lite_actions_cli/contract.json must trigger Control Center rebuild/restart.
        git_rel = self.root / "cc-diff-repo"
        git_rel.mkdir()
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@e",
        }
        subprocess.run(
            ["git", "-C", str(git_rel), "init", "-q"], check=True, env=git_env
        )
        (git_rel / "lite_actions_cli").mkdir()
        (git_rel / "lite_actions_cli" / "contract.json").write_text('{"v":1}\n')
        subprocess.run(["git", "-C", str(git_rel), "add", "."], check=True, env=git_env)
        subprocess.run(
            ["git", "-C", str(git_rel), "commit", "-q", "-m", "v1"],
            check=True,
            env=git_env,
        )
        sha1 = subprocess.check_output(
            ["git", "-C", str(git_rel), "rev-parse", "HEAD"], text=True
        ).strip()
        (git_rel / "lite_actions_cli" / "contract.json").write_text('{"v":2}\n')
        subprocess.run(
            ["git", "-C", str(git_rel), "commit", "-qam", "v2"], check=True, env=git_env
        )
        sha2 = subprocess.check_output(
            ["git", "-C", str(git_rel), "rev-parse", "HEAD"], text=True
        ).strip()
        self.assertTrue(control_center_changed(git_rel, sha1, sha2))

    def test_wait_http_ready_blocks_redirect_handles_http_exception_and_restart_order(
        self,
    ) -> None:
        status_code = [302]

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status_code[0])
                if status_code[0] == 302:
                    self.send_header("Location", "http://169.254.169.254/latest/")
                self.end_headers()

            def log_message(self, *_args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/api/v1/public/cluster"
            with patch.object(vs_mod, "is_active", return_value=True):
                with self.assertRaises(SwitchError):
                    wait_http_ready(CC_UNIT, url, timeout=0.12, poll_interval=0.01)
                status_code[0] = 200
                self.assertGreaterEqual(
                    wait_http_ready(CC_UNIT, url, timeout=1, poll_interval=0.01), 0.0
                )
        finally:
            srv.shutdown()
            srv.server_close()

        # BadStatusLine (http.client.HTTPException) retries cleanly instead of crashing
        bad_opener = MagicMock()
        bad_opener.open.side_effect = http.client.BadStatusLine("truncated")
        with (
            patch.object(vs_mod, "is_active", return_value=True),
            patch.object(
                vs_mod.urllib.request, "build_opener", return_value=bad_opener
            ),
            self.assertRaises(SwitchError) as ctx,
        ):
            wait_http_ready(
                CC_UNIT, DEFAULT_CC_HEALTH_URL, timeout=0.08, poll_interval=0.01
            )
        self.assertEqual(str(ctx.exception), "control_center_health_timeout")

        # restart_control_center unconditionally calls stop before start and maps distinct error code
        calls: list[tuple] = []
        with (
            patch.object(
                vs_mod,
                "systemctl",
                side_effect=lambda act, u, **_k: calls.append((act, u)),
            ),
            patch.object(vs_mod, "is_active", return_value=False),
            patch.object(vs_mod, "wait_http_ready", return_value=0.05),
        ):
            restart_control_center(CC_UNIT, DEFAULT_CC_HEALTH_URL, timeout=5)
        self.assertEqual(calls, [("stop", CC_UNIT), ("start", CC_UNIT)])

        with (
            patch.object(
                vs_mod,
                "systemctl",
                side_effect=lambda act, _u, **_k: (
                    ""
                    if act == "stop"
                    else (_ for _ in ()).throw(SwitchError("systemctl_start_failed"))
                ),
            ),
            patch.object(vs_mod, "is_active", return_value=False),
            self.assertRaises(SwitchError) as start_ctx,
        ):
            restart_control_center(CC_UNIT, DEFAULT_CC_HEALTH_URL, timeout=5)
        self.assertEqual(str(start_ctx.exception), "control_center_start_failed")

    def test_run_updates_cc_skips_unchanged_reuses_existing_and_guards_prepare(
        self,
    ) -> None:
        restart_mock = MagicMock(return_value=0.05)
        with self._patch_run(cc_changed=True, restart_mock=restart_mock):
            self.assertEqual(_run(self.settings), 0)
        restart_mock.assert_called_once_with(CC_UNIT, DEFAULT_CC_HEALTH_URL, timeout=10)
        self.assertIn("control_center_restart_ms", self._events()[-1])

        # Existing target release avoids double build; unchanged CC skips restart
        stage2 = self.install_root / "staging" / "cand2"
        _seed_release(stage2, built=False, marker="v2")
        restart_mock.reset_mock()
        build_spy = MagicMock(side_effect=_fake_build)
        with self._patch_run(
            stage=stage2,
            cc_changed=False,
            restart_mock=restart_mock,
            build_se=build_spy,
        ):
            self.assertEqual(_run(self.settings), 0)
        build_spy.assert_not_called()
        restart_mock.assert_not_called()

        # Missing old dist/app.mjs fails in FAILED_PREPARE without stopping worker
        (self.old_rel / "control-center" / "worker" / "dist" / "app.mjs").unlink()
        stage3 = self.install_root / "staging" / "cand3"
        _seed_release(stage3, built=False, marker="v3")
        stop_mock = MagicMock()
        with (
            patch.object(
                update_mod, "current_release", return_value=(self.old_rel, SHA_OLD)
            ),
            patch.object(update_mod, "check_source", return_value=SHA_NEW),
            patch.object(update_mod, "stage_source", return_value=stage3),
            patch.object(update_mod, "stop_worker", stop_mock),
        ):
            self.assertEqual(_run(self.settings), 2)
        stop_mock.assert_not_called()
        self.assertEqual(self._events()[-1]["event"], "FAILED_PREPARE")

    def test_cc_start_failure_blocks_sha_worker_failure_leaves_cc_untouched_and_recover(
        self,
    ) -> None:
        # 1. CC start failure rolls back BOTH and writes blocked.json (never treated as retryable_setup)
        restore_mock = MagicMock(return_value="ready_verified")
        cc_seq = [SwitchError("control_center_start_failed"), 0.05]

        def fake_restart(*_a, **_kw):
            item = cc_seq.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with self._patch_run(
            restart_mock=MagicMock(side_effect=fake_restart), restore_mock=restore_mock
        ):
            self.assertEqual(_run(self.settings), 3)
        restore_mock.assert_called_once()
        self.assertEqual(cc_seq, [])
        blocked = json.loads(
            (self.state_dir / "blocked.json").read_text(encoding="utf-8")
        )
        self.assertEqual(blocked["sha"], SHA_NEW)

        # 2. Worker failure BEFORE touching CC rolls back Worker WITHOUT restarting active CC
        (self.state_dir / "blocked.json").unlink()
        stage2 = self.install_root / "staging" / "cand2"
        _seed_release(stage2, built=False, marker="v2")
        cc_restart_spy = MagicMock()
        with self._patch_run(
            stage=stage2,
            wait_ready_se=SwitchError("worker_ready_timeout"),
            restart_mock=cc_restart_spy,
            restore_mock=MagicMock(return_value="ready_verified"),
        ):
            self.assertEqual(_run(self.settings), 3)
        cc_restart_spy.assert_not_called()

        # 3. _recover in STOPPING skips CC restart (still active); VERIFYING restarts CC
        for phase, expect_cc in (("STOPPING", 0), ("VERIFYING", 1)):
            (self.state_dir / "transaction.json").write_text(
                json.dumps({"old_sha": SHA_OLD, "target_sha": SHA_NEW, "phase": phase}),
                encoding="utf-8",
            )
            spy = MagicMock()
            with (
                patch.object(update_mod, "restore_old", return_value="ready_verified"),
                patch.object(update_mod, "is_active", return_value=True),
                patch.object(update_mod, "restart_control_center", spy),
            ):
                self.assertTrue(_recover(self.settings))
            self.assertEqual(spy.call_count, expect_cc)


if __name__ == "__main__":
    unittest.main()
