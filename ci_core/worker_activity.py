"""Coordinate Worker job admission with the local automatic updater."""

import fcntl
import os
import stat
import time
from contextlib import contextmanager

from ci_core.permissions import DIAGNOSTIC_DIR_MODE, PRIVATE_FILE_MODE


@contextmanager
def _named_lock(ready_file, suffix: str, *, create: bool = False):
    path = ready_file.with_name(ready_file.name + suffix)
    if create:
        path.parent.mkdir(mode=DIAGNOSTIC_DIR_MODE, parents=True, exist_ok=True)
    flags = (os.O_RDWR | os.O_CREAT if create else os.O_RDONLY) | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, PRIVATE_FILE_MODE)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("invalid_lock_file")
        if create:
            os.fchmod(fd, PRIVATE_FILE_MODE)
        stream = os.fdopen(fd, "ab" if create else "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


def activity_lock(ready_file, *, create: bool = False):
    return _named_lock(ready_file, ".activity.lock", create=create)


def upgrade_lock(ready_file, *, create: bool = False):
    return _named_lock(ready_file, ".upgrade.lock", create=create)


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


def try_lock(stream) -> bool:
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
