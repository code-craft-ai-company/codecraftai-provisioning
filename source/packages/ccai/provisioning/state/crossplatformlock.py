"""
    .. module:: crossplatformlock
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Cross-platform advisory file lock context manager.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import errno
import os
import time

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ccai.provisioning.state.provisioninglocktimeouterror import (
    ProvisioningLockTimeoutError
)

if os.name == "nt":
    import msvcrt
else:
    import fcntl


# errno values meaning "the lock is held by someone else".
_LOCK_HELD_ERRNOS = frozenset(
    value for value in (getattr(errno, "EAGAIN", None),
                        getattr(errno, "EWOULDBLOCK", None),
                        getattr(errno, "EACCES", None),
                        getattr(errno, "EDEADLK", None),
                        getattr(errno, "EDEADLOCK", None))
    if value is not None
)


def _try_lock(*, fd: int) -> bool:
    """
        Try once to take an exclusive, non-blocking OS lock on ``fd``.

        :param fd: An open file descriptor of the lock file.

        :returns: True when the lock was taken, False when another process
                  (or another descriptor) holds it.
    """
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rtnval = True
    except OSError as xcpt:
        # Only "held elsewhere" is a retry: the caller polls until its own
        # timeout, which is the contract of this function.  Anything else
        # (a bad descriptor, an I/O error) propagates.
        if xcpt.errno not in _LOCK_HELD_ERRNOS:
            raise
        rtnval = False
    return rtnval


def _unlock(*, fd: int) -> None:
    """
        Release the OS lock taken by :func:`_try_lock`.

        :param fd: The locked file descriptor.
    """
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
    return


@contextmanager
def cross_platform_lock(*, path: Path,
                        timeout_seconds: float = 30.0,
                        poll_interval_seconds: float = 0.1
                        ) -> Iterator[None]:
    """
        Acquire an advisory, exclusive OS file lock on ``path``.

        Uses ``fcntl.flock`` on POSIX and ``msvcrt.locking`` on Windows on a
        persistent lock file.  The operating system releases the lock when
        the holder exits, so a crashed or killed process can never leave a
        stale lock behind (MYT-401); a lock file left by an older
        create-exclusive implementation is simply reused.  The lock file is
        kept on release: deleting it would let a waiter that already opened
        it and a newcomer that creates a fresh file both "hold" the lock.

        :param path: Lock file Path.
        :param timeout_seconds: Maximum wait before raising.
        :param poll_interval_seconds: Sleep between attempts.

        :raises: ProvisioningLockTimeoutError
    """
    deadline = time.monotonic() + timeout_seconds
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while not _try_lock(fd=fd):
            if time.monotonic() >= deadline:
                err_msg = (
                    "Timed out waiting for provisioning index lock "
                    "({}s) at {}".format(timeout_seconds, path)
                )
                raise ProvisioningLockTimeoutError(err_msg)
            time.sleep(poll_interval_seconds)
        try:
            yield
        finally:
            _unlock(fd=fd)
    finally:
        os.close(fd)
    return
