"""Talk to PostgreSQL through psql. Credentials travel in PGPASSFILE, never in argv."""

from __future__ import annotations

import contextlib
import os
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from gorde.core.credentials import CredentialDir
from gorde.core.errors import SourceError
from gorde.core.logging import Logger

END_MARKER = "__GORDE_END__"
META_TIMEOUT = 120


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _pgpass_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


@dataclass
class PgConn:
    """Connection parameters plus the environment that carries them to libpq clients."""

    host: str
    port: int
    user: str | None
    password: str | None
    maintenance_database: str
    sslmode: str | None
    connect_timeout: int
    bin_dir: Path | None
    credentials: CredentialDir
    log: Logger
    _env: dict[str, str] | None = field(default=None, repr=False)

    def tool(self, name: str) -> str:
        if self.bin_dir is not None:
            return str(self.bin_dir / name)
        return name

    def env(self) -> dict[str, str]:
        if self._env is None:
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("PGPASSWORD", "PGPASSFILE", "PGDATABASE", "PGSERVICE")
            }
            env["PGHOST"] = self.host
            env["PGPORT"] = str(self.port)
            if self.user:
                env["PGUSER"] = self.user
            if self.sslmode:
                env["PGSSLMODE"] = self.sslmode
            env["PGCONNECT_TIMEOUT"] = str(self.connect_timeout)
            if self.password is not None:
                line = ":".join(
                    _pgpass_escape(p) for p in ("*", "*", "*", self.user or "*", self.password)
                )
                env["PGPASSFILE"] = str(self.credentials.write("pgpass", line + "\n"))
            self._env = env
        return dict(self._env)

    def psql_argv(self, database: str, *extra: str) -> list[str]:
        return [
            self.tool("psql"),
            "-X",
            "-q",
            "-A",
            "-t",
            "-w",
            "-v",
            "ON_ERROR_STOP=1",
            "-F",
            "\t",
            "-d",
            database,
            *extra,
        ]

    def query(
        self, sql: str, *, database: str | None = None, timeout: float = META_TIMEOUT
    ) -> list[list[str]]:
        argv = self.psql_argv(database or self.maintenance_database, "-c", sql)
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, env=self.env(), timeout=timeout, check=False
            )
        except FileNotFoundError as e:
            raise SourceError(
                f"psql not found ({argv[0]})", reason="tool_missing", tool="psql"
            ) from e
        except subprocess.TimeoutExpired as e:
            raise SourceError(
                f"psql query timed out after {timeout}s", reason="pg_query_timeout"
            ) from e
        if proc.returncode != 0:
            err = proc.stderr.strip()
            reason = (
                "pg_connect_failed"
                if "connection" in err.lower() or "could not" in err.lower()
                else "pg_query_failed"
            )
            self.log.error(
                "psql failed", reason=reason, exit_code=proc.returncode, stderr=err[-1000:]
            )
            raise SourceError(
                f"psql failed: {err.splitlines()[-1] if err else proc.returncode}",
                reason=reason,
                stderr=err[-1000:],
            )
        return [line.split("\t") for line in proc.stdout.splitlines() if line != ""]

    def scalar(self, sql: str, *, database: str | None = None) -> str:
        rows = self.query(sql, database=database)
        if not rows or not rows[0]:
            raise SourceError(f"query returned no rows: {sql[:80]}", reason="pg_query_empty")
        return rows[0][0]

    def run_file(
        self, database: str, path: Path, *, stop_on_error: bool
    ) -> subprocess.CompletedProcess[str]:
        argv = [self.tool("psql"), "-X", "-q", "-w", "-d", database, "-f", str(path)]
        if stop_on_error:
            argv += ["-v", "ON_ERROR_STOP=1"]
        return subprocess.run(argv, capture_output=True, text=True, env=self.env(), check=False)


