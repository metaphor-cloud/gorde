"""Per-job lock file so an overrunning job cannot be double-started by the next cron tick."""

from __future__ import annotations

import contextlib
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

from gorde.core.errors import LockHeldError
from gorde.core.logging import log

if sys.platform == "win32":
    import msvcrt

    LOCK_OFFSET = 4096  # past the pid text, which must stay readable while locked

    def _try_lock(fd: int) -> bool:
        try:
            os.lseek(fd, LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        with contextlib.suppress(OSError):
            os.lseek(fd, LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


@contextlib.contextmanager
def job_lock(lock_dir: Path, job: str) -> Iterator[Path]:
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = lock_dir / f"{_safe_name(job)}.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd):
            holder = ""
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                holder = os.read(fd, 64).decode(errors="replace").strip()
            log.warn(
                "lock held by another run", reason="lock_held", job=job, lock=path, holder=holder
            )
            raise LockHeldError(
                f"job {job!r} is already running (lock {path}, pid {holder or '?'})",
                reason="lock_held",
                job=job,
                lock=str(path),
                holder=holder,
            )
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, str(os.getpid()).encode())
        log.debug("lock acquired", job=job, lock=path)
        yield path
    finally:
        _unlock(fd)
        os.close(fd)
