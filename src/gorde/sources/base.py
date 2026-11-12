"""`SourceDriver`: one per engine. Capabilities are declared up front, not discovered at failure."""

from __future__ import annotations

import contextlib
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import IO, Any, ClassVar

from gorde.config.models import JobConfig, SourceConfig
from gorde.core.checks import Check
from gorde.core.credentials import CredentialDir
from gorde.core.errors import SourceError
from gorde.core.logging import Logger
from gorde.core.manifest import ArtifactRecord, DatabaseOutcome, Manifest, Verification
from gorde.core.pitr import Chain
from gorde.core.tools import ClientTool, ToolLocator
from gorde.core.versions import Constraint

COMPRESSION_FLAGS: frozenset[str] = frozenset(
    {
        "-Z",
        "--compress",
        "--compression",
        "--compress-output",
        "-z",
        "--gzip",
        "--zstd",
        "--lz4",
    }
)


class Granularity(StrEnum):
    INSTANCE = "instance"
    DATABASE = "database"
    SCHEMA = "schema"
    TABLE = "table"


@dataclass(frozen=True)
class Capabilities:
    dump_formats: tuple[str, ...]
    restore_formats: tuple[str, ...]
    supports_online: bool
    supports_offline: bool
    supports_stream: bool
    supports_incremental: bool
    supports_pitr: bool
    granularity: Granularity
    requires_local_execution: bool
    requires_superuser: bool
    client_tools: dict[str, str] = field(default_factory=dict)
    """Tool name -> version constraint, e.g. {"pg_dump": ">=12"}."""
    verification_level: int = 1
    """Highest verification level the driver can perform on an artifact without a restore."""

    def as_dict(self) -> dict[str, Any]:
        return {
            "dump_formats": list(self.dump_formats),
            "restore_formats": list(self.restore_formats),
            "supports_online": self.supports_online,
            "supports_offline": self.supports_offline,
            "supports_stream": self.supports_stream,
            "supports_incremental": self.supports_incremental,
            "supports_pitr": self.supports_pitr,
            "granularity": str(self.granularity),
            "requires_local_execution": self.requires_local_execution,
            "requires_superuser": self.requires_superuser,
            "client_tools": dict(self.client_tools),
            "verification_level": self.verification_level,
        }


@dataclass
class DriverContext:
    log: Logger
    credentials: CredentialDir
    tools: ToolLocator
    job: JobConfig
    job_name: str
    staging_root: Path
    """The job's staging root as gorde sees it (drivers with server-side writers map it)."""
    history: Callable[[], list[Manifest]] = field(default=lambda: [])
    """Manifests of this job's earlier snapshots, newest first. Read from the repository."""


@dataclass
class PlannedArtifact:
    object: str
    format: str
    filename: str
    """Stable file name inside the snapshot; also the `--stdin-filename` in stream mode."""


@dataclass
class SourcePlan:
    databases: list[str]
    artifacts: list[PlannedArtifact]
    dump_format: str
    consistency: str
    cluster_consistent: bool = False
    notes: list[str] = field(default_factory=list)
    server_version: str | None = None
    engine_variant: str | None = None
    estimated_bytes: int | None = None
    """Approximate artifact size, used for the staging free-space check."""


@dataclass
class DumpResult:
    artifacts: list[ArtifactRecord]
    databases: list[DatabaseOutcome]
    argv: list[list[str]] = field(default_factory=list)
    server_version: str | None = None
    client_tool: str | None = None
    client_version: str | None = None
    consistency: str | None = None
    pitr: dict[str, Any] = field(default_factory=dict)
    restore_hints: dict[str, Any] = field(default_factory=dict)
    engine_variant: str | None = None


@dataclass
class StreamHandle:
    """A readable dump stream plus the metadata that is only known once it finishes."""

    reader: IO[bytes]
    finish: Any
    """Callable[[], DumpResult] - waits for the client, raises SourceError on failure."""
    argv: list[str]
    terminate: Any
    """Callable[[], None] - kills the client process."""
    on_chunk: Any = None
    """Optional Callable[[bytes], None] observing the stream (e.g. to parse a dump header)."""


