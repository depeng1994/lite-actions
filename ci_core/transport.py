"""SSH transport: canonical aliases, optional trusted existing-container binding."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from ci_core.permissions import PRIVATE_DIR_MODE

_DEFAULT_CONTROL_PERSIST = 120
_THREAD_LOCAL = threading.local()


@contextmanager
def no_multiplex():
    """Disable SSH ControlMaster multiplexing on the current thread."""
    prev = getattr(_THREAD_LOCAL, "multiplex", True)
    _THREAD_LOCAL.multiplex = False
    try:
        yield
    finally:
        _THREAD_LOCAL.multiplex = prev


def _control_persist() -> int:
    raw = os.environ.get("LITE_ACTIONS_SSH_CONTROL_PERSIST")
    if raw is None or not raw.strip():
        return _DEFAULT_CONTROL_PERSIST
    try:
        return max(0, int(raw.strip()))
    except ValueError:
        return _DEFAULT_CONTROL_PERSIST


def _control_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    path = Path(base) / f"la-cm-{os.getuid()}"
    # Keep ControlPath (<dir>/%C, where %C is 40 chars) safely under sun_path limits.
    if len(str(path)) + 42 >= 100:
        path = Path("/tmp") / f"la-cm-{os.getuid()}"
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    try:
        os.chmod(path, PRIVATE_DIR_MODE)
    except OSError:
        pass
    return path


def multiplex_options(*, multiplex: bool | None = None) -> list[str]:
    use_mux = (
        getattr(_THREAD_LOCAL, "multiplex", True) if multiplex is None else multiplex
    )
    persist = _control_persist() if use_mux else 0
    if persist <= 0:
        return ["-o", "ControlMaster=no", "-o", "ControlPath=none"]
    return [
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPersist={persist}",
        "-o",
        f"ControlPath={_control_dir()}/%C",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=2",
    ]


def command(host, script, *, multiplex: bool | None = None):
    alias, sep, container = host.partition("/")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,100}", alias):
        raise ValueError("invalid SSH alias")
    if sep and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", container):
        raise ValueError("invalid container identity")
    remote = (
        ("docker exec -i " + shlex.quote(container) + " " if sep else "")
        + "bash -lc "
        + shlex.quote(script)
    )
    return [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=30",
        *multiplex_options(multiplex=multiplex),
        "-o",
        "ServerAliveInterval=25",
        alias,
        remote,
    ]


def run(host, script, *, timeout=90, check=True, stdin=None, input=None):
    is_text = (stdin is None and input is None) or isinstance(input, str)
    kwargs = {"capture_output": True, "text": is_text, "timeout": timeout}
    if stdin is not None:
        kwargs["stdin"] = stdin
    if input is not None:
        kwargs["input"] = input
    use_mux = getattr(_THREAD_LOCAL, "multiplex", True)
    can_fallback = use_mux and _control_persist() > 0 and stdin is None
    try:
        result = subprocess.run(command(host, script, multiplex=use_mux), **kwargs)
    except subprocess.TimeoutExpired:
        if not can_fallback:
            raise
        result = subprocess.run(command(host, script, multiplex=False), **kwargs)
    else:
        if result.returncode == 255 and can_fallback:
            result = subprocess.run(command(host, script, multiplex=False), **kwargs)
    if check and result.returncode:
        raise RuntimeError(f"SSH operation failed on {host}: exit={result.returncode}")
    return result
