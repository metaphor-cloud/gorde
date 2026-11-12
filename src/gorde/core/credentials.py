"""No credential ever reaches argv.

`ps` is world-readable, so secrets are passed to client tools through files in a 0700
directory (0600 each) or through environment variables, and the directory is removed in a
`finally` - including on signal, because `handle_signals()` turns SIGTERM into an exception.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from pathlib import Path
from types import TracebackType

from gorde.core.logging import log


class CredentialDir:
    """A private temporary directory for credential files.

    Use as a context manager. `write(name, content)` creates a 0600 file and returns its path.
    """

    def __init__(self, parent: Path | None = None) -> None:
        self._parent = parent
        self.path: Path | None = None

    def __enter__(self) -> CredentialDir:
        if self._parent is not None:
            self._parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = Path(tempfile.mkdtemp(prefix="gorde-cred-", dir=self._parent))
        os.chmod(self.path, 0o700)
        return self

    def write(self, name: str, content: str | bytes) -> Path:
        assert self.path is not None, "CredentialDir used outside its context"
        target = self.path / name
        data = content.encode() if isinstance(content, str) else content
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.chmod(target, 0o600)
        return target

    def cleanup(self) -> None:
        if self.path is None:
            return
        path, self.path = self.path, None
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            log.error("credential dir not removed", reason="credential_cleanup_failed", path=path)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cleanup()


def assert_private(path: Path) -> None:
    """Raise if `path` is readable by group or others."""
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise PermissionError(f"{path} has mode {oct(mode)}, expected no group/other bits")