@dataclass
class RestoreTarget:
    """Where to restore. Fields the driver does not understand are a config error."""

    database: str | None = None
    """Rename: restore into this database name instead of the original."""
    host: str | None = None
    port: int | None = None
    user: str | None = None
    password: str | None = None
    path: Path | None = None
    """File-based engines (SQLite): the destination file."""
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class RestoreResult:
    restored: list[str]
    commands: list[list[str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    dry_run: bool = False


@dataclass
class Inventory:
    """Object inventory and per-table row counts of a live database, for `verify --restore`."""

    objects: dict[str, int]
    tables: dict[str, int]


class SourceDriver(ABC):
    engine: ClassVar[str]
    capabilities: ClassVar[Capabilities]
    config_model: ClassVar[type[SourceConfig]] = SourceConfig

    def __init__(self, config: SourceConfig, ctx: DriverContext) -> None:
        self.config = config
        self.ctx = ctx
        self.log = ctx.log

    def caps(self) -> Capabilities:
        """Capabilities for this configured source; drivers narrow the class declaration."""
        return self.capabilities

    # -- lifecycle --------------------------------------------------------------------

    bin_dir: Path | None = None
    """Directory to search for client tools before PATH; drivers set it from config."""

    def find_tool(self, name: str) -> ClientTool:
        return self.ctx.tools.find(name, bin_dir=self.bin_dir)

    def preflight(self) -> list[Check]:
        """Client tool presence and version constraints. Drivers extend with connectivity."""
        checks: list[Check] = []
        for name, constraint in self.capabilities.client_tools.items():
            tool = self.find_tool(name)
            if not tool.found:
                checks.append(
                    Check(
                        f"tool:{name}", "fail", f"{name} not found on PATH", reason="tool_missing"
                    )
                )
                continue
            if tool.version is None:
                checks.append(
                    Check(
                        f"tool:{name}",
                        "warn",
                        f"{name} found at {tool.path}, version unknown",
                        reason="tool_version_unknown",
                        data={"path": tool.path},
                    )
                )
                continue
            if not Constraint(constraint).satisfied_by(tool.version):
                checks.append(
                    Check(
                        f"tool:{name}",
                        "fail",
                        f"{name} {tool.version} does not satisfy {constraint}",
                        reason="tool_too_old",
                        data={
                            "path": tool.path,
                            "version": str(tool.version),
                            "constraint": constraint,
                        },
                    )
                )
                continue
            checks.append(
                Check(
                    f"tool:{name}",
                    "ok",
                    f"{name} {tool.version} at {tool.path}",
                    data={"path": tool.path, "version": str(tool.version)},
                )
            )
        return checks

    @abstractmethod
    def plan(self) -> SourcePlan:
        """Resolve databases and artifacts. May connect read-only; must have no side effects."""

    @abstractmethod
    def dump(self, staging: Path, plan: SourcePlan) -> DumpResult:
        """Write every planned artifact into `staging`. Artifact paths are relative to it."""

    @contextlib.contextmanager
    def open_stream(self, artifact: PlannedArtifact, plan: SourcePlan) -> Iterator[StreamHandle]:
        """Stream one artifact. Only if `capabilities.supports_stream`."""
        if True:  # keeps the generator shape so subclasses can `yield`
            raise SourceError(
                f"{self.engine} cannot stream", reason="stream_unsupported", engine=self.engine
            )
        yield  # type: ignore[unreachable]

    def verify_artifact(self, path: Path, artifact: ArtifactRecord) -> Verification | None:
        """Engine-level (level 2) check. `None` means the engine has no such check."""
        return None

    def is_serving(self) -> bool | None:
        """Whether the service answers. `None` when the engine cannot tell (no cold support)."""
        return None

    def wait_serving(self, timeout: float) -> bool:
        """Poll `is_serving` until true or `timeout` seconds pass."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_serving():
                return True
            time.sleep(1.0)
        return bool(self.is_serving())

    def after_snapshot(self, manifest: Manifest, snapshot_id: str) -> None:
        """Called once the snapshot exists (e.g. to release shipped log segments)."""
        return None

    def restore_pitr(
        self,
        artifacts_dir: Path,
        chain: Chain,
        target: RestoreTarget,
        *,
        force: bool,
        dry_run: bool,
    ) -> RestoreResult:
        """Restore a base plus log segments to `chain.target`. Only if `supports_pitr`."""
        raise SourceError(
            f"{self.engine} does not support point-in-time restore",
            reason="pitr_unsupported",
            engine=self.engine,
        )

    def prepare_staging(self, path: Path) -> None:
        """Called once a staging/restore/verify directory exists, before files are exchanged.

        Engines whose server writes or reads the files itself (SQL Server) relax the
        directory mode here so the service account can reach it.
        """
        return None

    @abstractmethod
    def restore(
        self,
        artifacts_dir: Path,
        manifest: Manifest,
        target: RestoreTarget,
        *,
        databases: list[str] | None,
        force: bool,
        dry_run: bool,
    ) -> RestoreResult:
        """Restore artifacts already fetched into `artifacts_dir`."""

    def inventory(self, target: RestoreTarget, database: str) -> Inventory:
        raise SourceError(
            f"{self.engine} cannot inventory a live database",
            reason="inventory_unsupported",
            engine=self.engine,
        )

    # -- helpers ------------------------------------------------------------------------

    def screen_extra_args(self, extra_args: list[str]) -> list[str]:
        """Reject compression flags. Compressing before restic destroys dedup."""
        for arg in extra_args:
            key = arg.split("=", 1)[0]
            if key in COMPRESSION_FLAGS or key.startswith("-Z"):
                self.log.error("compression flag in extra_args", reason="compression_flag", arg=arg)
                raise SourceError(
                    f"extra_args contains compression flag {arg!r}; "
                    "compression happens in the repository, never before it",
                    reason="compression_flag",
                    arg=arg,
                )
        return list(extra_args)
