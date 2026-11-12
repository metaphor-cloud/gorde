"""Microsoft SQL Server: native `BACKUP DATABASE ... TO DISK`, always COPY_ONLY + CHECKSUM.

BACKUP runs inside the SQL Server process and writes to a device that process can reach,
so staging is mandatory and the staging directory must be visible to the server: either
gorde runs on the database host, or the directory is a share mounted on both sides and
`server_staging_path` names the server's view of it.
"""

from __future__ import annotations

import contextlib
import os
import stat
import subprocess
import uuid
from datetime import UTC
from pathlib import Path
from typing import Any, Literal

from gorde.config.models import SourceConfig
from gorde.config.secrets import SecretRef
from gorde.core.checks import Check
from gorde.core.errors import SourceError
from gorde.core.manifest import ArtifactRecord, DatabaseOutcome, Manifest, Verification
from gorde.core.naming import artifact_filename
from gorde.core.pitr import Chain
from gorde.core.versions import Version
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
from gorde.sources.mssql.conn import SqlConn, join_server_path, quote_ident, quote_literal

FMT_FULL = "mssql_native_full"
FMT_LOG = "mssql_native_log"
SYSTEM_DATABASES = ("master", "model", "msdb", "tempdb")
CONSISTENCY = "native_backup"

OBJECTS_SQL = """
SELECT type_desc, COUNT(*) FROM sys.objects WHERE is_ms_shipped = 0 AND parent_object_id = 0 GROUP BY type_desc
UNION ALL SELECT 'INDEX', COUNT(*) FROM sys.indexes i JOIN sys.tables t ON t.object_id = i.object_id WHERE i.index_id > 0 AND t.is_ms_shipped = 0
UNION ALL SELECT 'SCHEMA', COUNT(*) FROM sys.schemas WHERE schema_id NOT IN (SELECT schema_id FROM sys.schemas WHERE name IN ('sys','INFORMATION_SCHEMA','guest') OR principal_id > 4)
ORDER BY 1
"""

ROWCOUNT_SQL = """
DECLARE @sql nvarchar(max) = N'';
SELECT @sql += N'SELECT ' + QUOTENAME(s.name + N'.' + t.name, '''') + N', COUNT_BIG(*) FROM ' + QUOTENAME(s.name) + N'.' + QUOTENAME(t.name) + N' UNION ALL '
FROM sys.tables t JOIN sys.schemas s ON s.schema_id = t.schema_id WHERE t.is_ms_shipped = 0 ORDER BY s.name, t.name;
IF LEN(@sql) > 0 BEGIN SET @sql = LEFT(@sql, LEN(@sql) - 10); EXEC sp_executesql @sql; END
"""


class MSSQLSource(SourceConfig):
    engine: str = "mssql"
    host: str = "localhost"
    port: int | None = 1433
    user: str | None = None
    password: SecretRef | None = None
    integrated_auth: bool = False
    trust_server_certificate: bool = False
    encrypt: str | None = None
    login_timeout: int = 30
    backup_type: Literal["full", "log"] = "full"
    """`differential` is deliberately absent: it cannot be COPY_ONLY, and its base would be a
    backup gorde does not hold."""
    server_staging_path: str | None = None
    """The staging root as SQL Server sees it. Defaults to gorde's own path (local execution)."""
    staging_mode: str = "0770"
    """Mode of the per-job staging directory, so the service account can write into it."""
    staging_acl_grant: str | None = None
    """Windows: account granted full control on the per-job staging directory via icacls, e.g.
    `NT SERVICE\\MSSQLSERVER`. The POSIX equivalent is `staging_mode`."""
    bin_dir: Path | None = None

    def mode(self) -> int:
        return int(self.staging_mode, 8)


