"""pre/post hooks. Fail-closed: a failed post hook is an error and a non-zero exit."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from dataclasses import dataclass

from gorde.core.errors import SourceError
from gorde.core.logging import Logger


@dataclass
class HookResult:
    name: str
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float


def run_hook(
    name: str, command: str, *, timeout: float, log: Logger, env: dict[str, str]
) -> HookResult:
    """Run one hook through the shell. Raises SourceError(reason=<name>_failed) on failure."""

    log.info("hook started", hook=name, command=command)
    start = time.monotonic()
    # output goes to files, not pipes: a hook that starts a daemon (pg_ctl start) leaves the
    # daemon holding a pipe, and a pipe-based wait would hang for as long as the daemon lives
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.run(  # noqa: S602 - hooks are operator-supplied shell commands by design
                command,
                shell=True,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                timeout=timeout,
                env={**os.environ, **env},
                check=False,
            )
        except subprocess.TimeoutExpired as e:
            log.error("hook timed out", reason=f"{name}_failed", hook=name, timeout_seconds=timeout)
            raise SourceError(
                f"{name} timed out after {timeout:.0f}s", reason=f"{name}_failed", hook=name
            ) from e
        out.seek(0)
        err.seek(0)
        stdout = out.read()[-4000:].decode(errors="replace")
        stderr = err.read()[-4000:].decode(errors="replace")
    result = HookResult(name, proc.returncode, stdout, stderr, time.monotonic() - start)

    if proc.returncode != 0:
        log.error(
            "hook failed",
            reason=f"{name}_failed",
            hook=name,
            exit_code=proc.returncode,
            stderr=result.stderr[-1000:],
            stdout=result.stdout[-500:],
        )
        raise SourceError(
            f"{name} exited {proc.returncode}: {(result.stderr or result.stdout).strip().splitlines()[-1] if (result.stderr or result.stdout).strip() else ''}",
            reason=f"{name}_failed",
            hook=name,
            exit_code=proc.returncode,
        )
    log.info("hook finished", hook=name, duration_seconds=round(result.duration_seconds, 2))
    return result
