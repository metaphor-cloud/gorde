"""SQLite: the stdlib online backup API. The only engine with no external client."""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

from gorde.config.models import SourceConfig
from gorde.core.checks import Check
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
)

FORMAT = "sqlite_file"


class SQLiteSource(SourceConfig):
    engine: str = "sqlite"
    path: Path
    """The database file. `-wal` / `-shm` siblings are never copied; the backup API folds them in."""
    name: str | None = None
    """Logical name used for the artifact; defaults to the file stem."""


def _row_counts(conn: sqlite3.Connection) -> tuple[dict[str, int], dict[str, int]]:
    rows = conn.execute(
        "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    objects: dict[str, int] = {}
    tables: dict[str, int] = {}
    for kind, name in rows:
        objects[kind] = objects.get(kind, 0) + 1
        if kind == "table":
            quoted = name.replace('"', '""')
            tables[name] = int(conn.execute(f'SELECT count(*) FROM "{quoted}"').fetchone()[0])
    return objects, tables


def _siblings(path: Path) -> list[Path]:
    return [path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")]


class SQLiteDriver(SourceDriver):
    engine = "sqlite"
    config_model = SQLiteSource
    capabilities = Capabilities(
        dump_formats=(FORMAT,),
        restore_formats=(FORMAT,),
        supports_online=True,
        supports_offline=False,
        supports_stream=False,
        supports_incremental=False,
        supports_pitr=False,
        granularity=Granularity.DATABASE,
        requires_local_execution=True,
        requires_superuser=False,
        client_tools={},
        verification_level=2,
    )

    @property
    def cfg(self) -> SQLiteSource:
        assert isinstance(self.config, SQLiteSource)
        return self.config

    @property
    def object_name(self) -> str:
        return self.cfg.name or self.cfg.path.stem or "main"

    def preflight(self) -> list[Check]:
        checks = super().preflight()
        path = self.cfg.path
        if not path.is_file():
            checks.append(
                Check("sqlite:file", "fail", f"{path} does not exist", reason="sqlite_missing")
            )
            return checks
        if not os.access(path, os.R_OK):
            checks.append(
                Check("sqlite:file", "fail", f"{path} is not readable", reason="sqlite_unreadable")
            )
            return checks
        try:
            with sqlite3.connect(path) as conn:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        except sqlite3.Error as e:
            checks.append(Check("sqlite:file", "fail", f"{path}: {e}", reason="sqlite_open_failed"))
            return checks
        checks.append(
            Check(
                "sqlite:file",
                "ok",
                f"{path} ({path.stat().st_size} bytes, journal_mode={mode}, sqlite {sqlite3.sqlite_version})",
                data={"journal_mode": mode},
            )
        )
        return checks

    def plan(self) -> SourcePlan:
        if self.ctx.job.mode == "cold":
            raise SourceError(
                f"{self.engine} has no cold mode: its backups are consistent online",
                reason="cold_unsupported",
            )
        self.screen_extra_args(self.cfg.extra_args)
        if self.cfg.extra_args:
            raise SourceError(
                "sqlite takes no extra_args; there is no external client",
                reason="extra_args_unsupported",
            )
        path = self.cfg.path
        if not path.is_file():
            raise SourceError(f"{path} does not exist", reason="sqlite_missing", path=str(path))
        size = path.stat().st_size + sum(s.stat().st_size for s in _siblings(path) if s.exists())
        return SourcePlan(
            databases=[self.object_name],
            artifacts=[
                PlannedArtifact(
                    object=self.object_name,
                    format=FORMAT,
                    filename=artifact_filename(self.ctx.job_name, self.object_name, "sqlite"),
                )
            ],
            dump_format=FORMAT,
            consistency="online_backup_api",
            cluster_consistent=True,
            server_version=sqlite3.sqlite_version,
            estimated_bytes=size,
            notes=["-wal and -shm siblings are folded in by the backup API, never copied"],
        )

    def dump(self, staging: Path, plan: SourcePlan) -> DumpResult:
        art = plan.artifacts[0]
        dest = staging / art.filename
        src = sqlite3.connect(self.cfg.path)
        try:
            objects, tables = _row_counts(src)
            dst = sqlite3.connect(dest)
            try:
                src.backup(dst)
            finally:
                dst.close()
        except sqlite3.Error as e:
            self.log.error("sqlite backup failed", reason="sqlite_backup_failed", error=str(e))
            return DumpResult(
                artifacts=[],
                databases=[
                    DatabaseOutcome(
                        name=art.object,
                        status="failed",
                        error=str(e),
                        reason="sqlite_backup_failed",
                    )
                ],
            )
        finally:
            src.close()
        return DumpResult(
            artifacts=[
                ArtifactRecord(
                    path=art.filename, object=art.object, format=FORMAT, size_bytes=0, sha256=""
                )
            ],
            databases=[
                DatabaseOutcome(name=art.object, status="ok", tables=tables, objects=objects)
            ],
            argv=[["sqlite3.Connection.backup", str(self.cfg.path)]],
            server_version=sqlite3.sqlite_version,
            client_tool="python-sqlite3",
            client_version=sqlite3.sqlite_version,
            consistency="online_backup_api",
            restore_hints={"source_path": str(self.cfg.path)},
        )

    def verify_artifact(self, path: Path, artifact: ArtifactRecord) -> Verification | None:
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                rows = conn.execute("PRAGMA integrity_check").fetchall()
            finally:
                conn.close()
        except sqlite3.Error as e:
            return Verification(
                level=2,
                passed=False,
                method="integrity_check",
                object=artifact.object,
                detail=str(e),
            )
        result = [r[0] for r in rows]
        passed = result == ["ok"]
        return Verification(
            level=2,
            passed=passed,
            method="integrity_check",
            object=artifact.object,
            detail=None if passed else "; ".join(result[:5]),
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
        art = manifest.artifacts[0]
        # the configured path describes this machine; the manifest's path described the one that
        # took the backup
        dest = target.path or self.cfg.path
        commands = [["copy", art.path, str(dest)], ["PRAGMA integrity_check", str(dest)]]
        notes: list[str] = []
        if dest.exists():
            if not force:
                self.log.error(
                    "restore target exists", reason="target_exists", target=str(dest), force=False
                )
                raise SourceError(
                    f"{dest} exists; pass --force to overwrite it",
                    reason="target_exists",
                    target=str(dest),
                )
            st = dest.stat()
            self.log.warn(
                "overwriting existing database",
                reason="force_overwrite",
                target=str(dest),
                size_bytes=st.st_size,
                mtime=st.st_mtime,
                siblings=[str(s) for s in _siblings(dest) if s.exists()],
            )
            notes.append(f"overwrote {dest} ({st.st_size} bytes)")
        if dry_run:
            return RestoreResult(restored=[], commands=commands, notes=notes, dry_run=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".gorde-restore")
        shutil.copyfile(artifacts_dir / art.path, tmp)
        try:
            conn = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
            try:
                ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                conn.close()
            if ok != "ok":
                raise SourceError(
                    f"restored file failed integrity_check: {ok}", reason="restore_integrity_failed"
                )
            # a stale WAL next to the new file would be replayed into it: remove siblings first
            for sib in _siblings(dest):
                if sib.exists():
                    sib.unlink()
            os.replace(tmp, dest)
        finally:
            for leftover in (tmp, *_siblings(tmp)):
                if leftover.exists():
                    leftover.unlink()
        self.log.info("sqlite restored", target=str(dest), size_bytes=dest.stat().st_size)
        return RestoreResult(restored=[art.object], commands=commands, notes=notes)

    def inventory(self, target: RestoreTarget, database: str) -> Inventory:
        path = target.path or self.cfg.path
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            objects, tables = _row_counts(conn)
        finally:
            conn.close()
        return Inventory(objects=objects, tables=tables)