class MSSQLDriver(SourceDriver):
    engine = "mssql"
    config_model = MSSQLSource
    capabilities = Capabilities(
        dump_formats=(FMT_FULL, FMT_LOG),
        restore_formats=(FMT_FULL, FMT_LOG),
        supports_online=True,
        supports_offline=False,
        supports_stream=False,
        supports_incremental=True,
        supports_pitr=True,
        granularity=Granularity.DATABASE,
        requires_local_execution=True,
        requires_superuser=False,
        client_tools={"sqlcmd": ">=1"},
        verification_level=2,
    )

    def __init__(self, config: SourceConfig, ctx: Any) -> None:
        super().__init__(config, ctx)
        self.bin_dir = self.cfg.bin_dir
        self._conn: SqlConn | None = None
        self._version: tuple[Version, str, str] | None = None

    @property
    def cfg(self) -> MSSQLSource:
        assert isinstance(self.config, MSSQLSource)
        return self.config

    # -- connection and paths ---------------------------------------------------------------

    def conn(self) -> SqlConn:
        if self._conn is None:
            tool = self.find_tool("sqlcmd")
            self._conn = SqlConn(
                host=self.cfg.host,
                port=self.cfg.port,
                user=self.cfg.user,
                password=self.cfg.password.resolve() if self.cfg.password else None,
                integrated_auth=self.cfg.integrated_auth,
                trust_server_certificate=self.cfg.trust_server_certificate,
                encrypt=self.cfg.encrypt,
                login_timeout=self.cfg.login_timeout,
                bin_dir=Path(tool.path).parent if tool.path else self.cfg.bin_dir,
                log=self.log,
            )
        return self._conn

    def _target_conn(self, target: RestoreTarget) -> SqlConn:
        src = self.conn()
        if not any((target.host, target.port, target.user, target.password)):
            return src
        return SqlConn(
            host=target.host or src.host,
            port=target.port or src.port,
            user=target.user or src.user,
            password=target.password if target.password is not None else src.password,
            integrated_auth=bool(
                target.options.get("integrated_auth", src.integrated_auth and not target.user)
            ),
            trust_server_certificate=src.trust_server_certificate,
            encrypt=src.encrypt,
            login_timeout=src.login_timeout,
            bin_dir=src.bin_dir,
            log=self.log,
        )

    def server_info(self, conn: SqlConn | None = None) -> tuple[Version, str, str]:
        """(product version, one-line banner, path separator on the server)."""
        c = conn or self.conn()
        # @@VERSION contains tabs and newlines, which are the row/column separators: flatten it
        rows = c.query(
            "SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(64)), "
            "(SELECT host_platform FROM sys.dm_os_host_info), "
            "REPLACE(REPLACE(REPLACE(CAST(@@VERSION AS nvarchar(400)), CHAR(13), ' '), CHAR(10), ' '), CHAR(9), ' ')"
        )
        version = Version.parse(rows[0][0])
        platform = rows[0][1]
        banner = " ".join(rows[0][2:])
        sep = "/" if platform.lower() == "linux" or "linux" in banner.lower() else "\\"
        if conn is None:
            self._version = (version, banner, sep)
        return version, banner, sep

    def separator(self) -> str:
        if self._version is None:
            self.server_info()
        assert self._version is not None
        return self._version[2]

    def server_root(self, target: RestoreTarget | None = None) -> str:
        if target is not None and target.options.get("server_staging_path"):
            return str(target.options["server_staging_path"])
        return self.cfg.server_staging_path or str(self.ctx.staging_root)

    def server_path(
        self, local: Path, *, target: RestoreTarget | None = None, sep: str | None = None
    ) -> str:
        """Map a path under gorde's staging root to the server's view of the same file."""
        try:
            rel = local.resolve().relative_to(self.ctx.staging_root.resolve())
        except ValueError:
            raise SourceError(
                f"{local} is not under the staging root {self.ctx.staging_root}; SQL Server cannot reach it",
                reason="path_not_shared",
                path=str(local),
            ) from None
        return join_server_path(
            self.server_root(target), *rel.parts, separator=sep or self.separator()
        )

    def prepare_staging(self, path: Path) -> None:
        if os.name == "nt":
            if self.cfg.staging_acl_grant:
                proc = subprocess.run(
                    [
                        "icacls",
                        str(path),
                        "/grant",
                        f"{self.cfg.staging_acl_grant}:(OI)(CI)F",
                        "/Q",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode != 0:
                    self.log.error(
                        "icacls grant failed",
                        reason="staging_acl_failed",
                        path=path,
                        account=self.cfg.staging_acl_grant,
                        stderr=(proc.stderr or proc.stdout)[-300:],
                    )
                    raise SourceError(
                        f"could not grant {self.cfg.staging_acl_grant} on {path}: {(proc.stderr or proc.stdout).strip()[-200:]}",
                        reason="staging_acl_failed",
                    )
                self.log.debug(
                    "staging dir granted to the service account",
                    path=path,
                    account=self.cfg.staging_acl_grant,
                )
            return
        os.chmod(path, self.cfg.mode())
        self.log.debug(
            "staging dir opened to the service account", path=path, mode=oct(self.cfg.mode())
        )
        for entry in path.iterdir():
            if entry.is_file():
                os.chmod(entry, stat.S_IMODE(entry.stat().st_mode) | 0o040)

    # -- preflight / plan --------------------------------------------------------------------

    def preflight(self) -> list[Check]:
        checks = super().preflight()
        if any(c.failed for c in checks):
            return checks
        try:
            version, banner, sep = self.server_info()
        except SourceError as e:
            checks.append(Check("mssql:connect", "fail", e.message, reason=e.reason))
            return checks
        checks.append(
            Check(
                "mssql:connect",
                "ok",
                f"{self.conn().server} {banner.splitlines()[0][:80]}",
                data={"server_version": str(version), "path_separator": sep},
            )
        )
        # the staging directory as the service account sees it: create the job dir server-side,
        # then confirm gorde sees the same directory on its side. The name is new each time: a
        # server whose view of a share or bind mount is stale still sees an earlier probe gorde
        # removed, and xp_create_subdir on it is a silent no-op.
        probe_name = f".gorde-mssql-probe-{uuid.uuid4().hex[:12]}"
        probe_local = self.ctx.staging_root / probe_name
        probe_server = join_server_path(self.server_root(), probe_name, separator=sep)
        try:
            self.ctx.staging_root.mkdir(parents=True, exist_ok=True)
            os.chmod(
                self.ctx.staging_root,
                stat.S_IMODE(self.ctx.staging_root.stat().st_mode) | (self.cfg.mode() & 0o077),
            ) if os.name != "nt" else None
            self.conn().query(f"EXEC master.dbo.xp_create_subdir {quote_literal(probe_server)}")
        except (SourceError, OSError) as e:
            msg = e.message if isinstance(e, SourceError) else str(e)
            self.log.error(
                "service account cannot write the staging path",
                reason="staging_not_writable_by_server",
                server_path=probe_server,
                error=msg,
            )
            checks.append(
                Check(
                    "mssql:staging",
                    "fail",
                    f"SQL Server cannot create {probe_server}: {msg}",
                    reason="staging_not_writable_by_server",
                    data={"server_path": probe_server},
                )
            )
            return checks
        if probe_local.is_dir():
            checks.append(
                Check(
                    "mssql:staging",
                    "ok",
                    f"server writes {probe_server}, gorde sees {probe_local.parent}",
                    data={"server_path": self.server_root()},
                )
            )
            with_suppress_rmdir(probe_local)
        else:
            self.log.error(
                "staging path mapping mismatch",
                reason="staging_mapping_mismatch",
                server_path=probe_server,
                local_path=str(probe_local),
            )
            checks.append(
                Check(
                    "mssql:staging",
                    "fail",
                    f"server created {probe_server} but gorde does not see it at {probe_local}; server_staging_path is wrong",
                    reason="staging_mapping_mismatch",
                )
            )
        if self.cfg.backup_type == "log":
            for name in self._databases():
                model = self.conn().scalar(
                    f"SELECT recovery_model_desc FROM sys.databases WHERE name = {quote_literal(name)}"
                )
                if model == "SIMPLE":
                    checks.append(
                        Check(
                            f"mssql:recovery_model:{name}",
                            "fail",
                            f"{name} uses SIMPLE recovery; log backups are impossible",
                            reason="recovery_model_simple",
                        )
                    )
        return checks

    def _databases(self) -> list[str]:
        conn = self.conn()
        if self.cfg.databases == "all":
            rows = conn.query(
                "SELECT name FROM sys.databases WHERE state_desc = 'ONLINE' AND source_database_id IS NULL ORDER BY name"
            )
            names = [r[0] for r in rows if r[0] not in SYSTEM_DATABASES]
        else:
            names = list(self.cfg.databases)
            existing = {
                r[0]
                for r in conn.query(
                    "SELECT name FROM sys.databases WHERE name IN ("
                    + ",".join(quote_literal(n) for n in names)
                    + ")"
                )
            }
            missing = [n for n in names if n not in existing]
            if missing:
                raise SourceError(
                    f"database(s) not found: {', '.join(missing)}",
                    reason="database_missing",
                    missing=missing,
                )
        return [n for n in names if n not in self.cfg.exclude_databases]

    def plan(self) -> SourcePlan:
        if self.ctx.job.mode == "cold":
            raise SourceError(
                f"{self.engine} has no cold mode: its backups are consistent online",
                reason="cold_unsupported",
            )
        if self.cfg.extra_args:
            raise SourceError(
                "mssql takes no extra_args; the BACKUP statement is fixed (COPY_ONLY, CHECKSUM, NO_COMPRESSION)",
                reason="extra_args_unsupported",
            )
        dbs = self._databases()
        version, _banner, _sep = self.server_info()
        fmt = FMT_FULL if self.cfg.backup_type == "full" else FMT_LOG
        ext = "bak" if fmt == FMT_FULL else "trn"
        notes = [
            "BACKUP ... WITH COPY_ONLY, CHECKSUM, NO_COMPRESSION: never disturbs the customer's differential base or log chain",
            "staging is mandatory: BACKUP writes on the server, then gorde ingests the file",
            f"server sees the staging root as {self.server_root()}",
        ]
        if fmt == FMT_LOG:
            notes.append(
                "copy-only log backups do not truncate the log; a log chain is only gap-free if nobody else takes log backups"
            )
            for name in dbs:
                model = self.conn().scalar(
                    f"SELECT recovery_model_desc FROM sys.databases WHERE name = {quote_literal(name)}"
                )
                if model == "SIMPLE":
                    raise SourceError(
                        f"{name} uses SIMPLE recovery; log backups are impossible",
                        reason="recovery_model_simple",
                        database=name,
                    )
                has_base = self.conn().scalar(
                    f"SELECT CASE WHEN EXISTS (SELECT 1 FROM sys.database_recovery_status WHERE database_id = DB_ID({quote_literal(name)}) AND last_log_backup_lsn IS NOT NULL) THEN 1 ELSE 0 END"
                )
                if has_base != "1":
                    raise SourceError(
                        f"{name} has no full backup yet; a log backup needs a base",
                        reason="no_full_backup_base",
                        database=name,
                    )
        sizes = (
            self.conn().query(
                "SELECT DB_NAME(database_id), SUM(CAST(size AS bigint)) * 8192 FROM sys.master_files WHERE type = 0 AND DB_NAME(database_id) IN ("
                + ",".join(quote_literal(d) for d in dbs)
                + ") GROUP BY database_id"
            )
            if dbs
            else []
        )
        return SourcePlan(
            databases=dbs,
            artifacts=[
                PlannedArtifact(
                    object=d, format=fmt, filename=artifact_filename(self.ctx.job_name, d, ext)
                )
                for d in dbs
            ],
            dump_format=fmt,
            consistency=CONSISTENCY,
            cluster_consistent=len(dbs) == 1,
            server_version=str(version),
            estimated_bytes=sum(int(s[1]) for s in sizes),
            notes=notes,
        )

    # -- dump -------------------------------------------------------------------------------

    def _backup_sql(self, database: str, server_file: str, fmt: str) -> str:
        kind = "DATABASE" if fmt == FMT_FULL else "LOG"
        name = f"gorde:{self.ctx.job_name}:{database}"
        return (
            f"BACKUP {kind} {quote_ident(database)} TO DISK = {quote_literal(server_file)} "
            f"WITH COPY_ONLY, CHECKSUM, NO_COMPRESSION, INIT, FORMAT, NAME = {quote_literal(name)}"
        )

    def _header(self, server_file: str, conn: SqlConn | None = None) -> dict[str, Any]:
        rows = (conn or self.conn()).query_dicts(
            f"RESTORE HEADERONLY FROM DISK = {quote_literal(server_file)}"
        )
        if not rows:
            return {}
        h = rows[0]
        keys = {
            "first_lsn": "FirstLSN",
            "last_lsn": "LastLSN",
            "checkpoint_lsn": "CheckpointLSN",
            "database_backup_lsn": "DatabaseBackupLSN",
            "backup_type": "BackupType",
            "is_copy_only": "IsCopyOnly",
            "recovery_model": "RecoveryModel",
            "backup_start": "BackupStartDate",
            "backup_finish": "BackupFinishDate",
            "database_version": "DatabaseVersion",
            "collation": "Collation",
            "has_backup_checksums": "HasBackupChecksums",
            "recovery_fork_guid": "RecoveryForkID",
            "first_recovery_fork_guid": "FirstRecoveryForkID",
            "fork_point_lsn": "ForkPointLSN",
            "backup_set_guid": "BackupSetGUID",
            "family_guid": "FamilyGUID",
        }
        out = {k: h.get(col) for k, col in keys.items() if h.get(col) not in (None, "NULL")}
        if out.get("backup_type") == "1":
            out["backup_type"] = "full"
        elif out.get("backup_type") == "2":
            out["backup_type"] = "log"
        elif out.get("backup_type") == "5":
            out["backup_type"] = "differential"
        return out

    def _counts(self, database: str) -> tuple[dict[str, int], dict[str, int]]:
        objects = {kind: int(n) for kind, n in self.conn().query(OBJECTS_SQL, database=database)}
        tables = {name: int(n) for name, n in self.conn().query(ROWCOUNT_SQL, database=database)}
        return objects, tables

    def dump(self, staging: Path, plan: SourcePlan) -> DumpResult:
        artifacts: list[ArtifactRecord] = []
        outcomes: list[DatabaseOutcome] = []
        argvs: list[list[str]] = []
        pitr: dict[str, Any] = {}
        version, _banner, sep = self.server_info()
        hints: dict[str, Any] = {
            "min_server_version": str(version.major),
            "server_staging_path": self.server_root(),
            "path_separator": sep,
        }
        for planned in plan.artifacts:
            local = staging / planned.filename
            server_file = self.server_path(local, sep=sep)
            try:
                objects, tables = self._counts(planned.object)
                sql = self._backup_sql(planned.object, server_file, planned.format)
                argvs.append(["sqlcmd", "-Q", sql])
                _, messages = self.conn().run(sql, timeout=None)
                if not local.is_file():
                    raise SourceError(
                        f"BACKUP reported success but {local} does not exist on gorde's side; server_staging_path mapping is wrong",
                        reason="staging_mapping_mismatch",
                        server_path=server_file,
                    )
                header = self._header(server_file)
                if header.get("is_copy_only") not in ("1", "True", "true"):
                    raise SourceError(
                        "backup set is not COPY_ONLY; refusing to keep it",
                        reason="not_copy_only",
                        header=header,
                    )
            except SourceError as e:
                self.log.error(
                    "database backup failed",
                    reason=e.reason,
                    database=planned.object,
                    error=e.message,
                )
                if local.exists():
                    local.unlink()
                outcomes.append(
                    DatabaseOutcome(
                        name=planned.object, status="failed", error=e.message, reason=e.reason
                    )
                )
                continue
            pitr[planned.object] = header
            artifacts.append(
                ArtifactRecord(
                    path=planned.filename,
                    object=planned.object,
                    format=planned.format,
                    size_bytes=0,
                    sha256="",
                )
            )
            outcomes.append(
                DatabaseOutcome(name=planned.object, status="ok", tables=tables, objects=objects)
            )
            self.log.info(
                "database backed up",
                database=planned.object,
                type=planned.format,
                first_lsn=header.get("first_lsn"),
                last_lsn=header.get("last_lsn"),
                messages=messages.strip()[-300:],
            )
        tool = self.find_tool("sqlcmd")
        return DumpResult(
            artifacts=artifacts,
            databases=outcomes,
            argv=argvs,
            server_version=str(version),
            client_tool="sqlcmd",
            client_version=str(tool.version) if tool.version else None,
            consistency=CONSISTENCY,
            pitr=pitr,
            restore_hints=hints,
            engine_variant="linux" if sep == "/" else "windows",
        )

    # -- verify -----------------------------------------------------------------------------

    def verify_artifact(self, path: Path, artifact: ArtifactRecord) -> Verification | None:
        try:
            server_file = self.server_path(path)
            self.conn().run(
                f"RESTORE VERIFYONLY FROM DISK = {quote_literal(server_file)} WITH CHECKSUM",
                timeout=None,
            )
        except SourceError as e:
            return Verification(
                level=2,
                passed=False,
                method="RESTORE VERIFYONLY WITH CHECKSUM",
                object=artifact.object,
                detail=e.message,
            )
        return Verification(
            level=2, passed=True, method="RESTORE VERIFYONLY WITH CHECKSUM", object=artifact.object
        )

    # -- restore ----------------------------------------------------------------------------

    def _filelist(self, conn: SqlConn, server_file: str) -> list[dict[str, str]]:
        return conn.query_dicts(f"RESTORE FILELISTONLY FROM DISK = {quote_literal(server_file)}")

    def _move_clauses(
        self, conn: SqlConn, server_file: str, dest: str, target: RestoreTarget, sep: str
    ) -> list[str]:
        data_path = str(
            target.options.get("data_path")
            or conn.scalar(
                "SELECT CAST(SERVERPROPERTY('InstanceDefaultDataPath') AS nvarchar(400))"
            )
        )
        log_path = str(
            target.options.get("log_path")
            or conn.scalar("SELECT CAST(SERVERPROPERTY('InstanceDefaultLogPath') AS nvarchar(400))")
        )
        clauses = []
        for f in self._filelist(conn, server_file):
            logical = f["LogicalName"]
            physical = f["PhysicalName"]
            ext = (
                physical.rsplit(".", 1)[-1]
                if "." in physical.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
                else ("ldf" if f["Type"] == "L" else "mdf")
            )
            base = log_path if f["Type"] == "L" else data_path
            new_name = f"{dest}_{logical}.{ext}"
            clauses.append(
                f"MOVE {quote_literal(logical)} TO {quote_literal(join_server_path(base, new_name, separator=sep))}"
            )
        return clauses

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
        conn = self._target_conn(target)
        wanted = databases or [d.name for d in manifest.databases if d.status == "ok"]
        if target.database and len(wanted) != 1:
            raise SourceError(
                "--target-database renames exactly one database; select one with --database",
                reason="rename_needs_single_database",
            )
        by_object = {a.object: a for a in manifest.artifacts}
        commands: list[list[str]] = []
        notes: list[str] = []
        restored: list[str] = []
        sep = manifest.restore_hints.get("path_separator") or self.separator()
        if not dry_run:
            _v, _b, sep = (
                self.server_info(conn)
                if conn is not self.conn()
                else (None, None, self.separator())
            )
        for name in wanted:
            art = by_object.get(name)
            if art is None:
                raise SourceError(
                    f"snapshot has no artifact for {name}", reason="database_not_in_snapshot"
                )
            if art.format != FMT_FULL:
                raise SourceError(
                    f"{name} is a {art.format} backup; a log backup restores only on top of a full base (point-in-time restore lands with --at)",
                    reason="log_needs_base",
                    database=name,
                )
            dest = target.database or name
            local = artifacts_dir / art.path
            server_file = self.server_path(local, target=target, sep=sep)
            if dry_run:
                commands.append(
                    [
                        "sqlcmd",
                        "-Q",
                        f"RESTORE DATABASE {quote_ident(dest)} FROM DISK = {quote_literal(server_file)} WITH CHECKSUM, RECOVERY, MOVE ...",
                    ]
                )
                continue
            exists = bool(
                conn.query(f"SELECT 1 FROM sys.databases WHERE name = {quote_literal(dest)}")
            )
            if exists:
                if not force:
                    self.log.error(
                        "restore target exists", reason="target_exists", database=dest, force=False
                    )
                    raise SourceError(
                        f"database {dest!r} exists on {conn.server}; pass --force to drop and replace it",
                        reason="target_exists",
                        database=dest,
                    )
                size = conn.scalar(
                    f"SELECT SUM(CAST(size AS bigint)) * 8192 FROM sys.master_files WHERE database_id = DB_ID({quote_literal(dest)})"
                )
                self.log.warn(
                    "dropping existing database",
                    reason="force_overwrite",
                    database=dest,
                    bytes=int(size),
                    server=conn.server,
                )
                notes.append(f"dropped existing {dest} ({int(size)} bytes)")
                conn.run(
                    f"ALTER DATABASE {quote_ident(dest)} SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE {quote_ident(dest)}"
                )
            moves = self._move_clauses(conn, server_file, dest, target, sep)
            # --force also overwrites data files left behind by an earlier restore under the
            # same name (REPLACE); without it a file collision is refused by the server
            sql = (
                f"RESTORE DATABASE {quote_ident(dest)} FROM DISK = {quote_literal(server_file)} WITH CHECKSUM, RECOVERY, "
                + ("REPLACE, " if force else "")
                + ", ".join(moves)
            )
            commands.append(["sqlcmd", "-Q", sql])
            conn.run(sql, timeout=None)
            restored.append(dest)
            self.log.info("database restored", database=dest, source_database=name)
        return RestoreResult(restored=restored, commands=commands, notes=notes, dry_run=dry_run)

    def restore_pitr(
        self,
        artifacts_dir: Path,
        chain: Chain,
        target: RestoreTarget,
        *,
        force: bool,
        dry_run: bool,
    ) -> RestoreResult:
        conn = self._target_conn(target)
        base = chain.base_manifest
        latest = chain.target.year == 9999
        stopat = (
            None if latest else chain.target.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        )
        sep = str(base.restore_hints.get("path_separator") or self.separator())
        if not dry_run and conn is not self.conn():
            _v, _b, sep = self.server_info(conn)
        by_object = {a.object: a for a in base.artifacts}
        commands: list[list[str]] = []
        notes = (
            ["STOPAT is interpreted in the server's time zone; gorde passes the target in UTC"]
            if stopat
            else []
        )
        restored: list[str] = []
        for db in base.databases:
            if db.status != "ok" or db.name not in by_object:
                continue
            dest = target.database or db.name
            base_file = self.server_path(
                artifacts_dir / by_object[db.name].path, target=target, sep=sep
            )
            logs = sorted(
                (s for s in chain.segments if s.name == db.name),
                key=lambda s: int(s.meta.get("first_lsn", 0)),
            )
            plan = [
                f"RESTORE DATABASE {quote_ident(dest)} FROM DISK = {quote_literal(base_file)} WITH CHECKSUM, NORECOVERY, MOVE ..."
            ]
            plan += [
                f"RESTORE LOG {quote_ident(dest)} FROM DISK = ... WITH CHECKSUM, NORECOVERY"
                + (f", STOPAT = '{stopat}'" if stopat else "")
                for _ in logs
            ]
            plan.append(f"RESTORE DATABASE {quote_ident(dest)} WITH RECOVERY")
            commands += [["sqlcmd", "-Q", p] for p in plan]
            if dry_run:
                continue
            if conn.query(f"SELECT 1 FROM sys.databases WHERE name = {quote_literal(dest)}"):
                if not force:
                    raise SourceError(
                        f"database {dest!r} exists on {conn.server}; pass --force to drop and replace it",
                        reason="target_exists",
                        database=dest,
                    )
                self.log.warn(
                    "dropping existing database",
                    reason="force_overwrite",
                    database=dest,
                    server=conn.server,
                )
                conn.run(
                    f"ALTER DATABASE {quote_ident(dest)} SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE {quote_ident(dest)}"
                )
            moves = self._move_clauses(conn, base_file, dest, target, sep)
            if force:
                moves = ["REPLACE", *moves]
            self.restore_norecovery(conn, dest, base_file, kind="full", moves=moves)
            for seg in logs:
                self.restore_norecovery(
                    conn,
                    dest,
                    self.server_path(artifacts_dir / seg.path, target=target, sep=sep),
                    kind="log",
                    stopat=stopat,
                )
            conn.run(f"RESTORE DATABASE {quote_ident(dest)} WITH RECOVERY", timeout=None)
            restored.append(dest)
            self.log.info(
                "database restored to point in time",
                database=dest,
                logs=len(logs),
                stopat=stopat or "end of chain",
            )
        return RestoreResult(restored=restored, commands=commands, notes=notes, dry_run=dry_run)

    def restore_norecovery(
        self,
        conn: SqlConn,
        dest: str,
        server_file: str,
        *,
        kind: str,
        moves: list[str] | None = None,
        stopat: str | None = None,
    ) -> None:
        """Building block for log chains (P6): apply one backup set WITH NORECOVERY."""
        what = "DATABASE" if kind == "full" else "LOG"
        opts = ["CHECKSUM", "NORECOVERY", *(moves or [])]
        if stopat:
            opts.append(f"STOPAT = {quote_literal(stopat)}")
        conn.run(
            f"RESTORE {what} {quote_ident(dest)} FROM DISK = {quote_literal(server_file)} WITH "
            + ", ".join(opts),
            timeout=None,
        )

    def target_ready(self, target: RestoreTarget) -> bool:
        try:
            self._target_conn(target).query("SELECT 1", timeout=20)
        except SourceError:
            return False
        return True

    def drop_database(self, target: RestoreTarget, name: str) -> None:
        conn = self._target_conn(target)
        conn.run(
            f"IF DB_ID({quote_literal(name)}) IS NOT NULL BEGIN "
            f"ALTER DATABASE {quote_ident(name)} SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
            f"DROP DATABASE {quote_ident(name)}; END"
        )
        self.log.info("scratch database dropped", database=name, server=conn.server)

    def inventory(self, target: RestoreTarget, database: str) -> Inventory:
        conn = self._target_conn(target)
        objects = {kind: int(n) for kind, n in conn.query(OBJECTS_SQL, database=database)}
        tables = {name: int(n) for name, n in conn.query(ROWCOUNT_SQL, database=database)}
        return Inventory(objects=objects, tables=tables)


def with_suppress_rmdir(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.rmdir()
