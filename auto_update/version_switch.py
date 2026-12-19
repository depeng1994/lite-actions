"""Atomic code version switch and systemd Worker lifecycle.

No worker ID/zone logic belongs in this module.
"""

from __future__ import annotations

import http.client
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from auto_update.check_source import SourceError, checkout_sha, git
from ci_core.permissions import PRIVATE_DIR_MODE
from ci_core.worker_ready import verify_ready

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_UNIT = re.compile(r"[A-Za-z0-9_.@:-]+\.service\Z")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_BUILD_PATH = "/usr/local/bin:/usr/bin:/bin"
DEFAULT_CC_HEALTH_URL = "http://127.0.0.1:8788/api/v1/public/cluster"
_CC_REQUIRED_FILES = (
    "src/app.ts",
    "src/adapters/nodeServer.ts",
    "scripts/seed.mjs",
    "scripts/start-node-server.mjs",
)
_CC_SOURCE_DIRS = ("src", "scripts", "migrations", "config")
_BINDINGS = ("config", "state", "logs", "cache")
_EXTERNAL = (
    "/etc/lite-actions/",
    "/var/lib/lite-actions/",
    "/var/log/lite-actions/",
    "/var/cache/lite-actions/",
)


class SwitchError(RuntimeError):
    """Code switch failed; no shell output included."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, "redirect_blocked", headers, fp
        )


def validate_health_url(url: str) -> None:
    if not url or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        raise SwitchError("invalid_control_center_health_url")
    p = urllib.parse.urlsplit(url)
    if (
        p.scheme != "http"
        or p.hostname not in _LOOPBACK_HOSTS
        or p.username is not None
        or p.password is not None
        or p.fragment
        or not p.path.startswith("/")
    ):
        raise SwitchError("invalid_control_center_health_url")
    try:
        port = p.port
    except ValueError as exc:
        raise SwitchError("invalid_control_center_health_url") from exc
    if port is not None and not (1 <= port <= 65535):
        raise SwitchError("invalid_control_center_health_url")


def _run_offline_cmd(cmd: list[str], *, cwd: Path, timeout: int, err: str) -> None:
    try:
        res = subprocess.run(
            cmd,
            cwd=str(cwd),
            env={"PATH": _BUILD_PATH},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SwitchError(err) from exc
    if res.returncode != 0:
        raise SwitchError(err)


def _check_no_symlinks(worker_dir: Path) -> None:
    for dname in _CC_SOURCE_DIRS:
        root = worker_dir / dname
        if root.is_symlink():
            raise SwitchError("control_center_missing_files")
        if not root.exists():
            continue
        if not root.is_dir():
            raise SwitchError("control_center_missing_files")
        for cur_root, dirnames, filenames in os.walk(root, followlinks=False):
            cur = Path(cur_root)
            for name in (*dirnames, *filenames):
                if (cur / name).is_symlink():
                    raise SwitchError("control_center_missing_files")


def has_built_control_center(release_dir: Path) -> bool:
    """Return True only when control-center/worker/dist/app.mjs is a non-empty non-symlink file."""
    cur = release_dir
    for part in ("control-center", "worker", "dist"):
        cur = cur / part
        if cur.is_symlink() or not cur.is_dir():
            return False
    app = cur / "app.mjs"
    try:
        st = app.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def build_control_center(release_dir: Path) -> Path:
    """Pre-build dist/app.mjs and syntax-check Node entrypoints inside an immutable release."""
    cc_dir = release_dir / "control-center"
    worker_dir = cc_dir / "worker"
    if (
        cc_dir.is_symlink()
        or not cc_dir.is_dir()
        or worker_dir.is_symlink()
        or not worker_dir.is_dir()
    ):
        raise SwitchError("control_center_missing")
    _check_no_symlinks(worker_dir)
    if (
        any(not (worker_dir / r).is_file() for r in _CC_REQUIRED_FILES)
        or not (worker_dir / "migrations").is_dir()
    ):
        raise SwitchError("control_center_missing_files")
    cli_dir = release_dir / "lite_actions_cli"
    cli_contract = cli_dir / "contract.json"
    if (
        cli_dir.is_symlink()
        or not cli_dir.is_dir()
        or cli_contract.is_symlink()
        or not cli_contract.is_file()
    ):
        raise SwitchError("control_center_missing_files")
    node_bin = shutil.which("node", path=_BUILD_PATH)
    if not node_bin:
        raise SwitchError("node_not_found")
    esbuild_bin = shutil.which("esbuild", path=_BUILD_PATH)
    if not esbuild_bin:
        raise SwitchError("esbuild_not_found")

    dist_dir = worker_dir / "dist"
    if dist_dir.is_symlink() or (dist_dir.exists() and not dist_dir.is_dir()):
        raise SwitchError("control_center_unsafe_dist")
    dist_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".app-", suffix=".mjs", dir=dist_dir)
    os.close(fd)
    tmp_out = Path(tmp_name)
    outfile = dist_dir / "app.mjs"
    try:
        _run_offline_cmd(
            [
                esbuild_bin,
                str(worker_dir / "src" / "app.ts"),
                "--bundle",
                "--format=esm",
                "--platform=node",
                f"--outfile={tmp_out}",
            ],
            cwd=worker_dir,
            timeout=120,
            err="control_center_build_failed",
        )
        if not tmp_out.is_file() or tmp_out.stat().st_size == 0:
            raise SwitchError("control_center_build_failed")
        for target in (
            tmp_out,
            worker_dir / "scripts" / "seed.mjs",
            worker_dir / "scripts" / "start-node-server.mjs",
        ):
            _run_offline_cmd(
                [node_bin, "--check", str(target)],
                cwd=worker_dir,
                timeout=30,
                err="control_center_syntax_error",
            )
        with tmp_out.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp_out, outfile)
        dfd = os.open(dist_dir, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        tmp_out.unlink(missing_ok=True)
    return outfile


def control_center_changed(release_dir: Path, old_sha: str, target_sha: str) -> bool:
    """Return True if control-center/worker or shared CLI contract changed."""
    if not (_SHA.fullmatch(old_sha) and _SHA.fullmatch(target_sha)):
        return True
    try:
        diff = git(
            [
                "-C",
                str(release_dir),
                "diff",
                "--name-only",
                old_sha,
                target_sha,
                "--",
                "control-center/worker",
                "lite_actions_cli/contract.json",
            ],
            timeout=15,
        )
    except SourceError:
        return True
    return bool(diff.strip())


def wait_http_ready(
    unit: str, health_url: str, *, timeout: int = 30, poll_interval: float = 0.25
) -> float:
    """Wait until systemd unit is active and loopback health URL returns HTTP 200."""
    validate_health_url(health_url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    start = time.monotonic()
    deadline = start + timeout
    while time.monotonic() < deadline:
        if not is_active(unit):
            raise SwitchError("control_center_not_active")
        try:
            with opener.open(health_url, timeout=3) as resp:
                if resp.status == 200:
                    return time.monotonic() - start
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            OSError,
            TimeoutError,
        ):
            pass
        time.sleep(poll_interval)
    raise SwitchError("control_center_health_timeout")


def restart_control_center(unit: str, health_url: str, *, timeout: int = 30) -> float:
    """Unconditionally stop/start Control Center systemd unit and wait for HTTP 200."""
    try:
        systemctl("stop", unit, timeout=60)
    except SwitchError as exc:
        raise SwitchError("control_center_stop_failed") from exc
    if is_active(unit):
        raise SwitchError("control_center_stop_failed")
    try:
        systemctl("start", unit, timeout=45)
    except SwitchError as exc:
        raise SwitchError("control_center_start_failed") from exc
    return wait_http_ready(unit, health_url, timeout=timeout)


def validate_unit(name: str) -> None:
    if not _UNIT.fullmatch(name) or name.startswith("."):
        raise SwitchError("invalid_worker_unit")
    if name == "lite-actions-auto-update.service":
        raise SwitchError("updater_cannot_manage_itself")


def release_at(root: Path, sha: str) -> Path:
    if not _SHA.fullmatch(sha):
        raise SwitchError("invalid_release_sha")
    return root / "releases" / sha


def current_release(root: Path) -> tuple[Path, str]:
    current = root / "current"
    if not current.is_symlink():
        raise SwitchError("current_not_symlink")
    try:
        target = current.resolve(strict=True)
    except OSError as exc:
        raise SwitchError("current_broken") from exc
    sha = target.name
    release_dir = root / "releases"
    if (
        target.parent != release_dir.resolve(strict=True)
        or release_at(root, sha).is_symlink()
    ):
        raise SwitchError("current_outside_releases")
    if checkout_sha(target) != sha:
        raise SwitchError("current_sha_mismatch")
    return target, sha


def prepare_release(root: Path, stage: Path, sha: str, current: Path) -> Path:
    """Do not move task state or secrets into a Git commit."""
    target = release_at(root, sha)
    target.parent.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    if target.exists():
        if checkout_sha(target) != sha:
            raise SwitchError("existing_release_corrupted")
        shutil.rmtree(stage, ignore_errors=True)
        return target
    if checkout_sha(stage) != sha:
        raise SwitchError("candidate_sha_mismatch")
    for name in _BINDINGS:
        link = current / name
        if not link.is_symlink():
            continue
        raw = os.readlink(link)
        if not os.path.isabs(raw):
            raise SwitchError("nonabsolute_external_binding")
        resolved = str(link.resolve(strict=True))
        if not any(resolved.startswith(prefix) for prefix in _EXTERNAL):
            raise SwitchError("unexpected_external_binding")
        dest = stage / name
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        elif dest.is_dir():
            shutil.rmtree(dest)
        os.symlink(resolved, dest)
    # A same-filesystem rename of an immutable, complete checkout.
    os.replace(stage, target)
    return target


def switch_current(root: Path, target: Path) -> None:
    target = release_at(root, target.name)
    if not target.is_dir() or checkout_sha(target) != target.name:
        raise SwitchError("invalid_switch_target")
    if not (root / "current").is_symlink():
        raise SwitchError("current_not_symlink")
    fd, name = tempfile.mkstemp(prefix=".current-", dir=root)
    os.close(fd)
    os.unlink(name)
    try:
        os.symlink(str(target), name)
        os.replace(name, root / "current")
        dfd = os.open(root, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def systemctl(action: str, unit: str, *, timeout: int = 60) -> str:
    validate_unit(unit)
    if action not in ("stop", "start", "is-active", "show"):
        raise SwitchError("invalid_systemctl_action")
    args = ["systemctl", action, unit]
    if action == "show":
        args = ["systemctl", "show", "-p", "MainPID", "--value", unit]
    try:
        result = subprocess.run(
            args, check=False, capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SwitchError("systemctl_" + action.replace("-", "_") + "_failed") from exc
    if result.returncode:
        raise SwitchError("systemctl_" + action.replace("-", "_") + "_failed")
    return result.stdout.strip()


def is_active(unit: str) -> bool:
    try:
        return systemctl("is-active", unit, timeout=10) == "active"
    except SwitchError:
        return False


def main_pid(unit: str) -> int:
    try:
        pid = int(systemctl("show", unit, timeout=10))
    except ValueError as exc:
        raise SwitchError("invalid_systemd_pid") from exc
    return pid


def stop_worker(unit: str, *, timeout: int = 920) -> None:
    systemctl("stop", unit, timeout=timeout)
    if is_active(unit):
        raise SwitchError("worker_still_active")


def start_worker(unit: str) -> None:
    systemctl("start", unit, timeout=45)


def wait_ready(
    unit: str,
    ready_path: Path,
    sha: str,
    *,
    started_at: float,
    switch_time: float,
    ready_timeout: int = 120,
    pid_timeout: int = 30,
) -> tuple[int, float, float]:
    """Return PID, switch-to-PID seconds, start-to-Ready seconds."""
    limit = time.monotonic() + ready_timeout
    pid = 0
    observed = 0.0
    while time.monotonic() < limit:
        if not is_active(unit):
            raise SwitchError("worker_not_active")
        current_pid = main_pid(unit)
        if current_pid > 0 and not pid:
            pid = current_pid
            observed = time.monotonic() - switch_time
            if observed > pid_timeout:
                raise SwitchError("worker_pid_slo_exceeded")
        if pid and verify_ready(
            ready_path, expected_sha=sha, expected_pid=pid, not_before=started_at
        ):
            return pid, observed, time.monotonic() - (switch_time + 0.0)
        if not pid and time.monotonic() - switch_time > pid_timeout:
            raise SwitchError("worker_pid_timeout")
        time.sleep(0.25)
    raise SwitchError("worker_ready_timeout")


def restore_old(
    root: Path, old: Path, unit: str, ready_path: Path, *, timeout: int = 120
) -> str:
    """Never attest recovery from ActiveState alone on a Ready-capable release."""
    if ready_path.is_symlink():
        raise SwitchError("unsafe_ready_symlink")
    active = is_active(unit)
    current = root / "current"
    already_old = active and current.is_symlink() and current.resolve() == old
    not_before = 0.0
    if not already_old:
        if active:
            stop_worker(unit)
        switch_current(root, old)
        ready_path.unlink(missing_ok=True)
        not_before = time.time()
        start_worker(unit)

    capable = (old / "ci_core" / "worker_ready.py").is_file()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pid = main_pid(unit) if is_active(unit) else 0
        if pid > 0:
            if capable and verify_ready(
                ready_path,
                expected_sha=old.name,
                expected_pid=pid,
                not_before=not_before,
            ):
                return "ready_verified"
            if not capable and Path(f"/proc/{pid}/cwd").resolve() == old:
                return "legacy_process_active"
        time.sleep(0.25)
    raise SwitchError("rollback_worker_unavailable")
