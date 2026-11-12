"""Locate client tools on PATH and parse their versions."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from gorde.core.logging import log
from gorde.core.versions import Version


@dataclass(frozen=True)
class ClientTool:
    name: str
    path: str | None
    version: Version | None
    raw_version: str = ""

    @property
    def found(self) -> bool:
        return self.path is not None


class ToolLocator:
    def __init__(self) -> None:
        self._cache: dict[str, ClientTool] = {}

    def find(
        self,
        name: str,
        *,
        version_args: tuple[str, ...] = ("--version",),
        bin_dir: Path | None = None,
    ) -> ClientTool:
        key = f"{bin_dir}:{name}" if bin_dir else name
        if key in self._cache:
            return self._cache[key]
        path = shutil.which(name, path=str(bin_dir)) if bin_dir else shutil.which(name)
        tool = ClientTool(name=name, path=None, version=None)
        if path is not None:
            raw = ""
            version: Version | None = None
            try:
                proc = subprocess.run(
                    [path, *version_args], capture_output=True, text=True, timeout=30, check=False
                )
                raw = (
                    (proc.stdout + proc.stderr).strip().splitlines()[0]
                    if (proc.stdout + proc.stderr).strip()
                    else ""
                )
                version = Version.parse(raw)
            except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                log.warn(
                    "could not determine tool version",
                    reason="tool_version_unknown",
                    tool=name,
                    error=str(e),
                )
            tool = ClientTool(name=name, path=path, version=version, raw_version=raw)
        self._cache[key] = tool
        return tool
