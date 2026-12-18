"""Coordinate Worker job admission with the local automatic updater."""

import fcntl
import time
from contextlib import contextmanager

from ci_core.permissions import DIAGNOSTIC_DIR_MODE


def _open_lock_stream(path, *, create=False):
    if create:
        path.parent.mkdir(mode=DIAGNOSTIC_DIR_MODE, parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError("unsafe_lock_link")
    return path.open("ab" if create else "rb")


@contextmanager
def activity_lock(ready_file, *, create=False):
    path = ready_file.with_name(ready_file.name + ".activity.lock")
    try:
        stream = _open_lock_stream(path, create=create)
    except FileNotFoundError:
        if create:
            raise
        # Releases predating the activity lock can still be upgraded.
        yield None
        return
    with stream:
        yield stream


@contextmanager
def upgrade_lock(ready_file, *, create=False):
    path = ready_file.with_name(ready_file.name + ".upgrade.lock")
    try:
        stream = _open_lock_stream(path, create=create)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    with stream:
        yield stream


@contextmanager
def request_upgrade(ready_file):
    """Hold an exclusive kernel flock signaling the Worker to freeze new admissions."""
    with upgrade_lock(ready_file, create=True) as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield stream
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def upgrade_requested(stream) -> bool:
    """Return True if an updater currently holds the upgrade drain lock."""
    if stream is None:
        return False
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    return False


def try_lock(stream):
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def wait_for_lock(stream, *, timeout: float = 0.0, poll_interval: float = 0.25) -> bool:
    """Acquire stream exclusively, retrying up to timeout seconds while draining."""
    if try_lock(stream):
        return True
    if timeout <= 0:
        return False
    deadline = time.monotonic() + float(timeout)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll_interval, remaining))
        if try_lock(stream):
            return True
