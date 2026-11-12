"""A test-only engine: writes configured bytes as artifacts. Registered by conftest."""

from __future__ import annotations

import contextlib
import io
import time
from collections.abc import Iterator
from pathlib import Path

from gorde.config.models import SourceConfig
from gorde.core.errors import SourceError
from gorde.core.manifest import ArtifactRecord, DatabaseOutcome, Manifest, Verification
from gorde.core.naming import artifact_filename
from gorde.sources.base import (
    Capabilities,
    DumpResult,
    Granularity,
    Inventory,
    PlannedArtifact,
    RestoreResult,
    RestoreTarget,
    SourceDriver,
    SourcePlan,
    StreamHandle,
)


class FakeSourceConfig(SourceConfig):
    data: dict[str, str] = {}
    sleep_seconds: float = 0.0
    fail: list[str] = []
    verify_fail: list[str] = []
    marker_file: str | None = None
    """If set, the driver touches this file when dump starts (lets tests synchronise)."""


class FakeDriver(SourceDriver):
    engine = "fake"
    config_model = FakeSourceConfig
    capabilities = Capabilities(
        dump_formats=("fake_text",),
        restore_formats=("fake_text",),
        supports_online=True,
        supports_offline=False,
        supports_stream=True,
        supports_incremental=False,
        supports_pitr=False,
        granularity=Granularity.DATABASE,
        requires_local_execution=False,
        requires_superuser=False,
        client_tools={},
        verification_level=2,
    )

    @property
    def cfg(self) -> FakeSourceConfig:
        assert isinstance(self.config, FakeSourceConfig)
        return self.config

    def _databases(self) -> list[str]:
        names = list(self.cfg.data) if self.cfg.databases == "all" else list(self.cfg.databases)
        return [n for n in names if n not in self.cfg.exclude_databases]

    def plan(self) -> SourcePlan:
        self.screen_extra_args(self.cfg.extra_args)
        dbs = self._databases()
        return SourcePlan(
            databases=dbs,
            artifacts=[
                PlannedArtifact(
                    object=d,
                    format="fake_text",
                    filename=artifact_filename(self.ctx.job_name, d, "txt"),
                )
                for d in dbs
            ],
            dump_format="fake_text",
            consistency="none",
            server_version="1.0",
            estimated_bytes=sum(len(v) for v in self.cfg.data.values()),
        )

    def _start(self) -> None:
        if self.cfg.marker_file:
            Path(self.cfg.marker_file).write_text("started", encoding="utf-8")
        if self.cfg.sleep_seconds:
            time.sleep(self.cfg.sleep_seconds)

    def dump(self, staging: Path, plan: SourcePlan) -> DumpResult:
        self._start()
        artifacts: list[ArtifactRecord] = []
        outcomes: list[DatabaseOutcome] = []
        for a in plan.artifacts:
            if a.object in self.cfg.fail:
                outcomes.append(
                    DatabaseOutcome(
                        name=a.object, status="failed", error="boom", reason="fake_fail"
                    )
                )
                continue
            (staging / a.filename).write_text(self.cfg.data[a.object], encoding="utf-8")
            artifacts.append(
                ArtifactRecord(
                    path=a.filename, object=a.object, format=a.format, size_bytes=0, sha256=""
                )
            )
            outcomes.append(
                DatabaseOutcome(
                    name=a.object, status="ok", tables={"t": len(self.cfg.data[a.object])}
                )
            )
        return DumpResult(
            artifacts=artifacts,
            databases=outcomes,
            argv=[["fakedump", "--password", "REDACTED"]],
            server_version="1.0",
            client_tool="fakedump",
            client_version="1.0",
            pitr={"pos": 42},
        )

    @contextlib.contextmanager
    def open_stream(self, artifact: PlannedArtifact, plan: SourcePlan) -> Iterator[StreamHandle]:
        self._start()
        content = self.cfg.data[artifact.object].encode()
        if artifact.object in self.cfg.fail:
            content = content[: len(content) // 2]
        reader = io.BytesIO(content)

        def finish() -> DumpResult:
            if artifact.object in self.cfg.fail:
                raise SourceError("client exited 1", reason="fake_fail")
            return DumpResult(
                artifacts=[],
                databases=[
                    DatabaseOutcome(name=artifact.object, status="ok", tables={"t": len(content)})
                ],
                server_version="1.0",
                client_tool="fakedump",
                client_version="1.0",
                pitr={artifact.object: "pos"},
            )

        yield StreamHandle(
            reader=reader, finish=finish, argv=["fakedump", artifact.object], terminate=lambda: None
        )

    def verify_artifact(self, path: Path, artifact: ArtifactRecord) -> Verification | None:
        text = path.read_text(encoding="utf-8")
        bad = artifact.object in self.cfg.verify_fail or "CORRUPT" in text
        return Verification(
            level=2,
            passed=not bad,
            method="fake_check",
            object=artifact.object,
            detail="corrupt marker" if bad else None,
        )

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
        if target.path is None:
            raise SourceError("fake restore needs --target-path", reason="target_required")
        restored: list[str] = []
        commands: list[list[str]] = []
        for art in manifest.artifacts:
            if databases and art.object not in databases:
                continue
            dest = target.path / (target.database or art.object)
            commands.append(["fakerestore", art.path, str(dest)])
            if dest.exists() and not force:
                raise SourceError(
                    f"target {dest} exists; use --force", reason="target_exists", target=str(dest)
                )
            if dry_run:
                continue
            if dest.exists():
                self.log.warn("overwriting target", reason="force_overwrite", target=str(dest))
            target.path.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((artifacts_dir / art.path).read_bytes())
            restored.append(art.object)
        return RestoreResult(restored=restored, commands=commands, dry_run=dry_run)

    def inventory(self, target: RestoreTarget, database: str) -> Inventory:
        assert target.path is not None
        content = (target.path / database).read_text(encoding="utf-8")
        return Inventory(objects={"table": 1}, tables={"t": len(content)})
