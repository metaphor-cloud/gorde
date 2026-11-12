"""gorde-owned staging directory: 0700, free-space checked, removed in `finally`."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from types import TracebackType

from gorde.core.errors import PreflightError
from gorde.core.logging import log


def free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists():
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


class StagingDir:
    def __init__(self, root: Path, job: str, *, required_free_bytes: int = 0) -> None:
        self.root = root
        self.job = job
        self.required_free_bytes = required_free_bytes
        self.path: Path | None = None

    def __enter__(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        free = free_bytes(self.root)
        if self.required_free_bytes and free < self.required_free_bytes:
            log.error(
                "staging free space below requirement",
                reason="staging_no_space",
                path=self.root,
                free_bytes=free,
                required_bytes=self.required_free_bytes,
            )
            raise PreflightError(
                f"staging {self.root} has {free} bytes free, need {self.required_free_bytes}",
                reason="staging_no_space",
                free_bytes=free,
                required_bytes=self.required_free_bytes,
            )
        self.path = Path(tempfile.mkdtemp(prefix=f"{_safe(self.job)}-", dir=self.root))
        os.chmod(self.path, 0o700)
        log.debug("staging dir created", path=self.path, free_bytes=free)
        return self.path

    def cleanup(self) -> None:
        if self.path is None:
            return
        path, self.path = self.path, None
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            log.error("staging dir not removed", reason="staging_cleanup_failed", path=path)
        else:
            log.debug("staging dir removed", path=path)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cleanup()
