"""PostgreSQL: `pg_dump -Fc -Z0` per database plus `pg_dumpall --globals-only`."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from gorde.config.models import SourceConfig
from gorde.config.secrets import SecretRef
from gorde.core.checks import Check
from gorde.core.errors import SourceError
from gorde.core.manifest import ArtifactRecord, DatabaseOutcome, Manifest, Verification
from gorde.core.naming import artifact_filename
from gorde.core.pitr import Chain
from gorde.core.versions import Version
from gorde.sources import cold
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
from gorde.sources.postgres import pitr
from gorde.sources.postgres.conn import (
    OBJECTS_SQL,
    ROWCOUNT_SQL,
    PgConn,
    SnapshotSession,
    parse_objects,
    parse_rowcounts,
    quote_ident,
    quote_literal,
)

FMT_CUSTOM = "pg_custom"
FMT_DIRECTORY = "pg_directory"
FMT_GLOBALS = "pg_globals_sql"
GLOBALS_OBJECT = "globals"
CONSISTENCY = "repeatable_read_snapshot"


class PostgresSource(SourceConfig):
    engine: str = "postgres"
    host: str = "localhost"
    port: int = 5432
    user: str | None = None
    password: SecretRef | None = None
    maintenance_database: str = "postgres"
    sslmode: str | None = None
    connect_timeout: int = 10
    format: Literal["custom", "directory"] = "custom"
    """`directory` enables `-j N` parallel dumps (job.parallel) but cannot stream."""
    backup_type: Literal["logical", "basebackup", "wal"] = "logical"
    """`logical`: pg_dump per database. `basebackup`: pg_basebackup of the whole cluster, the
    base for point-in-time recovery. `wal`: ship the WAL segments archive_command left in
    `wal_spool` since the last run."""
    wal_spool: Path | None = None
    """Directory archive_command copies segments into, e.g. `cp %p /var/lib/gorde/wal/%f`."""
    wal_spool_delete: bool = True
    """Remove segments from the spool once their snapshot exists."""
    datadir: Path | None = None
    """The cluster's data directory on this host, for `mode: cold`."""
    globals_: bool = Field(default=True, alias="globals")
    """Dump roles and tablespaces with `pg_dumpall --globals-only` as a sibling artifact."""
    row_counts: Literal["exact", "none"] = "exact"
    """Record exact per-table row counts, consistent with the dump snapshot."""
    bin_dir: Path | None = None
    """Directory holding pg_dump/pg_restore/psql/pg_dumpall; defaults to PATH."""

    model_config = SourceConfig.model_config | {"populate_by_name": True}


