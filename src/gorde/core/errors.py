"""Error hierarchy. Every error maps to an exit code and carries a groupable reason."""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    OK = 0
    CONFIG = 1
    SOURCE = 2
    REPOSITORY = 3
    VERIFICATION = 4
    PARTIAL = 5
    LOCK_HELD = 10
    PREFLIGHT = 11
    INTERRUPTED = 130


class GordeError(Exception):
    exit_code: ExitCode = ExitCode.CONFIG

    def __init__(self, message: str, *, reason: str, **data: Any) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason
        self.data = data

    def __str__(self) -> str:
        return self.message

    def log_data(self) -> dict[str, Any]:
        return {"reason": self.reason, **self.data}


class ConfigError(GordeError):
    exit_code = ExitCode.CONFIG


class SourceError(GordeError):
    exit_code = ExitCode.SOURCE


class RepositoryError(GordeError):
    exit_code = ExitCode.REPOSITORY


class VerificationError(GordeError):
    exit_code = ExitCode.VERIFICATION


class PartialError(GordeError):
    exit_code = ExitCode.PARTIAL


class LockHeldError(GordeError):
    exit_code = ExitCode.LOCK_HELD


class PreflightError(GordeError):
    exit_code = ExitCode.PREFLIGHT


class Interrupted(GordeError):
    """Raised in the main thread when SIGTERM/SIGINT arrives so `finally` blocks run."""

    exit_code = ExitCode.INTERRUPTED

    def __init__(self, signum: int) -> None:
        super().__init__(f"interrupted by signal {signum}", reason="interrupted", signal=signum)
        self.signum = signum
