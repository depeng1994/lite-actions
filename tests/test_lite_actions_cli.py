"""High-signal unit tests for lite_actions_cli (M2-11..15 & canonical wire contract)."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lite_actions_cli import cli as cli_mod
from lite_actions_cli.git_snapshot import (
    GitSnapshotError,
    _push_single_commit,
    _safe_name,
    collect_repos_to_push,
    derive_repo_slug,
    freeze_git_snapshot,
    push_git_snapshot,
)
from lite_actions_cli.params import (
    ValidationError,
    canonical_params_json,
    canonicalize_submit_params,
    compute_version_id,
    generate_task_id,
)

VALID_DIGEST_A = "sha256:" + ("a" * 64)
VALID_DIGEST_B = "sha256:" + ("b" * 64)
VALID_IMAGE_A = f"10.200.0.209:5000/a00888888/vllm-ascend@{VALID_DIGEST_A}"
VALID_COMMIT_A = "1" * 40
VALID_COMMIT_B = "2" * 40


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    full_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "protocol.file.allow",
        "GIT_CONFIG_VALUE_0": "always",
        **(env or {}),
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=full_env,
        check=True,
    ).stdout.strip()


def _init_repo(path: Path, files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "tester")
    _git(path, "config", "user.email", "tester@example.com")
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial commit")
    return _git(path, "rev-parse", "HEAD")


def _sha256_file(path: Path) -> bytes:
    return hashlib.sha256(path.read_bytes()).digest() if path.exists() else b""


def _run_cli(
    argv: list[str], env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    patched_env = {**os.environ, **(env or {})}
    with mock.patch.dict(os.environ, patched_env, clear=True):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli_mod.main(argv)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


class TestParamsAndIds(unittest.TestCase):
    def test_param_validation_rejects_core_errors(self):
        bad_cases = [
            dict(task_name="t", cmd="a", node_cmds=["0=a"]),
            dict(task_name="t", nnodes=3, node_cmds=["0=a", "2=c"]),
            dict(task_name="t", nnodes=2, node_cmds=["0=a", "0=b", "1=c"]),
            dict(task_name="t", cmd="true", envs=["1BAD=v"]),
            dict(task_name="t", cmd="true", image="10.200.0.209:5000/u/r:latest"),
            dict(task_name="bad\nname", cmd="true"),
            dict(task_name="trailing\n", cmd="true"),
            dict(task_name="\x1fleading", cmd="true"),
            dict(task_name="中" * 43, cmd="true"),  # 129 UTF-8 bytes > 128
            dict(task_name="t", cmd="true", pool="A5-share-blue"),
            dict(task_name="t", cmd="true", pool="a5.share"),
            dict(task_name="t", cmd="true", nnodes=17),
            dict(task_name="t", cmd="true", ngpus_per_node=17),
            dict(task_name="t", cmd="true", timeout_minute=1441),
            dict(task_name="t", nnodes=1, node_cmds=["00=echo ok"]),
            dict(task_name="t", cmd="echo a\x00b"),
            dict(task_name="t", cmd="echo a\rb"),
            dict(task_name="t", cmd="a" * 4097),
            dict(
                task_name="t",
                cmd="true",
                image=f"10.200.0.209:5000/u..r/img@{VALID_DIGEST_A}",
            ),
            dict(
                task_name="t",
                cmd="true",
                image=f"10.200.0.209:5000/u//r@{VALID_DIGEST_A}",
            ),
            dict(task_name="t", cmd="true", envs=["BASH_ENV=/tmp/x"]),
            dict(task_name="t", cmd="true", envs=["IFS=,"]),
            dict(task_name="t", cmd="true", envs=["BASH_FUNC_x=1"]),
            dict(task_name="t", cmd="true", envs=["FOO=$(id)"]),
            dict(task_name="t", cmd="true", envs=["FOO=`date`"]),
            dict(task_name="t", cmd="true", envs=["FOO=a\nb"]),
            dict(task_name="t", cmd="true", envs=[f"FOO={'x' * 4097}"]),
            dict(task_name="t", cmd="true", envs=[f"K{i}=1" for i in range(129)]),
            dict(
                task_name="t",
                cmd="true",
                envs=[f"K{i}={'x' * 2000}" for i in range(20)],
            ),  # >32KB JSON
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                canonicalize_submit_params(**kwargs)

        # Multi-line commands with \n and \t are accepted, empty env values allowed, and duplicate --env is last-wins.
        ok = canonicalize_submit_params(
            task_name="preflight",
            cmd="bash -lc '\n\tset -euo pipefail\n\techo ok\n'",
            envs=["FOO=2", "FOO=1", "EMPTY_OK=", "MODEL_PATH=/mnt/share/m"],
        )
        self.assertIn("\n\tset -euo pipefail", ok.node_cmds[0])
        self.assertEqual(ok.global_env["EMPTY_OK"], "")
        self.assertEqual(ok.global_env["FOO"], "1")
        self.assertEqual(ok.to_wire_env(), {"global": ok.global_env, "nodes": {}})

        # End-to-end single-source parity: CLI wire payload passes Worker validate_cli_payload directly.
        from ci_core.contract import validate_cli_payload

        validated = validate_cli_payload(
            {
                "image_ref": VALID_IMAGE_A,
                "gitea_repo": "a00888888/myrepo",
                "git_ref": "refs/runs/20261219-193031-a00888888-ok01",
                "git_commit": VALID_COMMIT_A,
                "nnodes": ok.nnodes,
                "ngpus_per_node": ok.ngpus_per_node,
                "commands": {"0": ok.node_cmds[0]},
                "env": ok.to_wire_env(),
                "timeout_minute": ok.timeout_minute,
                "version_id": compute_version_id(VALID_DIGEST_A, VALID_COMMIT_A, ok),
                "user": "a00888888",
            },
            nodes=ok.nnodes,
            ngpu=ok.ngpus_per_node,
            timeout_seconds=ok.timeout_minute * 60,
        )
        self.assertEqual(validated["commands"]["0"], ok.node_cmds[0])

    def test_cli_intercepts_invalid_args_before_agent_rpc(self):
        with mock.patch.object(
            cli_mod, "agent_rpc", side_effect=AssertionError("should fail before RPC")
        ):
            for argv in (
                ["submit", "--task-name", "t", "--pool", "BadPool", "--cmd", "echo ok"],
                ["submit", "--task-name", "t", "--cmd", "echo a\x00b"],
                [
                    "submit",
                    "--task-name",
                    "t",
                    "--cmd",
                    "echo ok",
                    "--env",
                    "BASH_ENV=/tmp/x",
                ],
                ["resubmit", "t-1", "--pool", "Bad.Pool"],
                ["show", "bad/task/id"],
                ["cancel", "bad task"],
                ["list", "--status", "bogus"],
                ["list", "--limit", "501"],
                ["list", "--pool", "bad/pool"],
                ["devices", "--pool", "bad/pool"],
            ):
                rc, _out, err = _run_cli(argv)
                self.assertEqual(rc, 1, argv)
                self.assertIn("lite-actions:", err)

    def test_version_id_determinism_and_unique_same_second_task_ids(self):
        p1 = canonicalize_submit_params(
            task_name="a",
            nnodes=2,
            timeout_minute=30,
            node_cmds=["0=p", "1=d"],
            envs=["B=2", "A=1"],
            node_envs=["1:X=1", "0:A=ovr"],
        )
        p2 = canonicalize_submit_params(
            task_name="b",
            nnodes=2,
            timeout_minute=30,
            node_cmds=["1=d", "0=p"],
            envs=["A=1", "B=2"],
            node_envs=["0:A=ovr", "1:X=1"],
        )
        self.assertEqual(canonical_params_json(p1), canonical_params_json(p2))
        v1 = compute_version_id(VALID_DIGEST_A, VALID_COMMIT_A, p1)
        self.assertEqual(v1, compute_version_id(VALID_DIGEST_A, VALID_COMMIT_A, p2))
        self.assertNotEqual(v1, compute_version_id(VALID_DIGEST_B, VALID_COMMIT_A, p1))
        self.assertNotEqual(v1, compute_version_id(VALID_DIGEST_A, VALID_COMMIT_B, p1))

        ts = dt.datetime(2026, 12, 11, 1, 30, 15, tzinfo=dt.timezone.utc)
        t1 = generate_task_id("a00888888", now=ts)
        t2 = generate_task_id("a00888888", now=ts)
        self.assertRegex(t1, r"^20261211-093015-a00888888-[0-9a-f]{4}$")
        self.assertNotEqual(t1, t2)


class TestGitSnapshotFreezeAndPush(unittest.TestCase):
    def test_dirty_repo_zero_touch_and_lfs_clean_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "myrepo"
            head = _init_repo(
                repo,
                {
                    ".gitignore": "*.log\n",
                    ".gitattributes": "*.bin filter=mocklfs\n",
                    "keep.py": "v1\n",
                    "staged.py": "x=1\n",
                    "del.txt": "bye\n",
                },
            )
            _git(
                repo,
                "config",
                "filter.mocklfs.clean",
                "python3 -c 'import sys,hashlib; d=sys.stdin.buffer.read(); print(\"oid sha256:\"+hashlib.sha256(d).hexdigest())'",
            )
            (repo / "keep.py").write_text("v2\n", encoding="utf-8")
            (repo / "staged.py").write_text("x=2-staged\n", encoding="utf-8")
            _git(repo, "add", "staged.py")
            (repo / "staged.py").write_text("x=3-wt\n", encoding="utf-8")
            (repo / "untracked.py").write_text("new=True\n", encoding="utf-8")
            (repo / "del.txt").unlink()
            (repo / "ignored.log").write_text("skip\n", encoding="utf-8")
            payload = b"binary-kernel-bytes"
            (repo / "op.bin").write_bytes(payload)

            idx_before = _sha256_file(repo / ".git" / "index")
            status_before = _git(repo, "status", "--porcelain=v1")
            diff_cached_before = _git(repo, "diff", "--cached")

            snap = freeze_git_snapshot(repo, "a00888888")
            self.assertEqual(_sha256_file(repo / ".git" / "index"), idx_before)
            self.assertEqual(_git(repo, "status", "--porcelain=v1"), status_before)
            self.assertEqual(_git(repo, "diff", "--cached"), diff_cached_before)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), head)

            files = set(
                _git(repo, "ls-tree", "-r", "--name-only", snap.commit_sha).splitlines()
            )
            self.assertEqual(
                files,
                {
                    ".gitignore",
                    ".gitattributes",
                    "keep.py",
                    "staged.py",
                    "untracked.py",
                    "op.bin",
                },
            )
            self.assertEqual(
                _git(repo, "show", f"{snap.commit_sha}:staged.py"), "x=3-wt"
            )
            self.assertIn(
                hashlib.sha256(payload).hexdigest(),
                _git(repo, "show", f"{snap.commit_sha}:op.bin"),
            )
            self.assertEqual(
                freeze_git_snapshot(repo, "a00888888").commit_sha, snap.commit_sha
            )

            # Regression: derive_repo_slug always scopes to {user}/{repo}, ignoring shared origin remote
            _git(
                repo,
                "remote",
                "add",
                "origin",
                "https://10.200.0.209:3000/team-shared/myrepo.git",
            )
            self.assertEqual(derive_repo_slug(repo, "a00888888"), "a00888888/myrepo")
            # Regression: _safe_name matches agent SAFE_ID_RE (no leading _, no .., max 128 chars)
            self.assertEqual(_safe_name("_exp"), "exp")
            self.assertEqual(_safe_name("__a..b"), "a-b")
            self.assertEqual(_safe_name("___"), "repo")
            self.assertEqual(len(_safe_name("a" * 200)), 128)

    def test_nested_dirty_submodules_e2e_checkout_with_instead_of(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bare_root = base / "gitea_bares"
            for rel in (
                "up_dirty.git",
                "up_clean.git",
                "up_nested.git",
                "a00888888/super.git",
                "a00888888/sub_dirty.git",
                "a00888888/sub_nested.git",
            ):
                p = bare_root / rel
                p.mkdir(parents=True)
                _git(p, "init", "--bare", "-b", "main")
                _git(p, "config", "uploadpack.allowAnySHA1InWant", "true")

            seed_nested = base / "seed_nested"
            _init_repo(seed_nested, {"n.py": "n = 1\n"})
            _git(
                seed_nested,
                "push",
                str(bare_root / "up_nested.git"),
                "HEAD:refs/heads/main",
            )

            seed_dirty = base / "seed_dirty"
            _init_repo(seed_dirty, {"d.py": "d = 1\n"})
            _git(
                seed_dirty,
                "submodule",
                "add",
                str(bare_root / "up_nested.git"),
                "inner/sub_nested",
            )
            _git(seed_dirty, "commit", "-m", "add nested")
            _git(
                seed_dirty,
                "push",
                str(bare_root / "up_dirty.git"),
                "HEAD:refs/heads/main",
            )

            seed_clean = base / "seed_clean"
            _init_repo(seed_clean, {"c.py": "c = 1\n"})
            _git(
                seed_clean,
                "push",
                str(bare_root / "up_clean.git"),
                "HEAD:refs/heads/main",
            )

            super_repo = base / "super"
            _init_repo(super_repo, {"main.py": "v1\n"})
            _git(
                super_repo,
                "submodule",
                "add",
                str(bare_root / "up_dirty.git"),
                "deps/sub_dirty",
            )
            _git(
                super_repo,
                "submodule",
                "add",
                str(bare_root / "up_clean.git"),
                "deps/sub_clean",
            )
            _git(super_repo, "submodule", "update", "--init", "--recursive")
            _git(super_repo, "commit", "-m", "add submodules")

            sub_dirty_dir = super_repo / "deps" / "sub_dirty"
            sub_nested_dir = sub_dirty_dir / "inner" / "sub_nested"
            (sub_nested_dir / "n.py").write_text("n = 777-dirty\n", encoding="utf-8")
            (sub_dirty_dir / "d.py").write_text("d = 888-dirty\n", encoding="utf-8")
            (super_repo / "main.py").write_text("v2-dirty\n", encoding="utf-8")
            super_gm_before = (super_repo / ".gitmodules").read_text(encoding="utf-8")

            git_cfg = base / "gitconfig"
            git_cfg.write_text(
                f'[url "{bare_root}/"]\n\tinsteadOf = https://10.200.0.209:3000/\n[protocol "file"]\n\tallow = always\n',
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_GLOBAL": str(git_cfg),
                    "LITE_ACTIONS_GITEA_URL": "https://10.200.0.209:3000",
                },
            ):
                snap = freeze_git_snapshot(super_repo, "a00888888")
                self.assertEqual(
                    (super_repo / ".gitmodules").read_text(encoding="utf-8"),
                    super_gm_before,
                )
                task_id = "20261211-094500-a00888888-abcd"
                slug = push_git_snapshot(snap, task_id, "a00888888", token="")
                self.assertEqual(slug, "a00888888/super")

                exec_dir = base / "exec_checkout"
                exec_dir.mkdir()
                _git(exec_dir, "init")
                _git(
                    exec_dir,
                    "fetch",
                    str(bare_root / "a00888888" / "super.git"),
                    f"refs/runs/{task_id}",
                )
                _git(exec_dir, "checkout", "FETCH_HEAD")
                _git(exec_dir, "submodule", "update", "--init", "--recursive")

            self.assertEqual(
                (exec_dir / "main.py").read_text(encoding="utf-8"), "v2-dirty\n"
            )
            self.assertEqual(
                (exec_dir / "deps" / "sub_dirty" / "d.py").read_text(encoding="utf-8"),
                "d = 888-dirty\n",
            )
            self.assertEqual(
                (
                    exec_dir / "deps" / "sub_dirty" / "inner" / "sub_nested" / "n.py"
                ).read_text(encoding="utf-8"),
                "n = 777-dirty\n",
            )
            self.assertEqual(
                (exec_dir / "deps" / "sub_clean" / "c.py").read_text(encoding="utf-8"),
                "c = 1\n",
            )

    def test_external_clean_submodule_mirrored_and_uninitialized_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            up_init = base / "up_init.git"
            up_init.mkdir()
            _git(up_init, "init", "--bare", "-b", "main")
            _init_repo(base / "seed_init", {"lib.py": "x = 1\n"})
            _git(base / "seed_init", "push", str(up_init), "HEAD:refs/heads/main")

            # 1. Clean super repo with external, relative-URL, internal Gitea, and uninitialized submodules
            super_repo = base / "super"
            _init_repo(super_repo, {"train.py": "print('ok')\n"})
            for rel_dir in ("deps/init_clean", "deps/rel_clean", "deps/gitea_clean"):
                _git(super_repo, "submodule", "add", str(up_init), rel_dir)
            _git(super_repo, "submodule", "update", "--init", "--recursive")
            _git(
                super_repo,
                "update-index",
                "--add",
                "--cacheinfo",
                f"160000,{'7' * 40},third_party/uninit_ext",
            )
            (super_repo / ".gitmodules").write_text(
                '[submodule "deps/init_clean"]\n\tpath = deps/init_clean\n\turl = https://gitcode.com/cann/init_clean.git\n'
                '[submodule "deps/rel_clean"]\n\tpath = deps/rel_clean\n\turl = ../rel.git\n'
                '[submodule "deps/gitea_clean"]\n\tpath = deps/gitea_clean\n\turl = https://10.200.0.209:3000/w00952141/gitea_clean.git\n'
                '[submodule "third_party/uninit_ext"]\n\tpath = third_party/uninit_ext\n\turl = https://gitcode.com/openeuler/KPBot.git\n',
                encoding="utf-8",
            )
            _git(super_repo, "add", ".gitmodules")
            _git(super_repo, "commit", "-m", "record mixed submodules")
            gm_before = (super_repo / ".gitmodules").read_text(encoding="utf-8")
            idx_before = _sha256_file(super_repo / ".git" / "index")
            head_before = _git(super_repo, "rev-parse", "HEAD")

            with mock.patch.dict(
                os.environ, {"LITE_ACTIONS_GITEA_URL": "https://10.200.0.209:3000"}
            ):
                snap = freeze_git_snapshot(super_repo, "w00952141")

            # Workspace remains completely untouched
            self.assertEqual(
                (super_repo / ".gitmodules").read_text(encoding="utf-8"), gm_before
            )
            self.assertEqual(_sha256_file(super_repo / ".git" / "index"), idx_before)
            self.assertEqual(_git(super_repo, "rev-parse", "HEAD"), head_before)

            # External, relative-URL, and internal Gitea clean submodules are all pushed; uninitialized is untouched
            self.assertEqual(
                collect_repos_to_push(snap),
                ["gitea_clean", "init_clean", "rel_clean", "super"],
            )
            snap_gm = _git(super_repo, "show", f"{snap.commit_sha}:.gitmodules")
            self.assertIn("https://10.200.0.209:3000/w00952141/init_clean.git", snap_gm)
            self.assertIn("https://10.200.0.209:3000/w00952141/rel_clean.git", snap_gm)
            self.assertIn(
                "https://10.200.0.209:3000/w00952141/gitea_clean.git", snap_gm
            )
            self.assertIn("https://gitcode.com/openeuler/KPBot.git", snap_gm)

            # 2. Clean repo whose submodule already points to caller's Gitea pushes refs/runs/* WITHOUT changing commit_sha
            int_repo = base / "super_int"
            _init_repo(int_repo, {"app.py": "pass\n"})
            _git(int_repo, "submodule", "add", str(up_init), "deps/gitea_clean")
            _git(int_repo, "submodule", "update", "--init", "--recursive")
            (int_repo / ".gitmodules").write_text(
                '[submodule "deps/gitea_clean"]\n\tpath = deps/gitea_clean\n\turl = https://10.200.0.209:3000/w00952141/gitea_clean.git\n',
                encoding="utf-8",
            )
            _git(int_repo, "add", ".gitmodules")
            _git(int_repo, "commit", "-m", "internal gitea submodule")
            int_head = _git(int_repo, "rev-parse", "HEAD")
            with mock.patch.dict(
                os.environ, {"LITE_ACTIONS_GITEA_URL": "https://10.200.0.209:3000"}
            ):
                snap_int = freeze_git_snapshot(int_repo, "w00952141")
            self.assertEqual(
                collect_repos_to_push(snap_int), ["gitea_clean", "super_int"]
            )
            self.assertEqual(snap_int.commit_sha, int_head)
            self.assertFalse(snap_int.is_dirty)

            # 3. _push_single_commit strips inherited GIT_SSL_CAINFO when scoped CA is used, preserves GIT_CONFIG_COUNT, and strips userinfo@
            captured_envs: list[dict] = []
            ca_file = base / "ca.crt"
            ca_file.write_text("CA\n", encoding="utf-8")

            def _fake_subproc_run(_cmd, **kw):
                if "push" in _cmd:
                    captured_envs.append(dict(kw.get("env") or {}))
                return subprocess.CompletedProcess(_cmd, 0, "", "")

            base_env = {
                "no_proxy": "localhost",
                "GIT_SSL_CAINFO": "/bad/ca.pem",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "protocol.file.allow",
                "GIT_CONFIG_VALUE_0": "always",
            }
            with (
                mock.patch(
                    "lite_actions_cli.git_snapshot.find_ca_bundle", return_value=ca_file
                ),
                mock.patch(
                    "lite_actions_cli.git_snapshot.subprocess.run",
                    side_effect=_fake_subproc_run,
                ),
                mock.patch.dict(os.environ, base_env),
            ):
                _push_single_commit(
                    super_repo,
                    snap.commit_sha,
                    "refs/runs/t1",
                    "https://alice:secret@10.200.0.209:3000/w00952141/super.git",
                    "tok123",
                    user="w00952141",
                )
            self.assertEqual(len(captured_envs), 1)
            penv = captured_envs[0]
            self.assertNotIn("GIT_SSL_CAINFO", penv)
            self.assertEqual(penv["GIT_CONFIG_COUNT"], "5")
            self.assertEqual(penv["GIT_CONFIG_KEY_0"], "protocol.file.allow")
            self.assertEqual(penv["GIT_CONFIG_VALUE_0"], "always")
            self.assertIn("10.200.0.209:3000", penv["no_proxy"])
            self.assertIn("10.200.0.209", penv["NO_PROXY"])
            self.assertNotIn("alice:secret@", penv["no_proxy"])
            self.assertNotIn("alice:secret@", penv["NO_PROXY"])
            cfg_pairs = {
                penv[f"GIT_CONFIG_KEY_{i}"]: penv[f"GIT_CONFIG_VALUE_{i}"]
                for i in range(1, 5)
            }
            self.assertEqual(cfg_pairs["core.bigFileThreshold"], "5m")
            self.assertEqual(cfg_pairs["pack.compression"], "0")
            want_basic = "Authorization: Basic " + base64.b64encode(
                b"w00952141:tok123"
            ).decode("ascii")
            self.assertEqual(
                cfg_pairs["http.https://10.200.0.209:3000/.extraHeader"], want_basic
            )
            self.assertEqual(
                cfg_pairs["http.https://10.200.0.209:3000/.sslCAInfo"], str(ca_file)
            )

            # When no internal CA bundle exists, caller's own GIT_SSL_CAINFO is preserved
            captured_envs.clear()
            with (
                mock.patch(
                    "lite_actions_cli.git_snapshot.find_ca_bundle", return_value=None
                ),
                mock.patch(
                    "lite_actions_cli.git_snapshot.subprocess.run",
                    side_effect=_fake_subproc_run,
                ),
                mock.patch.dict(os.environ, base_env),
            ):
                _push_single_commit(
                    super_repo,
                    snap.commit_sha,
                    "refs/runs/t1",
                    "https://10.200.0.209:3000/w00952141/super.git",
                    "tok123",
                    user="w00952141",
                )
            self.assertEqual(captured_envs[0].get("GIT_SSL_CAINFO"), "/bad/ca.pem")

    def test_large_untracked_guard_lfs_push_and_push_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "dump_repo"
            _init_repo(
                repo, {".gitignore": "ignored_dumps/\n", "train.py": "print(1)\n"}
            )
            # Tracked large file & gitignored large file are allowed
            (repo / "tracked.bin").write_bytes(b"T" * (2 * 1024 * 1024))
            _git(repo, "add", "tracked.bin")
            _git(repo, "commit", "-m", "add tracked")
            (repo / "ignored_dumps").mkdir()
            (repo / "ignored_dumps" / "exc.bin").write_bytes(b"I" * (2 * 1024 * 1024))

            with mock.patch.dict(
                os.environ,
                {
                    "LITE_ACTIONS_MAX_UNTRACKED_FILE_MB": "1",
                    "LITE_ACTIONS_MAX_UNTRACKED_TOTAL_MB": "2",
                },
            ):
                self.assertFalse(freeze_git_snapshot(repo, "z50061746").is_dirty)

                # Untracked file >1 MiB is rejected fail-fast and guides user to Git LFS (no bypass flag)
                dump_dir = repo / "extra-info" / "data-dump"
                dump_dir.mkdir(parents=True)
                (dump_dir / "exception_info.bin").write_bytes(b"X" * (1200 * 1024))
                with self.assertRaises(GitSnapshotError) as ctx:
                    freeze_git_snapshot(repo, "z50061746")
                self.assertIn(
                    "extra-info/data-dump/exception_info.bin", str(ctx.exception)
                )
                self.assertIn("Git LFS", str(ctx.exception))
                self.assertNotIn("--allow-large-untracked", str(ctx.exception))

                # Total untracked threshold also triggers across multiple medium files
                (dump_dir / "exception_info.bin").unlink()
                for i in range(3):
                    (dump_dir / f"part{i}.bin").write_bytes(b"P" * (800 * 1024))
                with self.assertRaises(GitSnapshotError):
                    freeze_git_snapshot(repo, "z50061746")

                # Untracked large file in nested .gitattributes is rejected when filter.lfs.clean is unset or empty ""
                for i in range(3):
                    (dump_dir / f"part{i}.bin").unlink()
                weights_dir = repo / "weights"
                weights_dir.mkdir()
                (weights_dir / ".gitattributes").write_text(
                    "*.weights filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8"
                )
                (weights_dir / "model.weights").write_bytes(b"W" * (1200 * 1024))
                with self.assertRaises(GitSnapshotError):
                    freeze_git_snapshot(repo, "z50061746")
                _git(repo, "config", "filter.lfs.clean", "")
                with self.assertRaises(GitSnapshotError):
                    freeze_git_snapshot(repo, "z50061746")

                # Activating filter.lfs.clean allows untracked LFS file under nested weights/.gitattributes
                _git(
                    repo,
                    "config",
                    "filter.lfs.clean",
                    'python3 -c \'import sys,hashlib; d=sys.stdin.buffer.read(); print("version https://git-lfs.github.com/spec/v1\\noid sha256:"+hashlib.sha256(d).hexdigest()+"\\nsize "+str(len(d)))\'',
                )
                snap_lfs = freeze_git_snapshot(repo, "z50061746")
                self.assertTrue(snap_lfs.is_dirty)
                self.assertIn(
                    "oid sha256:",
                    _git(repo, "show", f"{snap_lfs.commit_sha}:weights/model.weights"),
                )

                # _push_single_commit runs `git lfs push` before `git push --no-verify` when git-lfs is installed
                real_run = subprocess.run
                seen_push_cmds: list[list[str]] = []

                def intercept_push(cmd, **kw):
                    if "push" in cmd:
                        seen_push_cmds.append(list(cmd))
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    return real_run(cmd, **kw)

                with (
                    mock.patch(
                        "lite_actions_cli.git_snapshot.shutil.which",
                        return_value="/usr/local/bin/git-lfs",
                    ),
                    mock.patch(
                        "lite_actions_cli.git_snapshot.subprocess.run",
                        side_effect=intercept_push,
                    ),
                ):
                    _push_single_commit(
                        repo,
                        snap_lfs.commit_sha,
                        "refs/runs/t-lfs",
                        "https://10.200.0.209:3000/z50061746/dump_repo.git",
                        "tok",
                        user="z50061746",
                    )
                self.assertEqual(len(seen_push_cmds), 2)
                self.assertEqual(
                    seen_push_cmds[0][-4:],
                    [
                        "lfs",
                        "push",
                        "https://10.200.0.209:3000/z50061746/dump_repo.git",
                        snap_lfs.commit_sha,
                    ],
                )
                self.assertEqual(
                    seen_push_cmds[1][-4:],
                    [
                        "push",
                        "--no-verify",
                        "https://10.200.0.209:3000/z50061746/dump_repo.git",
                        f"{snap_lfs.commit_sha}:refs/runs/t-lfs",
                    ],
                )

                # Missing git-lfs: fails with clear Chinese install hint when real LFS pointers exist,
                # but succeeds without regression when .gitattributes has filter=lfs with NO pointers.
                with (
                    mock.patch(
                        "lite_actions_cli.git_snapshot.shutil.which", return_value=None
                    ),
                    mock.patch(
                        "lite_actions_cli.git_snapshot.subprocess.run",
                        side_effect=intercept_push,
                    ),
                ):
                    with self.assertRaises(GitSnapshotError) as no_lfs_ctx:
                        _push_single_commit(
                            repo,
                            snap_lfs.commit_sha,
                            "refs/runs/t-nolfs",
                            "https://10.200.0.209:3000/z50061746/dump_repo.git",
                            "tok",
                            user="z50061746",
                        )
                self.assertIn("git-lfs", str(no_lfs_ctx.exception))

                (weights_dir / "model.weights").unlink()
                snap_no_ptr = freeze_git_snapshot(repo, "z50061746")
                seen_push_cmds.clear()
                with (
                    mock.patch(
                        "lite_actions_cli.git_snapshot.shutil.which", return_value=None
                    ),
                    mock.patch(
                        "lite_actions_cli.git_snapshot.subprocess.run",
                        side_effect=intercept_push,
                    ),
                ):
                    _push_single_commit(
                        repo,
                        snap_no_ptr.commit_sha,
                        "refs/runs/t-noptr",
                        "https://10.200.0.209:3000/z50061746/dump_repo.git",
                        "tok",
                        user="z50061746",
                    )
                self.assertEqual(len(seen_push_cmds), 1)
                self.assertEqual(
                    seen_push_cmds[0][-4:],
                    [
                        "push",
                        "--no-verify",
                        "https://10.200.0.209:3000/z50061746/dump_repo.git",
                        f"{snap_no_ptr.commit_sha}:refs/runs/t-noptr",
                    ],
                )

                # Push timeout distinguishes LFS upload timeout vs plain git push timeout and mentions env tuning
                def timeout_lfs(cmd, **kw):
                    if "lfs" in cmd and "push" in cmd:
                        raise subprocess.TimeoutExpired(cmd, 5)
                    return real_run(cmd, **kw)

                with (
                    mock.patch(
                        "lite_actions_cli.git_snapshot.shutil.which",
                        return_value="/usr/local/bin/git-lfs",
                    ),
                    mock.patch(
                        "lite_actions_cli.git_snapshot.subprocess.run",
                        side_effect=timeout_lfs,
                    ),
                    mock.patch.dict(
                        os.environ, {"LITE_ACTIONS_GIT_PUSH_TIMEOUT_SEC": "5"}
                    ),
                ):
                    with self.assertRaises(GitSnapshotError) as lfs_to:
                        _push_single_commit(
                            repo,
                            snap_lfs.commit_sha,
                            "refs/runs/t-to-lfs",
                            "https://10.200.0.209:3000/z50061746/dump_repo.git",
                            "tok",
                            user="z50061746",
                        )
                self.assertIn("Git LFS 对象上传超时", str(lfs_to.exception))
                self.assertIn(
                    "LITE_ACTIONS_GIT_PUSH_TIMEOUT_SEC", str(lfs_to.exception)
                )

                def timeout_git(cmd, **kw):
                    if "push" in cmd:
                        raise subprocess.TimeoutExpired(cmd, 5)
                    return real_run(cmd, **kw)

                with (
                    mock.patch(
                        "lite_actions_cli.git_snapshot.shutil.which", return_value=None
                    ),
                    mock.patch(
                        "lite_actions_cli.git_snapshot.subprocess.run",
                        side_effect=timeout_git,
                    ),
                    mock.patch.dict(
                        os.environ, {"LITE_ACTIONS_GIT_PUSH_TIMEOUT_SEC": "5"}
                    ),
                ):
                    with self.assertRaises(GitSnapshotError) as git_to:
                        _push_single_commit(
                            repo,
                            snap_no_ptr.commit_sha,
                            "refs/runs/t-to-git",
                            "https://10.200.0.209:3000/z50061746/dump_repo.git",
                            "tok",
                            user="z50061746",
                        )
                self.assertIn("代码快照推送超时", str(git_to.exception))
                self.assertIn("Git LFS", str(git_to.exception))
                self.assertIn(
                    "LITE_ACTIONS_GIT_PUSH_TIMEOUT_SEC", str(git_to.exception)
                )

                # Real bare-repo E2E: receive.unpackLimit=1 + receive.maxInputSize=1m rejects 2MiB tracked.bin with repo path & LFS migrate hint
                capped_bare = Path(tmp) / "capped.git"
                subprocess.run(
                    ["git", "init", "--bare", str(capped_bare)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                _git(capped_bare, "config", "receive.unpackLimit", "1")
                _git(capped_bare, "config", "receive.maxInputSize", "1m")
                with mock.patch(
                    "lite_actions_cli.git_snapshot.shutil.which", return_value=None
                ):
                    with self.assertRaises(GitSnapshotError) as max_sz:
                        _push_single_commit(
                            repo,
                            snap_no_ptr.commit_sha,
                            "refs/runs/t-maxsz",
                            str(capped_bare),
                            "tok",
                            user="z50061746",
                        )
                    with self.assertRaises(GitSnapshotError) as other_err:
                        _push_single_commit(
                            repo,
                            snap_no_ptr.commit_sha,
                            "refs/runs/t-other",
                            str(Path(tmp) / "missing.git"),
                            "tok",
                            user="z50061746",
                        )
                self.assertIn(str(repo.resolve()), str(max_sz.exception))
                self.assertIn("超过服务端上限", str(max_sz.exception))
                self.assertIn("git lfs migrate import", str(max_sz.exception))
                self.assertIn("/mnt/share/users/", str(max_sz.exception))
                self.assertNotIn("超过服务端上限", str(other_err.exception))

                # Submodule untracked large file error includes submodule relative path prefix
                sub = Path(tmp) / "sub_up"
                _init_repo(sub, {"lib.py": "x = 1\n"})
                super_repo = Path(tmp) / "super_dump"
                _init_repo(super_repo, {"main.py": "pass\n"})
                _git(
                    super_repo,
                    "-c",
                    "protocol.file.allow=always",
                    "submodule",
                    "add",
                    str(sub),
                    "deps/sub",
                )
                _git(super_repo, "commit", "-m", "add sub")
                (super_repo / "deps" / "sub" / "core.dump").write_bytes(
                    b"D" * (1200 * 1024)
                )
                with self.assertRaises(GitSnapshotError) as sub_ctx:
                    freeze_git_snapshot(super_repo, "z50061746")
                self.assertIn("deps/sub/core.dump", str(sub_ctx.exception))

                # Removed --allow-large-untracked flag is rejected by CLI parser
                with (
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as sysexit,
                ):
                    cli_mod.build_parser().parse_args(
                        [
                            "submit",
                            "--task-name",
                            "t",
                            "--cmd",
                            "true",
                            "--allow-large-untracked",
                        ]
                    )
                self.assertEqual(sysexit.exception.code, 2)


class TestCLISubcommands(unittest.TestCase):
    def test_submit_payload_contract_ensure_repo_and_push_failure_no_enqueue(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            cfg = home / ".config" / "lite-actions"
            cfg.mkdir(parents=True)
            (cfg / "gitea.token").write_text("tok\n", encoding="utf-8")
            os.chmod(cfg / "gitea.token", 0o600)

            repo = base / "vllm-ascend"
            _init_repo(repo, {"run.sh": "echo ok\n"})
            bare_root = base / "bares"
            bare_repo = bare_root / "alice" / "vllm-ascend.git"
            bare_repo.mkdir(parents=True)
            _git(bare_repo, "init", "--bare", "-b", "main")
            git_cfg = base / "gitconfig"
            git_cfg.write_text(
                f'[url "{bare_root}/"]\n\tinsteadOf = https://10.200.0.209:3000/\n',
                encoding="utf-8",
            )

            calls: list[tuple[str, dict]] = []

            def fake_rpc(action, payload=None, **_kw):
                calls.append((action, payload or {}))
                if action == "commit_and_push":
                    return {
                        "image_ref": f"10.200.0.209:5000/alice/vllm-ascend@{VALID_DIGEST_A}",
                        "image_digest": VALID_DIGEST_A,
                        "writable_bytes": 1024,
                    }
                if action == "ensure_repo":
                    return {"repo": "alice/vllm-ascend"}
                if action == "submit":
                    req_to = payload["payload"]["timeout_minute"]
                    return {
                        "task": {
                            "task_id": payload["payload"]["task_id"],
                            "version_id": payload["payload"]["version_id"],
                            "queue_pos": 1,
                            "timeout_minute": min(req_to, 30),
                        }
                    }
                if action == "list":
                    return {
                        "tasks": [
                            {
                                "task_id": f"t-q{i}",
                                "user_id": "alice",
                                "task_name": f"job{i}",
                                "nnodes": 1,
                                "ngpus_per_node": 8,
                                "status": "queued",
                                "queue_pos": i,
                            }
                            for i in range(1, 7)
                        ]
                    }
                raise AssertionError(f"unexpected {action}")

            env = {"HOME": str(home), "GIT_CONFIG_GLOBAL": str(git_cfg)}
            with (
                mock.patch.object(cli_mod, "agent_rpc", side_effect=fake_rpc),
                mock.patch.object(
                    cli_mod, "get_current_username", return_value="alice"
                ),
            ):
                rc, out, err = _run_cli(
                    [
                        "submit",
                        "--task-name",
                        "exp",
                        "--repo-path",
                        str(repo),
                        "--env",
                        "LD_LIBRARY_PATH=/lib:${LD_LIBRARY_PATH:-}",
                        "--cmd",
                        "echo $NODE_RANK",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(rc, 0, msg=err)
                self.assertEqual(
                    [c[0] for c in calls], ["commit_and_push", "ensure_repo", "submit"]
                )
                sub_p = calls[2][1]["payload"]
                self.assertEqual(
                    sub_p["env"]["global"]["LD_LIBRARY_PATH"],
                    "/lib:${LD_LIBRARY_PATH:-}",
                )
                self.assertEqual(sub_p["commands"]["0"], "echo $NODE_RANK")
                self.assertEqual(sub_p["image_ref"].count("@sha256:"), 1)

                # Clamped timeout surfaces warning in both --json and text output
                rc_cj, out_cj, err_cj = _run_cli(
                    [
                        "submit",
                        "--task-name",
                        "clamped-j",
                        "--repo-path",
                        str(repo),
                        "--image",
                        VALID_IMAGE_A,
                        "--timeout-minute",
                        "90",
                        "--cmd",
                        "true",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(rc_cj, 0, msg=err_cj)
                self.assertIn(
                    "已按 30m 提交", " ".join(json.loads(out_cj).get("warnings", []))
                )
                rc_ct, out_ct, err_ct = _run_cli(
                    [
                        "submit",
                        "--task-name",
                        "clamped-t",
                        "--repo-path",
                        str(repo),
                        "--image",
                        VALID_IMAGE_A,
                        "--timeout-minute",
                        "90",
                        "--cmd",
                        "true",
                    ],
                    env=env,
                )
                self.assertEqual(rc_ct, 0)
                self.assertIn("已按 30m 提交", err_ct)
                # Text submit prints top 5 lines of `lite-actions list` (header + 4 rows)
                table_lines = [
                    line
                    for line in out_ct.splitlines()
                    if line.startswith("TASK_ID") or line.startswith("t-q")
                ]
                self.assertEqual(len(table_lines), 5)
                self.assertTrue(table_lines[0].startswith("TASK_ID"))

                # Regression: list --mine MUST NOT send user_id (agent uses SO_PEERCRED)
                calls.clear()
                rc_l, _, err_l = _run_cli(["list", "--mine"], env=env)
                self.assertEqual(rc_l, 0, msg=err_l)
                self.assertEqual(calls[0][0], "list")
                self.assertTrue(calls[0][1]["mine"])
                self.assertNotIn("user_id", calls[0][1])

                # Push failure MUST NOT call submit
                calls.clear()
                rc_fail, _, _ = _run_cli(
                    [
                        "submit",
                        "--task-name",
                        "fail",
                        "--repo-path",
                        str(repo),
                        "--image",
                        VALID_IMAGE_A,
                        "--cmd",
                        "true",
                    ],
                    env={
                        "HOME": str(home),
                        "LITE_ACTIONS_GITEA_URL": "file:///nonexistent/path",
                    },
                )
                self.assertEqual(rc_fail, 1)
                self.assertNotIn("submit", [c[0] for c in calls])

                # Missing Gitea token fails upfront BEFORE commit_and_push
                calls.clear()
                rc_notok, _, err_notok = _run_cli(
                    [
                        "submit",
                        "--task-name",
                        "notok",
                        "--repo-path",
                        str(repo),
                        "--cmd",
                        "true",
                    ],
                    env={"HOME": str(base / "empty_home")},
                )
                self.assertEqual(rc_notok, 1)
                self.assertIn("lite-actions login", err_notok)
                self.assertEqual(calls, [])

                # Loose token permissions emit warning
                os.chmod(cfg / "gitea.token", 0o644)
                calls.clear()
                rc_w, out_w, _ = _run_cli(
                    [
                        "submit",
                        "--task-name",
                        "warn",
                        "--repo-path",
                        str(repo),
                        "--image",
                        VALID_IMAGE_A,
                        "--cmd",
                        "true",
                        "--json",
                    ],
                    env=env,
                )
                self.assertEqual(rc_w, 0)
                self.assertTrue(
                    any("chmod 600" in w for w in json.loads(out_w).get("warnings", []))
                )

    def test_logs_follow_offset_tail_dedup_cancel_error_and_unreachable_socket(self):
        # 1. logs -f: tail sent only on first poll, offset advances, and identical CC last_20_lines are deduplicated!
        seen_reqs: list[dict] = []
        responses = iter(
            [
                {"lines": ["line1", "line2"], "offset": 0, "done": False},
                {
                    "lines": ["line1", "line2"],
                    "offset": 0,
                    "done": False,
                },  # duplicate CC window -> no spam
                {
                    "lines": ["line2", "line3"],
                    "offset": 0,
                    "done": False,
                },  # shifted CC window -> prints only line3
                {"lines": ["line4"], "offset": 42, "done": True},
            ]
        )

        def fake_logs_rpc(action, payload=None, **_kw):
            if action == "logs":
                seen_reqs.append(dict(payload or {}))
                return next(responses)
            if action == "cancel":
                raise cli_mod.AgentError("E_FORBIDDEN: not owner")
            raise AssertionError(action)

        with (
            mock.patch.object(cli_mod, "agent_rpc", side_effect=fake_logs_rpc),
            mock.patch.object(cli_mod.time, "sleep"),
        ):
            rc, out, err = _run_cli(["logs", "t1", "-f", "--tail", "20"])
            self.assertEqual(rc, 0, msg=err)
            self.assertEqual(out.splitlines(), ["line1", "line2", "line3", "line4"])
            self.assertEqual(seen_reqs[0].get("tail"), 20)
            self.assertNotIn("tail", seen_reqs[1])

            rc_c, _, err_c = _run_cli(["cancel", "t1"])
            self.assertEqual(rc_c, 1)
            self.assertIn("E_FORBIDDEN: not owner", err_c)

        # 2. Completed task logs: normalizes both task-root and legacy /node0 result_dir for --node 1,
        # and deduplicates tail when -f transitions to done=True with shared_log
        with tempfile.TemporaryDirectory() as tmp:
            task_root = Path(tmp) / "results" / "alice" / "t2"
            (task_root / "node0").mkdir(parents=True)
            (task_root / "node1").mkdir(parents=True)
            (task_root / "node0" / "run.log").write_text(
                "n0-line1\nn0-line2\n", encoding="utf-8"
            )
            (task_root / "node1" / "run.log").write_text(
                "n1-a\nn1-b\nn1-c\n", encoding="utf-8"
            )

            with mock.patch.object(
                cli_mod,
                "agent_rpc",
                return_value={
                    "lines": [],
                    "done": True,
                    "result_dir": str(task_root / "node0"),
                },
            ):
                rc_n1, out_n1, err_n1 = _run_cli(["logs", "t2", "--node", "1"])
            self.assertEqual(rc_n1, 0, msg=err_n1)
            self.assertEqual(out_n1.splitlines(), ["n1-a", "n1-b", "n1-c"])

            seq = iter(
                [
                    {"lines": ["n1-a", "n1-b"], "offset": 0, "done": False},
                    {
                        "lines": [],
                        "offset": 0,
                        "done": True,
                        "result_dir": str(task_root),
                    },
                ]
            )
            with (
                mock.patch.object(
                    cli_mod, "agent_rpc", side_effect=lambda *a, **kw: next(seq)
                ),
                mock.patch.object(cli_mod.time, "sleep"),
            ):
                rc_f, out_f, err_f = _run_cli(["logs", "t2", "-f", "--node", "1"])
            self.assertEqual(rc_f, 0, msg=err_f)
            self.assertEqual(out_f.splitlines(), ["n1-a", "n1-b", "n1-c"])

        # 3. Unreachable socket yields helpful message mentioning doctor
        rc_u, _, err_u = _run_cli(
            ["list"],
            env={"LITE_ACTIONS_AGENT_SOCK": "/tmp/nonexistent-lite-actions-agent.sock"},
        )
        self.assertEqual(rc_u, 1)
        self.assertIn("doctor", err_u)

        # 4. format_devices displays busy/idle timeout ceiling (incl. Sunday idle, <15m clamp, same-hour, invalid/bool rejection)
        from lite_actions_cli.formatting import format_devices

        pol = {
            "day_timeout_min": 30,
            "night_timeout_min": 120,
            "night_start_hour": 22,
            "night_end_hour": 9,
        }
        dev_payload = {
            "pools": [{"pool_name": "a5-share-blue", "qrun_policy": pol}],
            "nodes": [],
        }
        # 2026-12-17 14:00+08 (Thu busy), 2026-12-17 23:00+08 (Thu idle), 2026-12-20 14:00+08 (Sun all-day idle)
        self.assertIn(
            "默认 15m / 当前上限 30m（忙 30m / 闲 22:00-09:00及周日 120m，按调度时间生效）",
            format_devices(dev_payload, now_sec=1797487200),
        )
        self.assertIn(
            "默认 15m / 当前上限 120m（忙 30m / 闲 22:00-09:00及周日 120m，按调度时间生效）",
            format_devices(dev_payload, now_sec=1797519600),
        )
        self.assertIn(
            "默认 15m / 当前上限 120m（忙 30m / 闲 22:00-09:00及周日 120m，按调度时间生效）",
            format_devices(dev_payload, now_sec=1797746400),
        )
        # Custom timezone (UTC): 2026-12-17 14:00+08 == 06:00 UTC (idle).
        utc_payload = {
            "pools": [
                {
                    "pool_name": "a5-share-blue",
                    "qrun_policy": {**pol, "timezone": "UTC"},
                }
            ],
            "nodes": [],
        }
        self.assertIn(
            "默认 15m / 当前上限 120m", format_devices(utc_payload, now_sec=1797487200)
        )
        small_pol = {
            "day_timeout_min": 10,
            "night_timeout_min": 60,
            "night_start_hour": 9,
            "night_end_hour": 9,
        }
        self.assertIn(
            "默认 10m / 当前上限 10m（忙 10m（全周），按调度时间生效）",
            format_devices(
                {"pools": [{"pool_name": "p", "qrun_policy": small_pol}], "nodes": []},
                now_sec=1797746400,
            ),
        )
        for bad_pol in (
            {
                "day_timeout_min": True,
                "night_timeout_min": 10,
                "night_start_hour": 22,
                "night_end_hour": 9,
            },
            {
                "day_timeout_min": 0,
                "night_timeout_min": 10,
                "night_start_hour": 22,
                "night_end_hour": 9,
            },
            {
                "day_timeout_min": 30,
                "night_timeout_min": 120,
                "night_start_hour": 25,
                "night_end_hour": 9,
            },
        ):
            self.assertNotIn(
                "TIMEOUT:",
                format_devices(
                    {"pools": [{"pool_name": "p", "qrun_policy": bad_pol}], "nodes": []}
                ),
            )


if __name__ == "__main__":
    unittest.main()
