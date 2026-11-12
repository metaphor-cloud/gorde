"""Talk to MySQL/MariaDB through the `mysql` client with a 0600 --defaults-extra-file.

`MYSQL_PWD` is deprecated and readable through /proc; argv is readable through ps. The
password only ever exists in the credential file.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

from gorde.core.credentials import CredentialDir
from gorde.core.errors import SourceError
from gorde.core.logging import Logger
from gorde.core.versions import Version

END_MARKER = "__GORDE_END__"
META_TIMEOUT = 120
SYSTEM_SCHEMAS = ("mysql", "information_schema", "performance_schema", "sys")
NON_TRANSACTIONAL = {
    "MyISAM",
    "Aria",
    "MEMORY",
    "CSV",
    "ARCHIVE",
    "MRG_MYISAM",
    "BLACKHOLE",
    "FEDERATED",
}

_MARIADB_RE = re.compile(r"(\d+\.\d+\.\d+)-MariaDB", re.I)
_MYSQL_CLIENT_RE = re.compile(r"Ver\s+(\d+\.\d+(?:\.\d+)?)")
_DISTRIB_RE = re.compile(r"Distrib\s+(\d+\.\d+\.\d+)")


@dataclass(frozen=True)
class ClientInfo:
    version: Version
    variant: str  # mysql | mariadb


def parse_client_version(text: str) -> ClientInfo:
    """`mysqldump --version` differs by vendor:

    MySQL:   `mysqldump  Ver 8.0.36 for Linux on x86_64 (MySQL Community Server - GPL)`
    MariaDB: `mysqldump  Ver 10.19 Distrib 10.11.6-MariaDB, for osx10.19 (arm64)` or
             `mariadb-dump from 11.8.2-MariaDB, client 10.19 for ...`
    """
    m = _MARIADB_RE.search(text)
    if m:
        return ClientInfo(Version.parse(m.group(1)), "mariadb")
    m = _DISTRIB_RE.search(text)
    if m:
        return ClientInfo(Version.parse(m.group(1)), "mysql")
    m = _MYSQL_CLIENT_RE.search(text)
    if m:
        return ClientInfo(Version.parse(m.group(1)), "mysql")
    return ClientInfo(Version.parse(text), "mysql")


def parse_server_version(text: str) -> tuple[Version, str]:
    """`SELECT VERSION()`: `8.0.36`, `26.7.0`, `11.8.2-MariaDB-log`."""
    variant = "mariadb" if "mariadb" in text.lower() else "mysql"
    return Version.parse(text), variant


def quote_ident(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def quote_literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


@dataclass
class MyConn:
    host: str
    port: int
    user: str | None
    password: str | None
    connect_timeout: int
    ssl_mode: str | None
    bin_dir: Path | None
    credentials: CredentialDir
    log: Logger
    tool_names: dict[str, str] = field(default_factory=dict)
    """Resolved binary name per kind, e.g. {"mysql": "mariadb", "mysqldump": "mariadb-dump"}."""
    cnf_name: str = "my.cnf"
    _defaults: Path | None = field(default=None, repr=False)

    def tool(self, kind: str) -> str:
        name = self.tool_names.get(kind, kind)
        return str(self.bin_dir / name) if self.bin_dir is not None else name

    def render_cnf(self) -> str:
        # [client] is read by every client, so only universal options go there;
        # connect-timeout is mysql-only and would make mysqldump abort.
        lines = ["[client]", f"host={self.host}", f"port={self.port}", "protocol=tcp"]
        if self.user:
            lines.append(f"user={self.user}")
        if self.password is not None:
            lines.append("password=" + _quote_option(self.password))
        if self.ssl_mode:
            lines.append(f"ssl-mode={self.ssl_mode}")
        lines += ["", "[mysql]", f"connect-timeout={self.connect_timeout}"]
        return "\n".join(lines) + "\n"

    def defaults_file(self) -> Path:
        """A 0600 `--defaults-extra-file` holding the connection and the password."""
        if self._defaults is None:
            self._defaults = self.credentials.write(self.cnf_name, self.render_cnf())
        return self._defaults

    def env(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("MYSQL_PWD", "MYSQL_HOST", "MYSQL_TCP_PORT", "MYSQL_UNIX_PORT")
        }
        return env

    def base_argv(self, tool: str) -> list[str]:
        # --defaults-extra-file must be the first argument
        return [self.tool(tool), f"--defaults-extra-file={self.defaults_file()}"]

    def query(
        self, sql: str, *, database: str | None = None, timeout: float = META_TIMEOUT
    ) -> list[list[str]]:
        argv = [*self.base_argv("mysql"), "-N", "-B", "--raw"]
        if database:
            argv += ["-D", database]
        argv += ["-e", sql]
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, env=self.env(), timeout=timeout, check=False
            )
        except FileNotFoundError as e:
            raise SourceError(
                f"mysql client not found ({argv[0]})", reason="tool_missing", tool="mysql"
            ) from e
        except subprocess.TimeoutExpired as e:
            raise SourceError(
                f"mysql query timed out after {timeout}s", reason="mysql_query_timeout"
            ) from e
        if proc.returncode != 0:
            err = proc.stderr.strip()
            reason = (
                "mysql_connect_failed"
                if "ERROR 2" in err or "Can't connect" in err or "Access denied" in err
                else "mysql_query_failed"
            )
            self.log.error(
                "mysql client failed", reason=reason, exit_code=proc.returncode, stderr=err[-1000:]
            )
            raise SourceError(
                f"mysql failed: {err.splitlines()[-1] if err else proc.returncode}",
                reason=reason,
                stderr=err[-1000:],
            )
        return [line.split("\t") for line in proc.stdout.splitlines() if line != ""]

    def scalar(self, sql: str, *, database: str | None = None) -> str:
        rows = self.query(sql, database=database)
        if not rows or not rows[0]:
            raise SourceError(f"query returned no rows: {sql[:80]}", reason="mysql_query_empty")
        return rows[0][0]

    def load_file(self, database: str, path: Path) -> subprocess.CompletedProcess[str]:
        argv = [*self.base_argv("mysql"), "-D", database]
        with path.open("rb") as fh:
            return subprocess.run(
                argv, stdin=fh, capture_output=True, text=True, env=self.env(), check=False
            )


def _quote_option(value: str) -> str:
    # my.cnf values may be double-quoted; escape backslash and double quote
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class SnapshotSession:
    """A `mysql` session holding `START TRANSACTION WITH CONSISTENT SNAPSHOT` for row counts.

    mysqldump takes its own snapshot; this one is opened immediately before it so the counts
    are consistent with each other and, absent concurrent writes, with the dump.
    """

    def __init__(self, conn: MyConn, database: str) -> None:
        self.conn = conn
        self.database = database
        self._proc: subprocess.Popen[str] | None = None
        self._stderr: list[str] = []
        self._thread: threading.Thread | None = None

    def __enter__(self) -> SnapshotSession:
        argv = [
            *self.conn.base_argv("mysql"),
            "-N",
            "-B",
            "--raw",
            "--unbuffered",
            "-D",
            self.database,
        ]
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
                f"mysql client not found ({argv[0]})", reason="tool_missing", tool="mysql"
            ) from e
        assert self._proc.stderr is not None

        def drain(stream: object) -> None:
            with contextlib.suppress(OSError, ValueError):
                self._stderr.append(stream.read())  # type: ignore[attr-defined]

        self._thread = threading.Thread(target=drain, args=(self._proc.stderr,), daemon=True)
        self._thread.start()
        try:
            self.exec("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            self.exec("START TRANSACTION WITH CONSISTENT SNAPSHOT")
        except Exception:
            self.close()
            raise
        return self

    def exec(self, sql: str) -> list[list[str]]:
        assert (
            self._proc is not None
            and self._proc.stdin is not None
            and self._proc.stdout is not None
        )
        try:
            self._proc.stdin.write(sql.rstrip(";") + ";\nSELECT '" + END_MARKER + "';\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise self._failure(e) from e
        rows: list[list[str]] = []
        while True:
            line = self._proc.stdout.readline()
            if line == "":
                raise self._failure(None)
            line = line.rstrip("\n")
            if line == END_MARKER:
                return rows
            rows.append(line.split("\t"))

    def _failure(self, cause: BaseException | None) -> SourceError:
        rc = self._proc.poll() if self._proc else None
        if self._proc and rc is None:
            with contextlib.suppress(OSError):
                self._proc.kill()
            self._proc.wait()
        if self._thread:
            self._thread.join(timeout=5)
        err = "".join(self._stderr).strip()
        self.conn.log.error(
            "mysql session failed",
            reason="mysql_session_failed",
            database=self.database,
            exit_code=rc,
            stderr=err[-1000:],
            error=str(cause) if cause else None,
        )
        return SourceError(
            f"mysql session on {self.database} failed: {err.splitlines()[-1] if err else cause}",
            reason="mysql_session_failed",
            database=self.database,
            stderr=err[-1000:],
        )

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None and proc.stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                proc.stdin.write("COMMIT;\n")
                proc.stdin.flush()
                proc.stdin.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if self._thread:
            self._thread.join(timeout=5)

    def __exit__(self, *exc: object) -> None:
        self.close()


def objects_sql(database: str) -> str:
    d = quote_literal(database)
    return f"""
SELECT 'table', COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = {d} AND TABLE_TYPE = 'BASE TABLE'
UNION ALL SELECT 'view', COUNT(*) FROM information_schema.VIEWS WHERE TABLE_SCHEMA = {d}
UNION ALL SELECT 'procedure', COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = {d} AND ROUTINE_TYPE = 'PROCEDURE'
UNION ALL SELECT 'function', COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = {d} AND ROUTINE_TYPE = 'FUNCTION'
UNION ALL SELECT 'trigger', COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = {d}
UNION ALL SELECT 'event', COUNT(*) FROM information_schema.EVENTS WHERE EVENT_SCHEMA = {d}
UNION ALL SELECT 'index', COUNT(*) FROM (SELECT DISTINCT TABLE_NAME, INDEX_NAME FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = {d}) i
"""


def tables_sql(database: str) -> str:
    return (
        "SELECT TABLE_NAME, ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA = "
        + quote_literal(database)
        + " AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME"
    )


def parse_objects(rows: list[list[str]]) -> dict[str, int]:
    return {kind: int(count) for kind, count in rows if int(count) or kind in ("table", "view")}
