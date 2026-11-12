"""Start a real PostgreSQL server in a temp dir for integration tests. No Docker needed."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

CANDIDATE_BIN_DIRS = [
    os.environ.get("GORDE_TEST_PG_BIN", ""),
    "/opt/homebrew/opt/postgresql@17/bin",
    "/opt/homebrew/opt/postgresql@16/bin",
    "/usr/lib/postgresql/17/bin",
    "/usr/lib/postgresql/16/bin",
    "/usr/pgsql-17/bin",
]


def find_pg_bin() -> Path | None:
    for d in CANDIDATE_BIN_DIRS:
        if d and (Path(d) / "initdb").exists() and (Path(d) / "postgres").exists():
            return Path(d)
    initdb = shutil.which("initdb")
    if initdb and (Path(initdb).parent / "postgres").exists():
        return Path(initdb).parent
    return None


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class PgServer:
    bin_dir: Path
    datadir: Path
    port: int
    user: str
    password: str

    @property
    def host(self) -> str:
        return "127.0.0.1"

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            PGHOST=self.host, PGPORT=str(self.port), PGUSER=self.user, PGPASSWORD=self.password
        )
        env.pop("PGPASSFILE", None)
        return env

    def psql(self, sql: str, database: str = "postgres") -> str:
        proc = subprocess.run(
            [
                str(self.bin_dir / "psql"),
                "-X",
                "-A",
                "-t",
                "-q",
                "-v",
                "ON_ERROR_STOP=1",
                "-d",
                database,
                "-c",
                sql,
            ],
            capture_output=True,
            text=True,
            env=self.env(),
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"psql failed: {proc.stderr}")
        return proc.stdout.strip()

    def stop(self) -> None:
        subprocess.run(
            [str(self.bin_dir / "pg_ctl"), "-D", str(self.datadir), "-m", "immediate", "stop"],
            capture_output=True,
            check=False,
        )


def start_pg(
    root: Path, *, user: str = "gorde", password: str = "gorde-pw", extra_opts: str = ""
) -> PgServer:
    bin_dir = find_pg_bin()
    if bin_dir is None:
        raise RuntimeError("no PostgreSQL server binaries found")
    root.mkdir(parents=True, exist_ok=True)
    datadir = root / "pgdata"
    pwfile = root / "pw"
    pwfile.write_text(password, encoding="utf-8")
    subprocess.run(
        [
            str(bin_dir / "initdb"),
            "-D",
            str(datadir),
            "-U",
            user,
            "--auth=scram-sha-256",
            f"--pwfile={pwfile}",
            "-E",
            "UTF8",
            "--no-locale",
        ],
        check=True,
        capture_output=True,
    )
    port = free_port()
    logfile = root / "pg.log"
    # unix sockets are disabled: tmp paths exceed the 104-byte socket path limit on macOS
    proc = subprocess.run(
        [
            str(bin_dir / "pg_ctl"),
            "-D",
            str(datadir),
            "-l",
            str(logfile),
            "-o",
            f"-p {port} -c unix_socket_directories='' -c listen_addresses=127.0.0.1 -c fsync=off "
            f"-c synchronous_commit=off -c full_page_writes=off {extra_opts}",
            "-w",
            "start",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        log = logfile.read_text(encoding="utf-8")[-3000:] if logfile.exists() else ""
        raise RuntimeError(f"pg_ctl start failed: {proc.stdout}{proc.stderr}\n{log}")
    server = PgServer(bin_dir=bin_dir, datadir=datadir, port=port, user=user, password=password)
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            server.psql("SELECT 1")
            return server
        except RuntimeError:
            time.sleep(0.2)
    server.stop()
    raise RuntimeError(
        f"postgres did not become ready: {logfile.read_text(encoding='utf-8')[-2000:]}"
    )


def seed(server: PgServer) -> None:
    """Two databases, a role, a schema, tables with rows, a view, a sequence, a function."""
    server.psql("CREATE ROLE app_owner LOGIN PASSWORD 'app-pw'")
    server.psql("CREATE ROLE readonly NOLOGIN")
    server.psql("CREATE DATABASE appdb OWNER app_owner")
    server.psql("CREATE DATABASE otherdb")
    server.psql(
        """
        CREATE SCHEMA inventory AUTHORIZATION app_owner;
        CREATE TABLE inventory.items (id serial PRIMARY KEY, name text NOT NULL, qty int NOT NULL DEFAULT 0);
        CREATE TABLE public.customers (id bigserial PRIMARY KEY, email text UNIQUE, created timestamptz DEFAULT now());
        INSERT INTO inventory.items (name, qty) SELECT 'item-' || g, g * 3 FROM generate_series(1, 1000) g;
        INSERT INTO public.customers (email) SELECT 'user' || g || '@example.com' FROM generate_series(1, 250) g;
        CREATE VIEW public.low_stock AS SELECT * FROM inventory.items WHERE qty < 30;
        CREATE INDEX items_name_idx ON inventory.items (name);
        CREATE FUNCTION public.item_count() RETURNS bigint LANGUAGE sql AS $$ SELECT count(*) FROM inventory.items $$;
        ALTER TABLE inventory.items OWNER TO app_owner;
        GRANT SELECT ON ALL TABLES IN SCHEMA public TO readonly;
        """,
        database="appdb",
    )
    server.psql(
        """
        CREATE TABLE notes (id int PRIMARY KEY, body text);
        INSERT INTO notes SELECT g, repeat('x', 100) FROM generate_series(1, 5000) g;
        """,
        database="otherdb",
    )
