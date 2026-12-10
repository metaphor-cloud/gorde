"""MySQL / MariaDB: `mysqldump --single-transaction` per database, consistency traps handled."""

from __future__ import annotations

import contextlib
import re
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

from gorde.config.models import SourceConfig
from gorde.config.secrets import SecretRef
from gorde.core.checks import Check
from gorde.core.errors import SourceError
from gorde.core.manifest import ArtifactRecord, DatabaseOutcome, Manifest, Verification
from gorde.core.naming import artifact_filename
from gorde.core.pitr import Chain
from gorde.core.tools import ClientTool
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
from gorde.sources.mysql.conn import (
    NON_TRANSACTIONAL,
    SYSTEM_SCHEMAS,
    ClientInfo,
    MyConn,
    SnapshotSession,
    objects_sql,
    parse_client_version,
    parse_objects,
    parse_server_version,
    quote_ident,
    quote_literal,
    tables_sql,
)

FORMAT = "mysql_logical"
SOURCE_DATA_RENAME = Version((8, 0, 26))
HEADER_BYTES = 64 * 1024
TRAILER_BYTES = 4 * 1024
DUMP_COMPLETED = b"-- Dump completed"
"""mysqldump's last line. Without it, a stream that exited 0 still ended early."""
NO_TRAILER_ARGS = frozenset({"--skip-comments", "--compact", "--comments=0", "--comments=FALSE"})
_MASTER_RE = re.compile(
    r"CHANGE (?:MASTER|REPLICATION SOURCE) TO (?:MASTER|SOURCE)_LOG_FILE='([^']+)',\s*(?:MASTER|SOURCE)_LOG_POS=(\d+)"
)
_GTID_PURGED_RE = re.compile(r"GTID_PURGED=/\*!80000 '\+'\*/ '([^']*)'")
TOOL_ALIASES = {
    "mysqldump": ("mysqldump", "mariadb-dump"),
    "mysql": ("mysql", "mariadb"),
    "mysqlbinlog": ("mysqlbinlog", "mariadb-binlog"),
}
FMT_BINLOG = "mysql_binlog"


class MySQLSource(SourceConfig):
    engine: str = "mysql"
    host: str = "localhost"
    port: int = 3306
    user: str | None = None
    password: SecretRef | None = None
    connect_timeout: int = 10
    ssl_mode: str | None = None
    non_transactional: Literal["refuse", "lock_tables"] = "refuse"
    """What to do when a table in scope uses MyISAM/Aria/MEMORY/...: `--single-transaction`
    cannot make those consistent. `lock_tables` blocks writes for the duration of the dump."""
    binlog_coordinates: Literal["auto", "off"] = "auto"
    """Record binlog file/position via --source-data=2 when the binary log is enabled."""
    row_counts: Literal["exact", "none"] = "exact"
    backup_type: Literal["logical", "binlog"] = "logical"
    """`binlog`: ship the rotated binary logs not yet in the repository (point-in-time chain)."""
    flush_logs: bool = True
    """`FLUSH BINARY LOGS` before a binlog run so the current log rotates and can be shipped."""
    datadir: Path | None = None
    """The server's data directory on this host, for `mode: cold`."""
    bin_dir: Path | None = None


