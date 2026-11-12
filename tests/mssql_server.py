"""Start SQL Server for integration tests.

macOS/Linux: a container (Apple `container` or Docker) with a host directory bind-mounted at
/gorde-staging, which is the server's view of gorde's staging root.
Windows: SQL Server LocalDB (`sqllocaldb`), where gorde and the server share the filesystem.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

IMAGE = os.environ.get("GORDE_TEST_MSSQL_IMAGE", "mcr.microsoft.com/mssql/server:2022-latest")
SA_PASSWORD = "Gorde!Passw0rd"
SERVER_STAGING = "/gorde-staging"


def container_cli() -> list[str] | None:
    if os.environ.get("GORDE_TEST_MSSQL_DISABLE"):
        return None
    for cli in ("docker", "container"):
        path = shutil.which(cli)
        if not path:
            continue
        probe = ["info"] if cli == "docker" else ["system", "status"]
        if subprocess.run([path, *probe], capture_output=True, check=False).returncode == 0:
            return [path]
    return None


def localdb_available() -> bool:
    return (
        sys.platform == "win32"
        and shutil.which("sqllocaldb") is not None
        and shutil.which("sqlcmd") is not None
    )


def available() -> bool:
    return shutil.which("sqlcmd") is not None and (
        container_cli() is not None or localdb_available()
    )


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class MsServer:
    host: str
    port: int | None
    user: str | None
    password: str | None
    integrated: bool
    staging_root: Path
    """gorde's view of the shared staging root."""
    server_staging: str
    """the server's view of the same directory."""
    separator: str
    _stop: list[str] = field(default_factory=list)
    name: str = ""

    @property
    def server(self) -> str:
        return f"{self.host},{self.port}" if self.port else self.host

    def sql(self, statements: str, database: str = "master", *, headers: bool = False) -> str:
        argv = [
            "sqlcmd",
            "-S",
            self.server,
            "-d",
            database,
            "-b",
            "-r1",
            "-W",
            "-s",
            "\t",
            "-l",
            "30",
            "-C",
            "-Q",
            # CREATE SCHEMA/VIEW/PROCEDURE/FUNCTION must be first in their batch
            statements
            if statements.strip().upper().startswith("CREATE ")
            else "SET NOCOUNT ON; " + statements,
        ]
        if not headers:
            argv += ["-h", "-1"]
        env = dict(os.environ)
        if self.integrated:
            argv.append("-E")
        else:
            argv += ["-U", self.user or "sa"]
            env["SQLCMDPASSWORD"] = self.password or ""
        proc = subprocess.run(argv, capture_output=True, text=True, env=env, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"sqlcmd failed: {proc.stderr or proc.stdout}")
        return proc.stdout.strip()

    def alive(self) -> bool:
        try:
            self.sql("SELECT 1")
        except RuntimeError:
            return False
        return True

    def server_path(self, local: Path) -> str:
        rel = local.resolve().relative_to(self.staging_root.resolve())
        if self.separator == "\\":
            return str(Path(self.server_staging).joinpath(*rel.parts))
        return self.server_staging.rstrip("/") + "/" + "/".join(rel.parts)

    def stop(self) -> None:
        if self.integrated:
            # LocalDB: deleting the instance leaves database files behind in the user profile,
            # and the next instance's default data path is the same directory; drop first
            try:
                names = self.sql(
                    "SELECT name FROM sys.databases WHERE database_id > 4"
                ).splitlines()
                for name in names:
                    self.sql(
                        f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [{name}]"
                    )
            except RuntimeError:
                pass
            subprocess.run(
                ["sqllocaldb", "stop", self.name, "-k"], capture_output=True, check=False
            )
        if self._stop:
            subprocess.run(self._stop, capture_output=True, check=False)


