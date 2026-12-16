"""Tests for Control Center backend auto-update via shared releases/<sha> + current."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from auto_update import update as update_mod
from auto_update import version_switch as vs_mod
from auto_update.update import Settings, UpdateError, _recover, _run
from auto_update.version_switch import (
    SwitchError,
    build_control_center,
    wait_http_ready,
)

SHA_OLD = "a" * 40
SHA_NEW = "b" * 40
CC_UNIT = "lite-actions-control-center.service"
CC_URL = "http://127.0.0.1:8788/api/v1/public/cluster"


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
            control_center_health_url=CC_URL,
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

    def test_settings_validation_and_dangling_symlink(self) -> None:
        base = {
            "LITE_ACTIONS_UPDATE_ROOT": str(self.install_root),
            "LITE_ACTIONS_UPDATE_WORKER_UNIT": "worker.service",
            "LITE_ACTIONS_UPDATE_CONTROL_CENTER_UNIT": CC_UNIT,
        }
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
            {"LITE_ACTIONS_UPDATE_CONTROL_CENTER_READY_TIMEOUT": "0"},
        ):
            with patch.dict(os.environ, {**base, **overrides}, clear=True):
                with self.assertRaises((UpdateError, SwitchError)):
                    Settings.from_env()

        # Dangling symlink at state file is rejected before exists()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        dangling = self.state_dir / "transaction.json"
        dangling.symlink_to(self.root / "nonexistent.json")
        with self.assertRaises(UpdateError):
            update_mod._read_json(dangling)

    def test_build_control_center_env_isolation_and_symlink_rejection(self) -> None:
        seen_envs: list[dict] = []

        def capture(cmd, **kw):
            seen_envs.append(dict(kw.get("env") or {}))
            return _fake_build(cmd, **kw)

        with (
            patch.dict(os.environ, {"HTTPS_PROXY": "http://secret:pw@proxy:8080"}),
            patch.object(
                vs_mod.shutil,
                "which",
                side_effect=["/usr/local/bin/node", "/usr/local/bin/esbuild"],
            ),
            patch.object(vs_mod.subprocess, "run", side_effect=capture),
        ):
            out = build_control_center(self.stage_rel)
        self.assertTrue(out.is_file())
        self.assertTrue(seen_envs)
        for env in seen_envs:
            self.assertEqual(env, {"PATH": vs_mod._BUILD_PATH})

        # Symlinked source rejected before invoking esbuild
        app_ts = self.stage_rel / "control-center" / "worker" / "src" / "app.ts"
        app_ts.unlink()
        app_ts.symlink_to("/etc/passwd")
        with self.assertRaises(SwitchError) as ctx:
            build_control_center(self.stage_rel)
        self.assertEqual(str(ctx.exception), "control_center_missing_files")

    def test_wait_http_ready_blocks_redirect_and_accepts_200(self) -> None:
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
                with self.assertRaises(SwitchError) as ctx:
                    wait_http_ready(CC_UNIT, url, timeout=0.15, poll_interval=0.01)
                self.assertEqual(str(ctx.exception), "control_center_health_timeout")
                status_code[0] = 200
                self.assertGreaterEqual(
                    wait_http_ready(CC_UNIT, url, timeout=1, poll_interval=0.01), 0.0
                )
        finally:
            srv.shutdown()
            srv.server_close()

    def test_run_updates_cc_on_change_skips_when_unchanged_and_fails_prepare_cleanly(
        self,
    ) -> None:
        target_rel = self.install_root / "releases" / SHA_NEW
        restart_mock = MagicMock(return_value=0.05)

        def fake_prepare(root, stage, sha, old):
            os.replace(stage, target_rel)
            return target_rel

        with (
            patch.object(
                update_mod, "current_release", return_value=(self.old_rel, SHA_OLD)
            ),
            patch.object(update_mod, "check_source", return_value=SHA_NEW),
            patch.object(update_mod, "stage_source", return_value=self.stage_rel),
            patch.object(update_mod, "prepare_release", side_effect=fake_prepare),
            patch.object(update_mod, "switch_current"),
            patch.object(update_mod, "stop_worker"),
            patch.object(update_mod, "start_worker"),
            patch.object(update_mod, "wait_ready", return_value=(1234, 0.1, 0.2)),
            patch.object(update_mod, "control_center_changed", return_value=True),
            patch.object(update_mod, "restart_control_center", restart_mock),
            patch.object(
                vs_mod.shutil,
                "which",
                side_effect=["/usr/local/bin/node", "/usr/local/bin/esbuild"],
            ),
            patch.object(vs_mod.subprocess, "run", side_effect=_fake_build),
        ):
            self.assertEqual(_run(self.settings), 0)
        restart_mock.assert_called_once_with(CC_UNIT, CC_URL, timeout=10)
        self.assertTrue(
            (target_rel / "control-center" / "worker" / "dist" / "app.mjs").is_file()
        )
        self.assertEqual(self._events()[-1]["event"], "UPDATED")
        self.assertIn("control_center_restart_ms", self._events()[-1])

        # Unchanged control-center/worker skips CC restart when service is already active
        stage2 = self.install_root / "staging" / "cand2"
        _seed_release(stage2, built=False, marker="v2")
        restart_mock.reset_mock()
        with (
            patch.object(
                update_mod, "current_release", return_value=(self.old_rel, SHA_OLD)
            ),
            patch.object(update_mod, "check_source", return_value=SHA_NEW),
            patch.object(update_mod, "stage_source", return_value=stage2),
            patch.object(update_mod, "prepare_release", return_value=target_rel),
            patch.object(update_mod, "switch_current"),
            patch.object(update_mod, "stop_worker"),
            patch.object(update_mod, "start_worker"),
            patch.object(update_mod, "wait_ready", return_value=(1234, 0.1, 0.2)),
            patch.object(update_mod, "control_center_changed", return_value=False),
            patch.object(update_mod, "is_active", return_value=True),
            patch.object(update_mod, "restart_control_center", restart_mock),
            patch.object(
                vs_mod.shutil,
                "which",
                side_effect=["/usr/local/bin/node", "/usr/local/bin/esbuild"],
            ),
            patch.object(vs_mod.subprocess, "run", side_effect=_fake_build),
        ):
            self.assertEqual(_run(self.settings), 0)
        restart_mock.assert_not_called()

        # Missing old dist/app.mjs aborts in FAILED_PREPARE without stopping worker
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

    def test_cc_health_failure_rolls_back_both_and_recover_restores_cc(self) -> None:
        target_rel = self.install_root / "releases" / SHA_NEW
        restore_mock = MagicMock(return_value="ready_verified")
        cc_calls = [SwitchError("control_center_health_timeout"), 0.05]

        def fake_cc_restart(*_a, **_kw):
            item = cc_calls.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def fake_prepare(root, stage, sha, old):
            os.replace(stage, target_rel)
            return target_rel

        with (
            patch.object(
                update_mod, "current_release", return_value=(self.old_rel, SHA_OLD)
            ),
            patch.object(update_mod, "check_source", return_value=SHA_NEW),
            patch.object(update_mod, "stage_source", return_value=self.stage_rel),
            patch.object(update_mod, "prepare_release", side_effect=fake_prepare),
            patch.object(update_mod, "switch_current"),
            patch.object(update_mod, "stop_worker"),
            patch.object(update_mod, "start_worker"),
            patch.object(update_mod, "wait_ready", return_value=(1234, 0.1, 0.2)),
            patch.object(update_mod, "control_center_changed", return_value=True),
            patch.object(
                update_mod, "restart_control_center", side_effect=fake_cc_restart
            ),
            patch.object(update_mod, "restore_old", restore_mock),
            patch.object(
                vs_mod.shutil,
                "which",
                side_effect=["/usr/local/bin/node", "/usr/local/bin/esbuild"],
            ),
            patch.object(vs_mod.subprocess, "run", side_effect=_fake_build),
        ):
            self.assertEqual(_run(self.settings), 3)
        restore_mock.assert_called_once_with(
            self.install_root, self.old_rel, self.settings.unit, self.ready_file
        )
        self.assertEqual(cc_calls, [])
        blocked = json.loads(
            (self.state_dir / "blocked.json").read_text(encoding="utf-8")
        )
        self.assertEqual(blocked["sha"], SHA_NEW)
        self.assertEqual(self._events()[-1]["event"], "ROLLED_BACK")

        # Interrupted VERIFYING transaction recovers both Worker and Control Center
        (self.state_dir / "transaction.json").write_text(
            json.dumps(
                {"old_sha": SHA_OLD, "target_sha": SHA_NEW, "phase": "VERIFYING"}
            ),
            encoding="utf-8",
        )
        cc_restarts: list[tuple] = []
        with (
            patch.object(
                update_mod, "restore_old", return_value="ready_verified"
            ) as rec_mock,
            patch.object(
                update_mod,
                "restart_control_center",
                side_effect=lambda u, url, **kw: cc_restarts.append((u, url, kw)),
            ),
        ):
            self.assertTrue(_recover(self.settings))
        rec_mock.assert_called_once()
        self.assertEqual(cc_restarts, [(CC_UNIT, CC_URL, {"timeout": 10})])
        self.assertEqual(self._events()[-1]["event"], "RECOVERED_ROLLBACK")


if __name__ == "__main__":
    unittest.main()