class PostgresDriver(SourceDriver):
    engine = "postgres"
    config_model = PostgresSource
    capabilities = Capabilities(
        dump_formats=(
            FMT_CUSTOM,
            FMT_DIRECTORY,
            FMT_GLOBALS,
            "pg_basebackup",
            "pg_wal",
            "postgres_datadir",
        ),
        restore_formats=(
            FMT_CUSTOM,
            FMT_DIRECTORY,
            FMT_GLOBALS,
            "pg_basebackup",
            "pg_wal",
            "postgres_datadir",
        ),
        supports_online=True,
        supports_offline=True,
        supports_stream=True,
        supports_incremental=True,
        supports_pitr=True,
        granularity=Granularity.DATABASE,
        requires_local_execution=False,
        requires_superuser=False,
        client_tools={
            "pg_dump": ">=12",
            "pg_dumpall": ">=12",
            "pg_restore": ">=12",
            "psql": ">=12",
        },
        verification_level=2,
    )

    def __init__(self, config: SourceConfig, ctx: Any) -> None:
        super().__init__(config, ctx)
        self.bin_dir = self.cfg.bin_dir
        self._conn: PgConn | None = None
        self._server_version: Version | None = None
        self._superuser: bool | None = None

    @property
    def cfg(self) -> PostgresSource:
        assert isinstance(self.config, PostgresSource)
        return self.config

    def caps(self) -> Capabilities:
        caps = self.capabilities
        if self.ctx.job.mode == "cold":
            return replace(
                caps,
                supports_stream=False,
                supports_pitr=False,
                granularity=Granularity.INSTANCE,
                requires_local_execution=True,
                verification_level=1,
            )
        if self.cfg.backup_type == "logical":
            return replace(caps, supports_incremental=False, supports_offline=False)
        return replace(
            caps,
            supports_stream=False,
            supports_offline=False,
            supports_incremental=self.cfg.backup_type == "wal",
            granularity=Granularity.INSTANCE,
            requires_local_execution=self.cfg.backup_type == "wal",
            requires_superuser=self.cfg.backup_type == "basebackup",
            client_tools={**caps.client_tools, "pg_basebackup": ">=12"}
            if self.cfg.backup_type == "basebackup"
            else caps.client_tools,
            verification_level=2 if self.cfg.backup_type == "basebackup" else 1,
        )

    # -- connection -------------------------------------------------------------------

    def conn(self) -> PgConn:
        if self._conn is None:
            self._conn = PgConn(
                host=self.cfg.host,
                port=self.cfg.port,
                user=self.cfg.user,
                password=self.cfg.password.resolve() if self.cfg.password else None,
                maintenance_database=self.cfg.maintenance_database,
                sslmode=self.cfg.sslmode,
                connect_timeout=self.cfg.connect_timeout,
                bin_dir=self.cfg.bin_dir,
                credentials=self.ctx.credentials,
                log=self.log,
            )
        return self._conn

    def _target_conn(self, target: RestoreTarget) -> PgConn:
        src = self.conn()
        if not any((target.host, target.port, target.user, target.password)):
            return src
        return PgConn(
            host=target.host or src.host,
            port=target.port or src.port,
            user=target.user or src.user,
            password=target.password if target.password is not None else src.password,
            maintenance_database=src.maintenance_database,
            sslmode=src.sslmode,
            connect_timeout=src.connect_timeout,
            bin_dir=src.bin_dir,
            credentials=self.ctx.credentials,
            log=self.log,
        )

    def server_version(self) -> Version:
        if self._server_version is None:
            self._server_version = Version.parse(self.conn().scalar("SHOW server_version"))
        return self._server_version

    def is_superuser(self) -> bool:
        if self._superuser is None:
            self._superuser = (
                self.conn().scalar("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
                == "t"
            )
        return self._superuser

    # -- preflight / plan -------------------------------------------------------------

    def preflight(self) -> list[Check]:
        checks = super().preflight()
        if any(c.failed for c in checks):
            return checks
        try:
            server = self.server_version()
        except SourceError as e:
            checks.append(Check("postgres:connect", "fail", e.message, reason=e.reason))
            return checks
        checks.append(
            Check(
                "postgres:connect",
                "ok",
                f"{self.cfg.host}:{self.cfg.port} server {server}"
                + (
                    " (superuser)"
                    if self.is_superuser()
                    else " (not superuser: globals without role passwords)"
                ),
                data={"server_version": str(server)},
            )
        )
        client = self.find_tool("pg_dump").version
        if client is not None and client.major < server.major:
            self.log.error(
                "pg_dump older than server",
                reason="client_older_than_server",
                client=str(client),
                server=str(server),
            )
            checks.append(
                Check(
                    "postgres:client_version",
                    "fail",
                    f"pg_dump {client} is older than server {server}; its output may not restore",
                    reason="client_older_than_server",
                    data={"client": str(client), "server": str(server)},
                )
            )
        elif client is not None and client.major > server.major:
            # The archive needs a pg_restore at least as new as the pg_dump that wrote it, and a
            # newer pg_restore issues settings an older server rejects (17: transaction_timeout).
            self.log.warn(
                "pg_dump newer than server",
                reason="client_newer_than_server",
                client=str(client),
                server=str(server),
            )
            checks.append(
                Check(
                    "postgres:client_version",
                    "warn",
                    f"pg_dump {client} is newer than server {server}: the archive restores only into "
                    f"PostgreSQL {client.major}+; set bin_dir to a PostgreSQL {server.major} client "
                    "to restore into this server's version",
                    reason="client_newer_than_server",
                    data={"client": str(client), "server": str(server)},
                )
            )
        else:
            checks.append(
                Check("postgres:client_version", "ok", f"pg_dump {client} >= server {server.major}")
            )
        return checks

    def _databases(self) -> list[str]:
        conn = self.conn()
        if self.cfg.databases == "all":
            rows = conn.query(
                "SELECT datname FROM pg_database WHERE NOT datistemplate AND datallowconn ORDER BY 1"
            )
            names = [r[0] for r in rows]
        else:
            names = list(self.cfg.databases)
            existing = {
                r[0]
                for r in conn.query(
                    "SELECT datname FROM pg_database WHERE datname IN ("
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

    def is_serving(self) -> bool | None:
        try:
            self.conn().query("SELECT 1", timeout=max(5, self.cfg.connect_timeout + 2))
        except SourceError:
            return False
        return True

    def plan(self) -> SourcePlan:
        if self.ctx.job.mode == "cold":
            version = None
            with contextlib.suppress(SourceError):
                version = str(self.server_version())
            if version is None and self.cfg.datadir and (self.cfg.datadir / "PG_VERSION").is_file():
                version = (self.cfg.datadir / "PG_VERSION").read_text(encoding="utf-8").strip()
            return cold.plan_cold(self.ctx.job_name, self.engine, self.cfg.datadir, version)
        if self.cfg.backup_type == "basebackup":
            self.screen_extra_args(self.cfg.extra_args)
            return pitr.plan_basebackup(self)
        if self.cfg.backup_type == "wal":
            return pitr.plan_wal(self)
        extra = self.screen_extra_args(self.cfg.extra_args)
        for arg in extra:
            if arg in (
                "-f",
                "--file",
                "-F",
                "--format",
                "-d",
                "--dbname",
                "--snapshot",
            ) or arg.startswith(("--file=", "--format=", "--dbname=", "--snapshot=")):
                raise SourceError(
                    f"extra_args may not set {arg}; gorde owns output, format and target",
                    reason="extra_args_reserved",
                    arg=arg,
                )
        dbs = self._databases()
        server = self.server_version()
        sizes = (
            self.conn().query(
                "SELECT datname, pg_database_size(oid)::text FROM pg_database WHERE datname IN ("
                + ",".join(quote_literal(n) for n in dbs)
                + ")"
            )
            if dbs
            else []
        )
        fmt = FMT_CUSTOM if self.cfg.format == "custom" else FMT_DIRECTORY
        ext = "pgdump" if fmt == FMT_CUSTOM else "pgdir"
        artifacts = []
        if self.cfg.globals_:
            artifacts.append(
                PlannedArtifact(
                    object=GLOBALS_OBJECT,
                    format=FMT_GLOBALS,
                    filename=artifact_filename(self.ctx.job_name, GLOBALS_OBJECT, "sql"),
                )
            )
        artifacts += [
            PlannedArtifact(
                object=d, format=fmt, filename=artifact_filename(self.ctx.job_name, d, ext)
            )
            for d in dbs
        ]
        notes = []
        if len(dbs) > 1:
            notes.append(
                "each database is dumped under its own repeatable-read snapshot; the set is not "
                "cluster-consistent"
            )
        if not self.is_superuser() and self.cfg.globals_:
            notes.append("not a superuser: globals are dumped with --no-role-passwords")
        if fmt == FMT_DIRECTORY and self.ctx.job.parallel > 1:
            notes.append(f"directory format with {self.ctx.job.parallel} parallel workers")
        return SourcePlan(
            databases=dbs,
            artifacts=artifacts,
            dump_format=fmt,
            consistency=CONSISTENCY,
            cluster_consistent=len(dbs) == 1,
            server_version=str(server),
            estimated_bytes=sum(int(s[1]) for s in sizes),
            notes=notes,
        )

    # -- dump -------------------------------------------------------------------------

    def _pg_dump_argv(
        self, database: str, snapshot: str | None, *, fmt: str, out: Path | None
    ) -> list[str]:
        argv = [self.conn().tool("pg_dump"), "-w", "-Z", "0", "-d", database]
        if fmt == FMT_DIRECTORY:
            argv += ["-Fd", "-j", str(self.ctx.job.parallel)]
        else:
            argv += ["-Fc"]
        if snapshot:
            argv += [f"--snapshot={snapshot}"]
        argv += self.cfg.extra_args
        if out is not None:
            argv += ["-f", str(out)]
        return argv

    def _globals_argv(self, out: Path | None) -> list[str]:
        argv = [
            self.conn().tool("pg_dumpall"),
            "-w",
            "--globals-only",
            "-l",
            self.cfg.maintenance_database,
        ]
        if not self.is_superuser():
            argv.append("--no-role-passwords")
        if out is not None:
            argv += ["-f", str(out)]
        return argv

    def _pitr(self, session: SnapshotSession) -> dict[str, Any]:
        info: dict[str, Any] = {"snapshot": session.snapshot}
        with contextlib.suppress(SourceError, IndexError):
            info["lsn"] = session.exec("SELECT pg_current_wal_lsn()::text")[0]
        with contextlib.suppress(SourceError, IndexError):
            info["timeline"] = int(
                session.exec("SELECT timeline_id FROM pg_control_checkpoint()")[0]
            )
        return info

    def _counts(self, session: SnapshotSession) -> tuple[dict[str, int], dict[str, int] | None]:
        objects = parse_objects([ln.split("\t") for ln in session.exec(OBJECTS_SQL)])
        tables = None
        if self.cfg.row_counts == "exact":
            tables = parse_rowcounts([ln.split("\t") for ln in session.exec(ROWCOUNT_SQL)])
        return objects, tables

    def _run_client(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.log.debug("client exec", argv=argv)
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, env=self.conn().env(), check=False
            )
        except FileNotFoundError as e:
            raise SourceError(
                f"{argv[0]} not found", reason="tool_missing", tool=Path(argv[0]).name
            ) from e

    def _client_version(self) -> tuple[str, str | None]:
        tool = self.find_tool("pg_dump")
        return "pg_dump", str(tool.version) if tool.version else None

    def dump(self, staging: Path, plan: SourcePlan) -> DumpResult:
        if plan.dump_format == f"{self.engine}_datadir":
            assert self.cfg.datadir is not None
            return cold.dump_cold(
                self.log, staging, plan, self.cfg.datadir, self.engine, plan.server_version
            )
        if plan.dump_format == pitr.FMT_BASEBACKUP:
            return pitr.dump_basebackup(self, staging, plan)
        if plan.dump_format == pitr.FMT_WAL:
            return pitr.dump_wal(self, staging, plan)
        artifacts: list[ArtifactRecord] = []
        outcomes: list[DatabaseOutcome] = []
        argvs: list[list[str]] = []
        coords_by_db: dict[str, Any] = {}
        hints: dict[str, Any] = {"min_client_version": str(self.server_version().major)}
        for planned in plan.artifacts:
            out = staging / planned.filename
            if planned.object == GLOBALS_OBJECT:
                argv = self._globals_argv(out)
                argvs.append(argv)
                proc = self._run_client(argv)
                if proc.returncode != 0:
                    self.log.error(
                        "pg_dumpall failed", reason="pg_dumpall_failed", stderr=proc.stderr[-1000:]
                    )
                    raise SourceError(
                        f"pg_dumpall --globals-only failed: {proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else proc.returncode}",
                        reason="pg_dumpall_failed",
                    )
                artifacts.append(
                    ArtifactRecord(
                        path=planned.filename,
                        object=GLOBALS_OBJECT,
                        format=FMT_GLOBALS,
                        size_bytes=0,
                        sha256="",
                    )
                )
                hints["globals_artifact"] = planned.filename
                hints["globals_no_role_passwords"] = not self.is_superuser()
                continue
            try:
                with SnapshotSession(self.conn(), planned.object) as session:
                    objects, tables = self._counts(session)
                    coords_by_db[planned.object] = self._pitr(session)
                    argv = self._pg_dump_argv(
                        planned.object, session.snapshot, fmt=planned.format, out=out
                    )
                    argvs.append(argv)
                    proc = self._run_client(argv)
                if proc.returncode != 0:
                    raise SourceError(
                        f"pg_dump {planned.object} failed: {proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else proc.returncode}",
                        reason="pg_dump_failed",
                        stderr=proc.stderr[-1000:],
                    )
            except SourceError as e:
                self.log.error(
                    "database dump failed",
                    reason=e.reason,
                    database=planned.object,
                    error=e.message,
                )
                if out.is_dir():
                    shutil.rmtree(out, ignore_errors=True)
                elif out.exists():
                    out.unlink()
                outcomes.append(
                    DatabaseOutcome(
                        name=planned.object, status="failed", error=e.message, reason=e.reason
                    )
                )
                continue
            if planned.format == FMT_DIRECTORY:
                for f in sorted(p for p in out.rglob("*") if p.is_file()):
                    artifacts.append(
                        ArtifactRecord(
                            path=str(f.relative_to(staging)),
                            object=planned.object,
                            format=FMT_DIRECTORY,
                            size_bytes=0,
                            sha256="",
                        )
                    )
            else:
                artifacts.append(
                    ArtifactRecord(
                        path=planned.filename,
                        object=planned.object,
                        format=FMT_CUSTOM,
                        size_bytes=0,
                        sha256="",
                    )
                )
            outcomes.append(
                DatabaseOutcome(name=planned.object, status="ok", tables=tables, objects=objects)
            )
            self.log.info("database dumped", database=planned.object, tables=len(tables or {}))
        tool, version = self._client_version()
        return DumpResult(
            artifacts=artifacts,
            databases=outcomes,
            argv=argvs,
            server_version=str(self.server_version()),
            client_tool=tool,
            client_version=version,
            consistency=CONSISTENCY,
            pitr=coords_by_db,
            restore_hints=hints,
        )

    def after_snapshot(self, manifest: Manifest, snapshot_id: str) -> None:
        if manifest.dump_format == pitr.FMT_WAL:
            pitr.after_wal_snapshot(self, [a.object for a in manifest.artifacts])

    def restore_pitr(
        self,
        artifacts_dir: Path,
        chain: Chain,
        target: RestoreTarget,
        *,
        force: bool,
        dry_run: bool,
    ) -> RestoreResult:
        return pitr.restore_pitr(self, artifacts_dir, chain, target, force=force, dry_run=dry_run)

    @contextlib.contextmanager
    def open_stream(self, artifact: PlannedArtifact, plan: SourcePlan) -> Iterator[StreamHandle]:
        if artifact.format == FMT_DIRECTORY:
            raise SourceError("directory format cannot stream", reason="stream_unsupported")
        session: SnapshotSession | None = None
        objects: dict[str, int] = {}
        tables: dict[str, int] | None = None
        pitr: dict[str, Any] = {}
        if artifact.object == GLOBALS_OBJECT:
            argv = self._globals_argv(None)
        else:
            session = SnapshotSession(self.conn(), artifact.object).__enter__()
            try:
                objects, tables = self._counts(session)
                pitr[artifact.object] = self._pitr(session)
            except BaseException:
                session.close()
                raise
            argv = self._pg_dump_argv(artifact.object, session.snapshot, fmt=FMT_CUSTOM, out=None)
        self.log.debug("client exec", argv=argv)
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.conn().env()
            )
        except FileNotFoundError as e:
            if session:
                session.close()
            raise SourceError(f"{argv[0]} not found", reason="tool_missing") from e
        assert proc.stdout is not None and proc.stderr is not None
        err_chunks: list[bytes] = []

        def drain() -> None:
            with contextlib.suppress(OSError, ValueError):
                err_chunks.append(proc.stderr.read())  # type: ignore[union-attr]

        t = threading.Thread(target=drain, daemon=True)
        t.start()

        def finish() -> DumpResult:
            rc = proc.wait()
            t.join()
            if session:
                session.close()
            if rc != 0:
                err = b"".join(err_chunks).decode(errors="replace").strip()
                raise SourceError(
                    f"{Path(argv[0]).name} {artifact.object} exited {rc}: {err.splitlines()[-1] if err else ''}",
                    reason="pg_dump_failed",
                    exit_code=rc,
                    stderr=err[-1000:],
                )
            tool, version = self._client_version()
            hints: dict[str, Any] = {"min_client_version": str(self.server_version().major)}
            if artifact.object == GLOBALS_OBJECT:
                hints["globals_artifact"] = artifact.filename
                hints["globals_no_role_passwords"] = not self.is_superuser()
            return DumpResult(
                artifacts=[],
                databases=[
                    DatabaseOutcome(
                        name=artifact.object, status="ok", tables=tables, objects=objects
                    )
                ],
                server_version=str(self.server_version()),
                client_tool=tool,
                client_version=version,
                consistency=CONSISTENCY,
                pitr=pitr,
                restore_hints=hints,
            )

        def terminate() -> None:
            with contextlib.suppress(OSError):
                proc.kill()

        try:
            yield StreamHandle(reader=proc.stdout, finish=finish, argv=argv, terminate=terminate)
        finally:
            if proc.poll() is None:
                terminate()
                proc.wait()
            if session:
                session.close()

    # -- verify ------------------------------------------------------------------------

    def verify_artifact(self, path: Path, artifact: ArtifactRecord) -> Verification | None:
        if artifact.format in (FMT_GLOBALS, pitr.FMT_WAL):
            return None
        if artifact.format == pitr.FMT_BASEBACKUP:
            return pitr.verify_tar(path, artifact)
        if artifact.format == FMT_DIRECTORY:
            if Path(artifact.path).name != "toc.dat":
                return None
            target = path.parent
        else:
            target = path
        proc = self._run_client([self.conn().tool("pg_restore"), "--list", str(target)])
        if proc.returncode != 0:
            return Verification(
                level=2,
                passed=False,
                method="pg_restore --list",
                object=artifact.object,
                detail=proc.stderr.strip().splitlines()[-1]
                if proc.stderr.strip()
                else f"exit {proc.returncode}",
            )
        entries = sum(1 for ln in proc.stdout.splitlines() if ln and not ln.startswith(";"))
        return Verification(
            level=2,
            passed=True,
            method="pg_restore --list",
            object=artifact.object,
            detail=f"{entries} TOC entries",
        )

    # -- restore -----------------------------------------------------------------------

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
        if manifest.dump_format == f"{self.engine}_datadir":
            return cold.restore_cold(
                self.log, artifacts_dir, manifest, target, force=force, dry_run=dry_run
            )
        if manifest.dump_format in (pitr.FMT_BASEBACKUP, pitr.FMT_WAL):
            raise SourceError(
                f"{manifest.dump_format} snapshots restore with --at (a point in time or `latest`), "
                "which assembles the base and its WAL",
                reason="pitr_required",
            )
        conn = self._target_conn(target)
        wanted = databases or [d.name for d in manifest.databases if d.status == "ok"]
        if target.database and len(wanted) != 1:
            raise SourceError(
                "--target-database renames exactly one database; select one with --database",
                reason="rename_needs_single_database",
            )
        commands: list[list[str]] = []
        notes: list[str] = []
        restored: list[str] = []
        by_object: dict[str, list[ArtifactRecord]] = {}
        for a in manifest.artifacts:
            by_object.setdefault(a.object, []).append(a)

        globals_art = by_object.get(GLOBALS_OBJECT)
        want_globals = bool(globals_art) and target.options.get("globals", True)
        if want_globals and globals_art:
            gpath = artifacts_dir / globals_art[0].path
            commands.append([conn.tool("psql"), "-d", conn.maintenance_database, "-f", str(gpath)])
            if not dry_run:
                proc = conn.run_file(conn.maintenance_database, gpath, stop_on_error=False)
                errors = [ln for ln in proc.stderr.splitlines() if "ERROR" in ln]
                if errors:
                    self.log.warn(
                        "globals restore reported errors (existing roles are expected)",
                        reason="globals_restore_errors",
                        count=len(errors),
                        first=errors[0][-200:],
                    )
                    notes.append(
                        f"globals: {len(errors)} statements failed (roles that already exist)"
                    )

        server = Version.parse(conn.scalar("SHOW server_version")) if not dry_run else None
        for name in wanted:
            arts = by_object.get(name)
            if not arts:
                raise SourceError(
                    f"snapshot has no artifact for {name}", reason="database_not_in_snapshot"
                )
            dest = target.database or name
            exists_sql = f"SELECT 1 FROM pg_database WHERE datname = {quote_literal(dest)}"
            drop_sql = f"DROP DATABASE {quote_ident(dest)}" + (
                " WITH (FORCE)" if server is None or server.major >= 13 else ""
            )
            create_sql = f"CREATE DATABASE {quote_ident(dest)} TEMPLATE template0"
            art_path = artifacts_dir / arts[0].path
            if arts[0].format == FMT_DIRECTORY:
                art_path = art_path.parent
            restore_argv = [conn.tool("pg_restore"), "-w", "--exit-on-error", "-d", dest]
            if arts[0].format == FMT_DIRECTORY and self.ctx.job.parallel > 1:
                restore_argv += ["-j", str(self.ctx.job.parallel)]
            restore_argv.append(str(art_path))
            commands += [["psql", "-c", create_sql], restore_argv]
            if dry_run:
                continue
            exists = bool(conn.query(exists_sql))
            if exists:
                if not force:
                    self.log.error(
                        "restore target exists", reason="target_exists", database=dest, force=False
                    )
                    raise SourceError(
                        f"database {dest!r} exists on {conn.host}:{conn.port}; pass --force to drop and replace it",
                        reason="target_exists",
                        database=dest,
                    )
                size = conn.scalar(
                    f"SELECT pg_size_pretty(pg_database_size({quote_literal(dest)}))"
                )
                self.log.warn(
                    "dropping existing database",
                    reason="force_overwrite",
                    database=dest,
                    size=size,
                    host=conn.host,
                    port=conn.port,
                )
                notes.append(f"dropped existing {dest} ({size})")
                conn.query(drop_sql)
            conn.query(create_sql)
            self.log.debug("client exec", argv=restore_argv)
            proc = subprocess.run(
                restore_argv, capture_output=True, text=True, env=conn.env(), check=False
            )
            if proc.returncode != 0:
                err = proc.stderr.strip()
                self.log.error(
                    "pg_restore failed",
                    reason="pg_restore_failed",
                    database=dest,
                    stderr=err[-1000:],
                )
                raise SourceError(
                    f"pg_restore into {dest} failed: {err.splitlines()[-1] if err else proc.returncode}",
                    reason="pg_restore_failed",
                    database=dest,
                )
            restored.append(dest)
            self.log.info("database restored", database=dest, source_database=name)
        return RestoreResult(restored=restored, commands=commands, notes=notes, dry_run=dry_run)

    def target_ready(self, target: RestoreTarget) -> bool:
        try:
            self._target_conn(target).query("SELECT 1", timeout=15)
        except SourceError:
            return False
        return True

    def drop_database(self, target: RestoreTarget, name: str) -> None:
        conn = self._target_conn(target)
        server = Version.parse(conn.scalar("SHOW server_version"))
        force = " WITH (FORCE)" if server.major >= 13 else ""
        conn.query(f"DROP DATABASE IF EXISTS {quote_ident(name)}{force}")
        self.log.info("scratch database dropped", database=name, host=conn.host, port=conn.port)

    def inventory(self, target: RestoreTarget, database: str) -> Inventory:
        conn = self._target_conn(target)
        objects = parse_objects(conn.query(OBJECTS_SQL, database=database))
        tables = parse_rowcounts(conn.query(ROWCOUNT_SQL, database=database))
        return Inventory(objects=objects, tables=tables)
