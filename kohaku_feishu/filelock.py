"""Advisory file locks (``fcntl`` on POSIX, ``msvcrt`` on Windows).

Adapted from kt-qqbot v0.3.2 (Apache-2.0) ``kt_qqbot/filelock.py`` with
changes: ``msvcrt.LK_LOCK`` only waits ~10 s and then raises
``EDEADLK``/``EACCES``, which breaks long blocking waits under contention —
the Windows path now polls ``LK_NBLCK`` with a short sleep until it wins or
the deadline passes, so a blocking acquire really blocks.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

# How long a blocking acquire keeps retrying (seconds).
_BLOCK_TIMEOUT = 10.0
_RETRY_SLEEP = 0.02


class LockTimeout(OSError):
    """A blocking acquire gave up after ``_BLOCK_TIMEOUT`` seconds.

    Raised instead of a raw OSError so a caller can distinguish "the lock
    is stuck" from a real IO failure; the fd is closed exactly once.
    """


class FileLock:
    """An exclusive lock on a file, held until :meth:`release`."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        """Return whether this object holds the lock."""
        return self._fd is not None

    def acquire(self, *, blocking: bool = True) -> bool:
        """Take the lock; with ``blocking=False`` return False when it is taken.

        A blocking acquire retries for up to ``_BLOCK_TIMEOUT`` seconds and
        then raises :class:`LockTimeout` (Windows ``msvcrt.LK_LOCK`` would
        only wait ~10 s and raise ``EDEADLK``; ``fcntl`` blocks natively).
        The fd is closed exactly once on every failure path.
        """
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        closed = False
        try:
            if os.name == "nt":
                deadline = time.monotonic() + _BLOCK_TIMEOUT
                while True:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if not blocking or time.monotonic() >= deadline:
                            os.close(fd)
                            closed = True
                            if blocking:
                                raise LockTimeout(
                                    f"file lock busy for more than "
                                    f"{_BLOCK_TIMEOUT}s: {self.path}"
                                ) from None
                            return False
                        time.sleep(_RETRY_SLEEP)
            else:
                flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
                try:
                    fcntl.flock(fd, flags)
                except OSError:
                    os.close(fd)
                    closed = True
                    if blocking:
                        raise
                    return False
        except OSError:
            if not closed:
                os.close(fd)
            raise
        self._fd = fd
        return True

    def release(self) -> None:
        """Drop the lock."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
