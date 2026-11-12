"""Talk to SQL Server through sqlcmd. The password travels in SQLCMDPASSWORD, never argv."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from gorde.core.errors import SourceError
from gorde.core.logging import Logger

META_TIMEOUT = 300
SEP = "\t"


def quote_ident(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def quote_literal(value: str) -> str:
    return "N'" + value.replace("'", "''") + "'"


@dataclass
class SqlConn:
    host: str
    port: int | None
    user: str | None
    password: str | None
    integrated_auth: bool
    trust_server_certificate: bool
    encrypt: str | None
    login_timeout: int
    bin_dir: Path | None
    log: Logger

    def tool(self) -> str:
        return str(self.bin_dir / "sqlcmd") if self.bin_dir is not None else "sqlcmd"

    @property
    def server(self) -> str:
        return f"{self.host},{self.port}" if self.port else self.host

    def env(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SQLCMDPASSWORD", "SQLCMDUSER", "SQLCMDSERVER", "SQLCMDDBNAME")
        }
        if self.password is not None and not self.integrated_auth:
            env["SQLCMDPASSWORD"] = self.password
        return env

    def argv(self, database: str, *, headers: bool) -> list[str]:
        # no -X: go-sqlcmd drops into interactive mode with it and fails without a TTY
        argv = [
            self.tool(),
            "-S",
            self.server,
            "-d",
            database,
            "-b",
            "-r1",
            "-W",
            "-s",
            SEP,
            "-l",
            str(self.login_timeout),
        ]
        if not headers:
            argv += ["-h", "-1"]
        if self.integrated_auth:
            argv.append("-E")
        elif self.user:
            argv += ["-U", self.user]
        if self.trust_server_certificate:
            argv.append("-C")
        if self.encrypt:
            argv += ["-N", self.encrypt]
        return argv

    def run(
        self,
        sql: str,
        *,
        database: str = "master",
        headers: bool = False,
        timeout: float | None = META_TIMEOUT,
    ) -> tuple[str, str]:
        argv = [*self.argv(database, headers=headers), "-Q", "SET NOCOUNT ON; " + sql]
        self.log.debug("sqlcmd exec", database=database, sql=sql[:300])
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, env=self.env(), timeout=timeout, check=False
            )
        except FileNotFoundError as e:
            raise SourceError(
                f"sqlcmd not found ({argv[0]})", reason="tool_missing", tool="sqlcmd"
            ) from e
        except subprocess.TimeoutExpired as e:
            raise SourceError(
                f"sqlcmd timed out after {timeout}s", reason="mssql_query_timeout"
            ) from e
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip()
            low = err.lower()
            if (
                "login failed" in low
                or "could not open a connection" in low
                or "unable to connect" in low
                or "network-related" in low
                or "connection refused" in low
            ):
                reason = "mssql_connect_failed"
            else:
                reason = "mssql_query_failed"
            self.log.error(
                "sqlcmd failed",
                reason=reason,
                exit_code=proc.returncode,
                stderr=err[-1500:],
                database=database,
            )
            raise SourceError(
                f"sqlcmd failed: {err.splitlines()[-1] if err else proc.returncode}",
                reason=reason,
                stderr=err[-1500:],
            )
        return proc.stdout, proc.stderr

    def query(
        self, sql: str, *, database: str = "master", timeout: float | None = META_TIMEOUT
    ) -> list[list[str]]:
        out, _ = self.run(sql, database=database, headers=False, timeout=timeout)
        return [line.split(SEP) for line in out.splitlines() if line.strip() != ""]

    def scalar(self, sql: str, *, database: str = "master") -> str:
        rows = self.query(sql, database=database)
        if not rows or not rows[0]:
            raise SourceError(f"query returned no rows: {sql[:80]}", reason="mssql_query_empty")
        return rows[0][0]

    def query_dicts(self, sql: str, *, database: str = "master") -> list[dict[str, str]]:
        """For result sets whose columns vary by server version (RESTORE HEADERONLY)."""
        out, _ = self.run(sql, database=database, headers=True)
        lines = [ln for ln in out.splitlines() if ln.strip() != ""]
        if len(lines) < 2:
            return []
        names = lines[0].split(SEP)
        rows: list[dict[str, str]] = []
        for line in lines[2:]:
            values = line.split(SEP)
            rows.append(dict(zip(names, values, strict=False)))
        return rows


def join_server_path(base: str, *parts: str, separator: str) -> str:
    if separator == "\\":
        return str(PureWindowsPath(base).joinpath(*parts))
    return base.rstrip("/") + "/" + "/".join(parts)