class SnapshotSession:
    """A psql session holding a REPEATABLE READ transaction with an exported snapshot.

    `pg_dump --snapshot=<name>` then dumps exactly what this session sees, and the row
    counts recorded in the manifest are consistent with the dump.
    """

    def __init__(self, conn: PgConn, database: str) -> None:
        self.conn = conn
        self.database = database
        self.snapshot: str | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._stderr: list[str] = []
        self._err_thread: threading.Thread | None = None

    def __enter__(self) -> SnapshotSession:
        argv = self.conn.psql_argv(self.database)
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=self.conn.env(),
                bufsize=1,
            )
        except FileNotFoundError as e:
            raise SourceError(
                f"psql not found ({argv[0]})", reason="tool_missing", tool="psql"
            ) from e
        assert self._proc.stderr is not None

        def drain(stream: object) -> None:
            with contextlib.suppress(OSError, ValueError):
                self._stderr.append(stream.read())  # type: ignore[attr-defined]

        self._err_thread = threading.Thread(target=drain, args=(self._proc.stderr,), daemon=True)
        self._err_thread.start()
        try:
            self.exec("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;")
            self.snapshot = self.exec("SELECT pg_export_snapshot();")[0]
        except Exception:
            self.close()
            raise
        return self

    def exec(self, sql: str) -> list[str]:
        assert (
            self._proc is not None
            and self._proc.stdin is not None
            and self._proc.stdout is not None
        )
        try:
            self._proc.stdin.write(sql.rstrip(";") + ";\n\\echo " + END_MARKER + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise self._failure(e) from e
        lines: list[str] = []
        while True:
            line = self._proc.stdout.readline()
            if line == "":
                raise self._failure(None)
            line = line.rstrip("\n")
            if line == END_MARKER:
                return lines
            lines.append(line)

    def _failure(self, cause: BaseException | None) -> SourceError:
        rc = self._proc.poll() if self._proc else None
        if self._proc and rc is None:
            with contextlib.suppress(OSError):
                self._proc.kill()
            self._proc.wait()
        if self._err_thread:
            self._err_thread.join(timeout=5)
        err = "".join(self._stderr).strip()
        self.conn.log.error(
            "snapshot session failed",
            reason="pg_session_failed",
            database=self.database,
            exit_code=rc,
            stderr=err[-1000:],
            error=str(cause) if cause else None,
        )
        return SourceError(
            f"psql session on {self.database} failed: {err.splitlines()[-1] if err else cause}",
            reason="pg_session_failed",
            database=self.database,
            stderr=err[-1000:],
        )

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None and proc.stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                proc.stdin.write("COMMIT;\n\\q\n")
                proc.stdin.flush()
                proc.stdin.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if self._err_thread:
            self._err_thread.join(timeout=5)

    def __exit__(self, *exc: object) -> None:
        self.close()


@contextlib.contextmanager
def snapshot_session(conn: PgConn, database: str) -> Iterator[SnapshotSession]:
    with SnapshotSession(conn, database) as s:
        yield s


RELKIND = {
    "r": "table",
    "p": "partitioned_table",
    "v": "view",
    "m": "materialized_view",
    "i": "index",
    "I": "partitioned_index",
    "S": "sequence",
    "f": "foreign_table",
    "c": "composite_type",
    "t": "toast_table",
}

USER_SCHEMAS = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%'"

OBJECTS_SQL = f"""
SELECT c.relkind::text, count(*)::text
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE {USER_SCHEMAS} AND c.relkind <> 't'
GROUP BY 1
UNION ALL
SELECT 'function', count(*)::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE {USER_SCHEMAS}
UNION ALL
SELECT 'schema', count(*)::text FROM pg_namespace n WHERE {USER_SCHEMAS}
ORDER BY 1
"""

ROWCOUNT_SQL = f"""
SELECT n.nspname || '.' || c.relname,
       (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', n.nspname, c.relname), false, true, '')))[1]::text
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE {USER_SCHEMAS} AND c.relkind IN ('r', 'p')
ORDER BY 1
"""


def parse_objects(rows: list[list[str]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for kind, count in rows:
        out[RELKIND.get(kind, kind)] = int(count)
    return out


def parse_rowcounts(rows: list[list[str]]) -> dict[str, int]:
    return {name: int(count) for name, count in rows}