def start(staging_root: Path) -> MsServer:
    staging_root.mkdir(parents=True, exist_ok=True)
    os.chmod(staging_root, 0o777)  # the container user must write here
    if localdb_available():
        return _start_localdb(staging_root)
    cli = container_cli()
    if cli is None:
        raise RuntimeError("no container runtime for SQL Server")
    name = f"gorde-mssql-{uuid.uuid4().hex[:8]}"
    port = free_port()
    argv = [*cli, "run", "--detach", "--name", name]
    if cli[0].endswith("container"):
        argv += ["--arch", "amd64", "-m", "2048M"]
    else:
        argv += ["--platform", "linux/amd64"]
    argv += [
        "-p",
        f"{port}:1433",
        "-v",
        f"{staging_root}:{SERVER_STAGING}",
        "-e",
        "ACCEPT_EULA=Y",
        "-e",
        f"MSSQL_SA_PASSWORD={SA_PASSWORD}",
        "-e",
        "MSSQL_PID=Developer",
        IMAGE,
    ]
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"container start failed: {proc.stderr}")
    server = MsServer(
        host="127.0.0.1",
        port=port,
        user="sa",
        password=SA_PASSWORD,
        integrated=False,
        staging_root=staging_root,
        server_staging=SERVER_STAGING,
        separator="/",
        name=name,
    )
    server._stop = (
        [*cli, "rm", "-f", name] if cli[0].endswith("docker") else [*cli, "delete", "-f", name]
    )
    deadline = time.time() + 240
    while time.time() < deadline:
        try:
            server.sql("SELECT 1")
            return server
        except RuntimeError:
            time.sleep(2)
    logs = subprocess.run([*cli, "logs", name], capture_output=True, text=True, check=False).stdout[
        -3000:
    ]
    server.stop()
    raise RuntimeError(f"SQL Server did not become ready: {logs}")


def _start_localdb(staging_root: Path) -> MsServer:
    name = f"gorde{uuid.uuid4().hex[:8]}"
    # LocalDB's sqlservr.exe does not necessarily share the test process's identity (on GitHub
    # runners it is denied both the profile temp and RUNNER_TEMP): grant Everyone on the staging
    # tree, which is what an operator does for the SQL Server service account in production
    subprocess.run(
        ["icacls", str(staging_root), "/grant", "*S-1-1-0:(OI)(CI)F", "/T", "/Q"],
        check=False,
        capture_output=True,
    )
    subprocess.run(["sqllocaldb", "create", name, "-s"], check=True, capture_output=True)
    server = MsServer(
        host=f"(localdb)\\{name}",
        port=None,
        user=None,
        password=None,
        integrated=True,
        staging_root=staging_root,
        server_staging=str(staging_root),
        separator="\\",
        name=name,
    )
    server._stop = ["sqllocaldb", "delete", name]
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            server.sql("SELECT 1")
            return server
        except RuntimeError:
            time.sleep(2)
    subprocess.run(["sqllocaldb", "stop", name, "-k"], capture_output=True, check=False)
    server.stop()
    raise RuntimeError("LocalDB did not become ready")


def seed(server: MsServer) -> None:
    server.sql(
        "CREATE DATABASE shop; CREATE DATABASE hr; ALTER DATABASE shop SET RECOVERY FULL; ALTER DATABASE hr SET RECOVERY SIMPLE;"
    )
    server.sql("CREATE SCHEMA sales;", database="shop")
    server.sql(
        """
        CREATE TABLE sales.products (id INT IDENTITY PRIMARY KEY, name NVARCHAR(100) NOT NULL, price DECIMAL(10,2), data VARBINARY(64));
        CREATE TABLE sales.orders (id INT IDENTITY PRIMARY KEY, product_id INT NOT NULL REFERENCES sales.products(id), qty INT NOT NULL, note NVARCHAR(200));
        CREATE INDEX ix_orders_product ON sales.orders(product_id);
        CREATE TABLE dbo.audit (id INT IDENTITY PRIMARY KEY, what NVARCHAR(50), at DATETIME2 DEFAULT SYSUTCDATETIME());
        INSERT INTO sales.products (name, price, data) SELECT CONCAT('product-', n), n * 1.5, 0xDEADBEEF FROM (VALUES (1),(2),(3),(4),(5),(6),(7),(8),(9),(10)) v(n);
        INSERT INTO sales.orders (product_id, qty, note) SELECT p.id, p.id * 2, REPLICATE('x', 50) FROM sales.products p CROSS JOIN sales.products q;
        INSERT INTO dbo.audit (what) VALUES ('seeded');
        """,
        database="shop",
    )
    for stmt in (
        "CREATE VIEW sales.big_orders AS SELECT * FROM sales.orders WHERE qty > 5;",
        "CREATE PROCEDURE sales.order_count AS SELECT COUNT(*) FROM sales.orders;",
        "CREATE FUNCTION dbo.double_it(@x INT) RETURNS INT AS BEGIN RETURN @x * 2 END;",
    ):
        server.sql(stmt, database="shop")
    server.sql(
        "CREATE TABLE people (id INT PRIMARY KEY, name NVARCHAR(50)); INSERT INTO people VALUES (1, 'a'), (2, 'b'), (3, 'c');",
        database="hr",
    )