class MySQLDriver(SourceDriver):
    engine = "mysql"
    config_model = MySQLSource
    capabilities = Capabilities(
        dump_formats=(FORMAT, "mysql_binlog", "mysql_datadir"),
        restore_formats=(FORMAT, "mysql_binlog", "mysql_datadir"),
        supports_online=True,
        supports_offline=True,
        supports_stream=True,
        supports_incremental=True,
        supports_pitr=True,
        granularity=Granularity.DATABASE,
        requires_local_execution=False,
        requires_superuser=False,
        client_tools={"mysqldump": ">=5.7", "mysql": ">=5.7"},
        verification_level=1,
    )

    def caps(self) -> Capabilities:
        if self.ctx.job.mode == "cold":
            return replace(
                self.capabilities,
                supports_stream=False,
                supports_pitr=False,
                granularity=Granularity.INSTANCE,
                requires_local_execution=True,
            )
        if self.cfg.backup_type == "logical":
            return replace(self.capabilities, supports_incremental=False, supports_offline=False)
        return replace(
            self.capabilities,
            supports_stream=False,
            supports_offline=False,
            granularity=Granularity.INSTANCE,
            client_tools={**self.capabilities.client_tools, "mysqlbinlog": ">=5.7"},
        )

    def __init__(self, config: SourceConfig, ctx: Any) -> None:
        super().__init__(config, ctx)
        self.bin_dir = self.cfg.bin_dir
        self._conn: MyConn | None = None
        self._server: tuple[Version, str] | None = None
        self._client: ClientInfo | None = None
        self._tools: dict[str, ClientTool] = {}
        self._log_bin: bool | None = None

    @property
    def cfg(self) -> MySQLSource:
        assert isinstance(self.config, MySQLSource)
        return self.config

    # -- tools and connection ---------------------------------------------------------------

    def tool(self, kind: str) -> ClientTool:
        """Resolve `mysqldump` or `mysql`, accepting the MariaDB names as alternatives."""
        if kind not in self._tools:
            found: ClientTool | None = None
            for name in TOOL_ALIASES[kind]:
                t = self.find_tool(name)
                if t.found:
                    found = t
                    break
            self._tools[kind] = found or ClientTool(name=kind, path=None, version=None)
        return self._tools[kind]

    def _tool_names(self) -> tuple[Path | None, dict[str, str]]:
        """Directory and per-kind binary names, resolved once from what is installed."""
        names: dict[str, str] = {}
        directory: Path | None = self.cfg.bin_dir
        for kind in TOOL_ALIASES:
            t = self.tool(kind)
            if t.path:
                names[kind] = Path(t.path).name
                directory = Path(t.path).parent
        return directory, names

    def conn(self) -> MyConn:
        if self._conn is None:
            directory, names = self._tool_names()
            self._conn = MyConn(
                host=self.cfg.host,
                port=self.cfg.port,
                user=self.cfg.user,
                password=self.cfg.password.resolve() if self.cfg.password else None,
                connect_timeout=self.cfg.connect_timeout,
                ssl_mode=self.cfg.ssl_mode,
                bin_dir=directory,
                credentials=self.ctx.credentials,
                log=self.log,
                tool_names=names,
            )
        return self._conn

    def _target_conn(self, target: RestoreTarget) -> MyConn:
        src = self.conn()
        if not any((target.host, target.port, target.user, target.password)):
            return src
        return MyConn(
            host=target.host or src.host,
            port=target.port or src.port,
            user=target.user or src.user,
            password=target.password if target.password is not None else src.password,
            connect_timeout=src.connect_timeout,
            ssl_mode=src.ssl_mode,
            bin_dir=src.bin_dir,
            credentials=self.ctx.credentials,
            log=self.log,
            tool_names=dict(src.tool_names),
            cnf_name="my-target.cnf",
        )

    def server(self) -> tuple[Version, str]:
        if self._server is None:
            self._server = parse_server_version(self.conn().scalar("SELECT VERSION()"))
        return self._server

    def client(self) -> ClientInfo:
        if self._client is None:
            t = self.tool("mysqldump")
            self._client = (
                parse_client_version(t.raw_version)
                if t.raw_version
                else ClientInfo(Version((0,)), "mysql")
            )
        return self._client

    def log_bin_enabled(self) -> bool:
        if self._log_bin is None:
            rows = self.conn().query("SHOW VARIABLES LIKE 'log_bin'")
            self._log_bin = bool(rows) and rows[0][1].upper() in ("ON", "1")
        return self._log_bin

    # -- preflight / plan -------------------------------------------------------------------

    def preflight(self) -> list[Check]:
        checks: list[Check] = []
        for kind, constraint in self.capabilities.client_tools.items():
            t = self.tool(kind)
            if not t.found:
                checks.append(
                    Check(
                        f"tool:{kind}",
                        "fail",
                        f"{' or '.join(TOOL_ALIASES[kind])} not found on PATH",
                        reason="tool_missing",
                    )
                )
                continue
            info = parse_client_version(t.raw_version) if t.raw_version else None
            checks.append(
                Check(
                    f"tool:{kind}",
                    "ok" if info else "warn",
                    f"{Path(t.path or '').name} {info.version if info else '?'} ({info.variant if info else 'unknown'}) at {t.path}",
                    reason=None if info else "tool_version_unknown",
                    data={
                        "path": t.path,
                        "version": str(info.version) if info else None,
                        "variant": info.variant if info else None,
                        "constraint": constraint,
                    },
                )
            )
        if any(c.failed for c in checks):
            return checks
        try:
            server, variant = self.server()
        except SourceError as e:
            checks.append(Check("mysql:connect", "fail", e.message, reason=e.reason))
            return checks
        checks.append(
            Check(
                "mysql:connect",
                "ok",
                f"{self.cfg.host}:{self.cfg.port} {variant} {server}",
                data={"server_version": str(server), "variant": variant},
            )
        )
        client = self.client()
        if client.variant == variant and client.version.major < server.major:
            self.log.error(
                "dump client older than server",
                reason="client_older_than_server",
                client=str(client.version),
                server=str(server),
            )
            checks.append(
                Check(
                    "mysql:client_version",
                    "fail",
                    f"{client.variant} client {client.version} is older than server {server}; its output may not restore",
                    reason="client_older_than_server",
                    data={"client": str(client.version), "server": str(server)},
                )
            )
        elif client.variant != variant:
            checks.append(
                Check(
                    "mysql:client_version",
                    "warn",
                    f"{client.variant} client {client.version} against {variant} server {server}: compatibility flags applied",
                    reason="client_variant_mismatch",
                )
            )
        else:
            checks.append(
                Check(
                    "mysql:client_version",
                    "ok",
                    f"{client.variant} client {client.version} >= server {server.major}",
                )
            )
        checks.append(
            Check(
                "mysql:binlog",
                "ok" if self.log_bin_enabled() else "warn",
                "binary log enabled: coordinates recorded"
                if self.log_bin_enabled()
                else "binary log disabled: no PITR coordinates",
                reason=None if self.log_bin_enabled() else "binlog_disabled",
            )
        )
        checks.append(
            Check(
                "mysql:verification",
                "warn",
                "no engine-level check exists for a logical dump; only sha256 (level 1) and verify --restore (level 3)",
                reason="no_level2_verification",
            )
        )
        return checks

    def _databases(self) -> list[str]:
        conn = self.conn()
        if self.cfg.databases == "all":
            rows = conn.query(
                "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA ORDER BY SCHEMA_NAME"
            )
            names = [r[0] for r in rows if r[0] not in SYSTEM_SCHEMAS]
        else:
            names = list(self.cfg.databases)
            existing = {
                r[0]
                for r in conn.query(
                    "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME IN ("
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

    def _engines(self, databases: list[str]) -> dict[str, list[tuple[str, str]]]:
        """Non-transactional tables per database: [(table, engine)]."""
        if not databases:
            return {}
        rows = self.conn().query(
            "SELECT TABLE_SCHEMA, TABLE_NAME, ENGINE FROM information_schema.TABLES WHERE TABLE_TYPE = 'BASE TABLE' AND TABLE_SCHEMA IN ("
            + ",".join(quote_literal(d) for d in databases)
            + ") ORDER BY 1, 2"
        )
        out: dict[str, list[tuple[str, str]]] = {}
        for schema, table, engine in rows:
            if engine in NON_TRANSACTIONAL or (
                engine and engine.upper() in {e.upper() for e in NON_TRANSACTIONAL}
            ):
                out.setdefault(schema, []).append((table, engine))
        return out

    # -- binlog shipping -------------------------------------------------------------------

    def _shipped_binlogs(self) -> set[str]:
        shipped: set[str] = set()
        for m in self.ctx.history():
            if m.dump_format == FMT_BINLOG:
                shipped.update(a.object for a in m.artifacts)
        return shipped

    def plan_binlog(self) -> SourcePlan:
        if not self.log_bin_enabled():
            raise SourceError(
                "binary log is disabled on the server; nothing to ship", reason="binlog_disabled"
            )
        if self.cfg.flush_logs:
            self.conn().query("FLUSH BINARY LOGS")
        rows = self.conn().query("SHOW BINARY LOGS")
        names = [r[0] for r in rows]
        rotated = names[:-1]  # the last one is being written
        shipped = self._shipped_binlogs()
        todo = [n for n in rotated if n not in shipped]
        server, variant = self.server()
        return SourcePlan(
            databases=todo,
            artifacts=[PlannedArtifact(object=n, format=FMT_BINLOG, filename=n) for n in todo],
            dump_format=FMT_BINLOG,
            consistency="binlog",
            cluster_consistent=True,
            server_version=str(server),
            engine_variant=variant,
            estimated_bytes=sum(int(r[1]) for r in rows if r[0] in todo),
            notes=[f"{len(todo)} rotated binary log(s) not yet in the repository"]
            + ([] if todo else ["nothing to ship"]),
        )

    def dump_binlog(self, staging: Path, plan: SourcePlan) -> DumpResult:
        argv = [
            *self.conn().base_argv("mysqlbinlog"),
            "--read-from-remote-server",
            "--raw",
            f"--result-file={staging}/",
            *plan.databases,
        ]
        self.log.debug("client exec", argv=argv)
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, env=self.conn().env(), check=False
            )
        except FileNotFoundError as e:
            raise SourceError(
                f"{argv[0]} not found", reason="tool_missing", tool="mysqlbinlog"
            ) from e
        if proc.returncode != 0:
            err = proc.stderr.strip()
            self.log.error("mysqlbinlog failed", reason="mysqlbinlog_failed", stderr=err[-1000:])
            return DumpResult(
                artifacts=[],
                databases=[
                    DatabaseOutcome(
                        name=n,
                        status="failed",
                        error=err.splitlines()[-1] if err else str(proc.returncode),
                        reason="mysqlbinlog_failed",
                    )
                    for n in plan.databases
                ],
                argv=[argv],
            )
        artifacts: list[ArtifactRecord] = []
        outcomes: list[DatabaseOutcome] = []
        for name in plan.databases:
            if (staging / name).is_file():
                artifacts.append(
                    ArtifactRecord(
                        path=name, object=name, format=FMT_BINLOG, size_bytes=0, sha256=""
                    )
                )
                outcomes.append(DatabaseOutcome(name=name, status="ok"))
            else:
                outcomes.append(
                    DatabaseOutcome(
                        name=name,
                        status="failed",
                        error="not written by mysqlbinlog",
                        reason="mysqlbinlog_failed",
                    )
                )
        server, variant = self.server()
        tool = self.tool("mysqlbinlog")
        return DumpResult(
            artifacts=artifacts,
            databases=outcomes,
            argv=[argv],
            server_version=str(server),
            client_tool=Path(tool.path or "mysqlbinlog").name,
            client_version=str(parse_client_version(tool.raw_version).version)
            if tool.raw_version
            else None,
            consistency="binlog",
            pitr={n: {} for n in plan.databases},
            engine_variant=variant,
        )

    def restore_pitr(
        self,
        artifacts_dir: Path,
        chain: Chain,
        target: RestoreTarget,
        *,
        force: bool,
        dry_run: bool,
    ) -> RestoreResult:
        base = chain.base_manifest
        result = self.restore(
            artifacts_dir, base, target, databases=None, force=force, dry_run=dry_run
        )
        conn = self._target_conn(target)
        latest = chain.target.year == 9999
        stop = (
            None
            if latest
            else (chain.target.astimezone().replace(microsecond=0) + timedelta(seconds=1)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        )
        notes = list(result.notes)
        notes.append(
            "binlog replay is filtered per database with --database from each dump's own coordinates; statements that switch databases mid-statement are not replayed"
        )
        notes.append(
            "replay uses --skip-gtids; the target must accept anonymous transactions (gtid_mode OFF or ON_PERMISSIVE)"
        )
        if stop:
            notes.append(
                f"binlog timestamps have one-second resolution; every transaction committed within {chain.target.isoformat()}'s second is included"
            )
        by_key: dict[int, Any] = {}
        for seg in chain.segments:
            num = _binlog_num(seg.name)
            if num is not None:
                by_key[num] = seg
        for db in base.databases:
            coords = base.pitr.get(db.name)
            if db.status != "ok" or not isinstance(coords, dict) or not coords.get("binlog_file"):
                notes.append(f"{db.name}: no binlog coordinates in the base; not replayed")
                continue
            start_num = _binlog_num(str(coords["binlog_file"]))
            files = [by_key[k] for k in sorted(by_key) if start_num is not None and k >= start_num]
            if not files:
                notes.append(
                    f"{db.name}: no binlog segments after {coords['binlog_file']}; base only"
                )
                continue
            argv = [
                *conn.base_argv("mysqlbinlog"),
                "--skip-gtids",
                f"--database={db.name}",
                f"--start-position={coords['binlog_position']}",
            ]
            if stop:
                argv.append(f"--stop-datetime={stop}")
            argv += [str(artifacts_dir / f.path) for f in files]
            load = [*conn.base_argv("mysql"), "-D", target.database or db.name]
            result.commands.append([*argv, "|", *load])
            if dry_run:
                continue
            self.log.debug("client exec", argv=argv)
            with subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=conn.env()
            ) as binlog:
                loader = subprocess.run(
                    load,
                    stdin=binlog.stdout,
                    capture_output=True,
                    text=True,
                    env=conn.env(),
                    check=False,
                )
                _, berr = binlog.communicate()
            if binlog.returncode != 0:
                raise SourceError(
                    f"mysqlbinlog failed for {db.name}: {berr.decode(errors='replace').strip().splitlines()[-1] if berr.strip() else binlog.returncode}",
                    reason="binlog_replay_failed",
                    database=db.name,
                )
            if loader.returncode != 0:
                err = loader.stderr.strip()
                raise SourceError(
                    f"binlog replay into {target.database or db.name} failed: {err.splitlines()[-1] if err else loader.returncode}",
                    reason="binlog_replay_failed",
                    database=db.name,
                )
            self.log.info(
                "binlog replayed", database=db.name, segments=len(files), stop=stop or "end of logs"
            )
        return RestoreResult(
            restored=result.restored, commands=result.commands, notes=notes, dry_run=dry_run
        )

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
                version = str(self.server()[0])
            return cold.plan_cold(self.ctx.job_name, self.engine, self.cfg.datadir, version)
        if self.cfg.backup_type == "binlog":
            return self.plan_binlog()
        extra = self.screen_extra_args(self.cfg.extra_args)
        for arg in extra:
            key = arg.split("=", 1)[0]
            if key in (
                "--result-file",
                "-r",
                "--databases",
                "-B",
                "--all-databases",
                "-A",
                "--single-transaction",
                "--lock-tables",
                "--lock-all-tables",
                "--defaults-extra-file",
                "--defaults-file",
                "-p",
                "--password",
                "-u",
                "--user",
                "-h",
                "--host",
                "-P",
                "--port",
            ):
                raise SourceError(
                    f"extra_args may not set {arg}; gorde owns connection, scope and consistency flags",
                    reason="extra_args_reserved",
                    arg=arg,
                )
        dbs = self._databases()
        server, variant = self.server()
        non_tx = self._engines(dbs)
        consistency = "single_transaction"
        notes = [
            "concurrent DDL during --single-transaction is not protected against by any client; the dump may fail or be inconsistent"
        ]
        if non_tx:
            listing = "; ".join(
                f"{db}: " + ", ".join(f"{t} ({e})" for t, e in tables)
                for db, tables in non_tx.items()
            )
            if self.cfg.non_transactional == "refuse":
                self.log.error(
                    "non-transactional tables in scope",
                    reason="non_transactional_tables",
                    tables=listing,
                )
                raise SourceError(
                    f"non-transactional tables in scope, --single-transaction cannot dump them consistently: {listing}. "
                    "Set non_transactional: lock_tables to dump under a table lock (blocks writes), or exclude the database",
                    reason="non_transactional_tables",
                    tables={db: [t for t, _ in tables] for db, tables in non_tx.items()},
                )
            consistency = "lock_tables"
            notes.append(
                f"non-transactional tables force --lock-tables (writes blocked during the dump): {listing}"
            )
        if len(dbs) > 1:
            notes.append(
                "each database is dumped under its own snapshot; the set is not instance-consistent"
            )
        notes.append(
            "no engine-level (level 2) verification exists for a logical dump; prune needs verify --restore or require_level_for_prune: 1"
        )
        if not self.log_bin_enabled():
            notes.append("binary log disabled on the server: no binlog coordinates recorded")
        sizes = (
            self.conn().query(
                "SELECT TABLE_SCHEMA, COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0) FROM information_schema.TABLES WHERE TABLE_SCHEMA IN ("
                + ",".join(quote_literal(d) for d in dbs)
                + ") GROUP BY TABLE_SCHEMA"
            )
            if dbs
            else []
        )
        return SourcePlan(
            databases=dbs,
            artifacts=[
                PlannedArtifact(
                    object=d, format=FORMAT, filename=artifact_filename(self.ctx.job_name, d, "sql")
                )
                for d in dbs
            ],
            dump_format=FORMAT,
            consistency=consistency,
            cluster_consistent=len(dbs) == 1,
            server_version=str(server),
            engine_variant=variant,
            estimated_bytes=sum(int(float(s[1])) for s in sizes),
            notes=notes,
        )

    # -- dump ----------------------------------------------------------------------------

    def _expects_trailer(self) -> bool:
        return not any(a in NO_TRAILER_ARGS for a in self.cfg.extra_args)

    def _dump_argv(self, database: str, consistency: str, out: Path | None) -> list[str]:
        conn = self.conn()
        client = self.client()
        _server, variant = self.server()
        argv = [
            *conn.base_argv("mysqldump"),
            "--quick",
            "--routines",
            "--events",
            "--triggers",
            "--hex-blob",
            "--default-character-set=utf8mb4",
        ]
        argv.append(
            "--single-transaction" if consistency == "single_transaction" else "--lock-tables"
        )
        if client.variant == "mysql":
            argv.append("--set-gtid-purged=OFF")
            if variant == "mariadb" and client.version >= Version((8,)):
                argv.append("--column-statistics=0")
        if self.cfg.binlog_coordinates == "auto" and self.log_bin_enabled():
            if client.variant == "mysql" and client.version >= SOURCE_DATA_RENAME:
                argv.append("--source-data=2")
            else:
                argv.append("--master-data=2")
        argv += self.cfg.extra_args
        if out is not None:
            argv += ["--result-file", str(out)]
        argv.append(database)
        return argv

    def _counts(
        self, session: SnapshotSession, database: str
    ) -> tuple[dict[str, int], dict[str, int] | None]:
        objects = parse_objects(session.exec(objects_sql(database)))
        tables: dict[str, int] | None = None
        if self.cfg.row_counts == "exact":
            tables = {}
            for name, _engine in session.exec(tables_sql(database)):
                rows = session.exec(
                    f"SELECT COUNT(*) FROM {quote_ident(database)}.{quote_ident(name)}"
                )
                tables[name] = int(rows[0][0])
        return objects, tables

    def _gtid(self, session: SnapshotSession) -> str | None:
        _, variant = self.server()
        sql = (
            "SELECT @@gtid_binlog_pos" if variant == "mariadb" else "SELECT @@global.gtid_executed"
        )
        with contextlib.suppress(SourceError, IndexError):
            val = session.exec(sql)[0][0]
            return val.replace("\n", "") or None
        return None

    def _charset(self, database: str) -> dict[str, str]:
        rows = self.conn().query(
            "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = "
            + quote_literal(database)
        )
        return {"charset": rows[0][0], "collation": rows[0][1]} if rows else {}

    @staticmethod
    def parse_header(head: bytes) -> dict[str, Any]:
        text = head.decode(errors="replace")
        out: dict[str, Any] = {}
        m = _MASTER_RE.search(text)
        if m:
            out["binlog_file"], out["binlog_position"] = m.group(1), int(m.group(2))
        g = _GTID_PURGED_RE.search(text)
        if g:
            out["gtid_purged"] = g.group(1).replace("\n", "")
        return out

    def _run_dump(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.log.debug("client exec", argv=argv)
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, env=self.conn().env(), check=False
            )
        except FileNotFoundError as e:
            raise SourceError(f"{argv[0]} not found", reason="tool_missing") from e

    def _hints(self) -> dict[str, Any]:
        server, variant = self.server()
        return {
            "min_client_version": str(server.major),
            "engine_variant": variant,
            "row_counts_consistency": "separate_snapshot_session",
        }

    def dump(self, staging: Path, plan: SourcePlan) -> DumpResult:
        if plan.dump_format == f"{self.engine}_datadir":
            assert self.cfg.datadir is not None
            return cold.dump_cold(
                self.log, staging, plan, self.cfg.datadir, self.engine, plan.server_version
            )
        if plan.dump_format == FMT_BINLOG:
            return self.dump_binlog(staging, plan)
        artifacts: list[ArtifactRecord] = []
        outcomes: list[DatabaseOutcome] = []
        argvs: list[list[str]] = []
        pitr: dict[str, Any] = {}
        hints = self._hints()
        hints["databases"] = {}
        for planned in plan.artifacts:
            out = staging / planned.filename
            try:
                hints["databases"][planned.object] = self._charset(planned.object)
                with SnapshotSession(self.conn(), planned.object) as session:
                    objects, tables = self._counts(session, planned.object)
                    coords: dict[str, Any] = {}
                    gtid = self._gtid(session)
                    if gtid:
                        coords["gtid_executed"] = gtid
                    argv = self._dump_argv(planned.object, plan.consistency, out)
                    argvs.append(argv)
                    proc = self._run_dump(argv)
                if proc.returncode != 0:
                    err = proc.stderr.strip()
                    raise SourceError(
                        f"mysqldump {planned.object} failed: {err.splitlines()[-1] if err else proc.returncode}",
                        reason="mysqldump_failed",
                        stderr=err[-1000:],
                    )
                if proc.stderr.strip():
                    self.log.warn(
                        "mysqldump warnings",
                        reason="mysqldump_warnings",
                        database=planned.object,
                        stderr=proc.stderr.strip()[-500:],
                    )
                with out.open("rb") as fh:
                    coords.update(self.parse_header(fh.read(HEADER_BYTES)))
            except SourceError as e:
                self.log.error(
                    "database dump failed",
                    reason=e.reason,
                    database=planned.object,
                    error=e.message,
                )
                if out.exists():
                    out.unlink()
                outcomes.append(
                    DatabaseOutcome(
                        name=planned.object, status="failed", error=e.message, reason=e.reason
                    )
                )
                continue
            pitr[planned.object] = coords
            artifacts.append(
                ArtifactRecord(
                    path=planned.filename,
                    object=planned.object,
                    format=FORMAT,
                    size_bytes=0,
                    sha256="",
                )
            )
            outcomes.append(
                DatabaseOutcome(name=planned.object, status="ok", tables=tables, objects=objects)
            )
            self.log.info(
                "database dumped",
                database=planned.object,
                tables=len(tables or {}),
                binlog=coords.get("binlog_file"),
            )
        server, variant = self.server()
        client = self.client()
        return DumpResult(
            artifacts=artifacts,
            databases=outcomes,
            argv=argvs,
            server_version=str(server),
            client_tool=Path(self.tool("mysqldump").path or "mysqldump").name,
            client_version=str(client.version),
            consistency=plan.consistency,
            pitr=pitr,
            restore_hints=hints,
            engine_variant=variant,
        )

    @contextlib.contextmanager
    def open_stream(self, artifact: PlannedArtifact, plan: SourcePlan) -> Iterator[StreamHandle]:
        charset = self._charset(artifact.object)
        session = SnapshotSession(self.conn(), artifact.object).__enter__()
        try:
            objects, tables = self._counts(session, artifact.object)
            coords: dict[str, Any] = {}
            gtid = self._gtid(session)
            if gtid:
                coords["gtid_executed"] = gtid
            argv = self._dump_argv(artifact.object, plan.consistency, None)
        except BaseException:
            session.close()
            raise
        self.log.debug("client exec", argv=argv)
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.conn().env()
            )
        except FileNotFoundError as e:
            session.close()
            raise SourceError(f"{argv[0]} not found", reason="tool_missing") from e
        assert proc.stdout is not None and proc.stderr is not None
        err_chunks: list[bytes] = []
        head = bytearray()
        tail = bytearray()

        def drain() -> None:
            with contextlib.suppress(OSError, ValueError):
                err_chunks.append(proc.stderr.read())  # type: ignore[union-attr]

        t = threading.Thread(target=drain, daemon=True)
        t.start()

        def on_chunk(chunk: bytes) -> None:
            if len(head) < HEADER_BYTES:
                head.extend(chunk[: HEADER_BYTES - len(head)])
            tail.extend(chunk[-TRAILER_BYTES:])
            del tail[:-TRAILER_BYTES]

        def finish() -> DumpResult:
            rc = proc.wait()
            t.join()
            session.close()
            err = b"".join(err_chunks).decode(errors="replace").strip()
            if rc != 0:
                raise SourceError(
                    f"mysqldump {artifact.object} exited {rc}: {err.splitlines()[-1] if err else ''}",
                    reason="mysqldump_failed",
                    exit_code=rc,
                    stderr=err[-1000:],
                )
            if self._expects_trailer() and DUMP_COMPLETED not in tail:
                self.log.error(
                    "mysqldump stream has no completion trailer",
                    reason="mysqldump_truncated",
                    database=artifact.object,
                    stderr=err[-500:],
                )
                raise SourceError(
                    f"mysqldump {artifact.object} exited 0 without its '-- Dump completed' line",
                    reason="mysqldump_truncated",
                )
            if err:
                self.log.warn(
                    "mysqldump warnings",
                    reason="mysqldump_warnings",
                    database=artifact.object,
                    stderr=err[-500:],
                )
            coords.update(self.parse_header(bytes(head)))
            server, variant = self.server()
            hints = self._hints()
            hints["databases"] = {artifact.object: charset}
            return DumpResult(
                artifacts=[],
                databases=[
                    DatabaseOutcome(
                        name=artifact.object, status="ok", tables=tables, objects=objects
                    )
                ],
                server_version=str(server),
                client_tool=Path(self.tool("mysqldump").path or "mysqldump").name,
                client_version=str(self.client().version),
                consistency=plan.consistency,
                pitr={artifact.object: coords},
                restore_hints=hints,
                engine_variant=variant,
            )

        def terminate() -> None:
            with contextlib.suppress(OSError):
                proc.kill()

        try:
            yield StreamHandle(
                reader=proc.stdout, finish=finish, argv=argv, terminate=terminate, on_chunk=on_chunk
            )
        finally:
            if proc.poll() is None:
                terminate()
                proc.wait()
            session.close()

    def verify_artifact(self, path: Path, artifact: ArtifactRecord) -> Verification | None:
        """No structural check exists for SQL text. Only executing it (level 3) verifies it."""
        return None

    # -- restore ---------------------------------------------------------------------------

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
        if manifest.dump_format == FMT_BINLOG:
            raise SourceError(
                "binlog snapshots restore with --at, on top of a logical base",
                reason="pitr_required",
            )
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
        if target.database:
            notes.append(
                "renamed restore: views, routines and triggers that qualify names with the original schema still point at it"
            )
        db_hints: dict[str, dict[str, str]] = manifest.restore_hints.get("databases", {})
        for name in wanted:
            art = by_object.get(name)
            if art is None:
                raise SourceError(
                    f"snapshot has no artifact for {name}", reason="database_not_in_snapshot"
                )
            dest = target.database or name
            cs = db_hints.get(name, {})
            create = f"CREATE DATABASE {quote_ident(dest)}"
            if cs.get("charset"):
                create += f" CHARACTER SET {cs['charset']}"
            if cs.get("collation"):
                create += f" COLLATE {cs['collation']}"
            load_argv = [
                conn.tool("mysql"),
                "--defaults-extra-file=<credential file>",
                "-D",
                dest,
                "<",
                str(artifacts_dir / art.path),
            ]
            commands += [["mysql", "-e", create], load_argv]
            if dry_run:
                continue
            exists = bool(
                conn.query(
                    "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = "
                    + quote_literal(dest)
                )
            )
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
                    "SELECT COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0) FROM information_schema.TABLES WHERE TABLE_SCHEMA = "
                    + quote_literal(dest)
                )
                tables = conn.scalar(
                    "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = "
                    + quote_literal(dest)
                )
                self.log.warn(
                    "dropping existing database",
                    reason="force_overwrite",
                    database=dest,
                    bytes=int(float(size)),
                    tables=int(tables),
                    host=conn.host,
                    port=conn.port,
                )
                notes.append(f"dropped existing {dest} ({tables} tables, {int(float(size))} bytes)")
                conn.query(f"DROP DATABASE {quote_ident(dest)}")
            conn.query(create)
            self.log.debug("client exec", argv=load_argv)
            proc = conn.load_file(dest, artifacts_dir / art.path)
            if proc.returncode != 0:
                err = proc.stderr.strip()
                self.log.error(
                    "mysql load failed",
                    reason="mysql_restore_failed",
                    database=dest,
                    stderr=err[-1000:],
                )
                raise SourceError(
                    f"mysql load into {dest} failed: {err.splitlines()[-1] if err else proc.returncode}",
                    reason="mysql_restore_failed",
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
        conn.query(f"DROP DATABASE IF EXISTS {quote_ident(name)}")
        self.log.info("scratch database dropped", database=name, host=conn.host, port=conn.port)

    def inventory(self, target: RestoreTarget, database: str) -> Inventory:
        conn = self._target_conn(target)
        objects = parse_objects(conn.query(objects_sql(database)))
        tables: dict[str, int] = {}
        for name, _engine in conn.query(tables_sql(database)):
            tables[name] = int(
                conn.scalar(f"SELECT COUNT(*) FROM {quote_ident(database)}.{quote_ident(name)}")
            )
        return Inventory(objects=objects, tables=tables)


def _binlog_num(name: str) -> int | None:
    m = re.fullmatch(r".+\.(\d{6,})", name)
    return int(m.group(1)) if m else None
