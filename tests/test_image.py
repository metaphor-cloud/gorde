"""The released image end to end: its own clients against Aurora-like MySQL 8.0 and PostgreSQL 15.

Every other suite uses the host's clients. This one runs `GORDE_TEST_IMAGE` the way
deploy/aws/gorde-ephemeral.sh does (TMPDIR and the restic cache on a mounted work dir, staging and
locks left at their defaults) against MySQL 8.0 and PostgreSQL 15 server containers, with the
source settings of an Aurora deployment. Servers are reached by container IP, which works
on Docker's bridge and on Apple `container`'s network alike.
"""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from gorde.core.provision import container_cli

IMAGE = os.environ.get("GORDE_TEST_IMAGE")
# amd64 | arm64, for an image not built for the host (Apple `container` will not pick one itself)
IMAGE_ARCH = os.environ.get("GORDE_TEST_IMAGE_ARCH")
CLI = container_cli("auto") if IMAGE else None

pytestmark = [
    pytest.mark.image,
    pytest.mark.skipif(IMAGE is None, reason="GORDE_TEST_IMAGE not set"),
    pytest.mark.skipif(IMAGE is not None and CLI is None, reason="no container runtime"),
]

RESTIC_PASSWORD = "image-test-restic"  # throwaway local repository
SERVER_PASSWORD = "Image-Test-pw1"  # throwaway server containers


def _apple() -> bool:
    return CLI is not None and CLI[0].endswith("container")


def _cli(*args: str, check: bool = True, timeout: float = 600) -> subprocess.CompletedProcess[str]:
    assert CLI is not None
    proc = subprocess.run(
        [*CLI, *args], capture_output=True, text=True, check=False, timeout=timeout
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"{' '.join(args[:3])} failed: {proc.stderr[-2000:]}")
    return proc


def _find_ipv4(node: Any) -> str | None:
    """Docker: NetworkSettings.IPAddress. Apple container: status.networks[].ipv4Address (CIDR)."""
    if isinstance(node, dict):
        for key in ("IPAddress", "ipv4Address"):
            value = node.get(key)
            if isinstance(value, str) and value:
                return value.split("/")[0]
        children: list[Any] = list(node.values())
    elif isinstance(node, list):
        children = node
    else:
        return None
    for child in children:
        found = _find_ipv4(child)
        if found:
            return found
    return None


@dataclass
class Server:
    name: str
    engine: str
    ip: str = ""

    def exec(self, *argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return _cli("exec", self.name, *argv, check=check)

    def sql(self, statement: str, *, database: str | None = None, user: str | None = None) -> str:
        if self.engine == "mysql":
            argv = [
                "mysql",
                "-h127.0.0.1",
                f"-u{user or 'root'}",
                f"-p{SERVER_PASSWORD}",
                "-N",
                "-B",
            ]
            argv += [database] if database else []
            return self.exec(*argv, "-e", statement).stdout
        argv = ["psql", "-h", "127.0.0.1", "-U", user or "postgres", "-v", "ON_ERROR_STOP=1", "-At"]
        argv += ["-d", database or "postgres"]
        return self.exec("env", f"PGPASSWORD={SERVER_PASSWORD}", *argv, "-c", statement).stdout


@dataclass
class Containers:
    started: list[str] = field(default_factory=list)

    def server(self, engine: str, image: str) -> Server:
        name = f"gorde-image-test-{engine}-{uuid.uuid4().hex[:8]}"
        env = (
            ["-e", f"MYSQL_ROOT_PASSWORD={SERVER_PASSWORD}"]
            if engine == "mysql"
            else ["-e", f"POSTGRES_PASSWORD={SERVER_PASSWORD}"]
        )
        self.started.append(name)
        _cli("run", "--detach", "--name", name, *env, image)
        server = Server(name, engine)

        # both images run a socket-only init server first; TCP answers only once the real one is up
        def probe() -> bool:
            if engine == "mysql":
                argv = ["mysql", "-h127.0.0.1", "-uroot", f"-p{SERVER_PASSWORD}", "-e", "SELECT 1"]
            else:
                argv = ["pg_isready", "-h", "127.0.0.1"]
            return server.exec(*argv, check=False).returncode == 0

        _wait(probe, what=name)
        server.ip = _find_ipv4(json.loads(_cli("inspect", name).stdout)) or ""
        assert server.ip, f"no IP for {name}"
        return server

    def teardown(self) -> None:
        for name in self.started:
            if _apple():
                _cli("stop", name, check=False)
                _cli("delete", name, check=False)
            else:
                _cli("rm", "-f", name, check=False)


def _wait(check: Callable[[], bool], *, what: str, timeout: float = 240) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return
        time.sleep(2)
    raise AssertionError(f"{what} not ready within {timeout:.0f}s")


@pytest.fixture
def containers() -> Iterator[Containers]:
    c = Containers()
    try:
        yield c
    finally:
        c.teardown()


@dataclass
class ImageGorde:
    """`gorde` from the image, mounted and configured the way the EC2 runner does it."""

    home: Path
    env: dict[str, str]

    def __call__(self, *args: str, expect: int = 0) -> Any:
        assert IMAGE is not None
        argv = ["run", "--rm"]
        if IMAGE_ARCH:
            argv += ["--arch", IMAGE_ARCH] if _apple() else ["--platform", f"linux/{IMAGE_ARCH}"]
        for key, value in {
            **self.env,
            "RESTIC_PASSWORD": RESTIC_PASSWORD,
            "GORDE_CONFIG": "/etc/gorde/gorde.yaml",
            "TMPDIR": "/work",
            "XDG_CACHE_HOME": "/work/cache",
        }.items():
            argv += ["-e", f"{key}={value}"]
        argv += ["-v", f"{self.home / 'etc'}:/etc/gorde", "-v", f"{self.home / 'work'}:/work"]
        argv += ["-v", f"{self.home / 'repo'}:/repo"]
        proc = _cli(*argv, IMAGE, "--log-format", "json", "--json", *args, check=False)
        assert proc.returncode == expect, (
            f"gorde {' '.join(args)} exited {proc.returncode}, expected {expect}\n"
            f"stdout: {proc.stdout[-3000:]}\nstderr: {proc.stderr[-3000:]}"
        )
        return json.loads(proc.stdout) if proc.stdout.strip() else None


def image_gorde(tmp_path: Path, config: str, env: dict[str, str]) -> ImageGorde:
    home = tmp_path / "image-home"
    for sub in ("etc", "work", "repo"):
        (home / sub).mkdir(parents=True)
        # the image runs as uid 10500, which owns nothing on the host
        (home / sub).chmod(0o777)
    (home / "etc" / "gorde.yaml").write_text(textwrap.dedent(config))
    return ImageGorde(home, env)


def latest_manifest(gorde: ImageGorde, job: str) -> dict[str, Any]:
    snaps: list[dict[str, Any]] = gorde("snapshots", "--job", job, "--manifest")
    manifest: dict[str, Any] = max(snaps, key=lambda s: s["time"])["manifest"]
    return manifest


def short(snapshot_id: str) -> str:
    """prune reports restic's short ids."""
    return snapshot_id[:8]


def client_version_check(gorde: ImageGorde, job: str) -> dict[str, Any]:
    checks: list[dict[str, Any]] = gorde("doctor", job)
    [check] = [c for c in checks if c["name"].endswith("client_version")]
    return check


def test_mysql_80_backup_verify_by_restore_and_prune(
    tmp_path: Path, containers: Containers
) -> None:
    source = containers.server("mysql", "mysql:8.0")
    scratch = containers.server("mysql", "mysql:8.0")
    source.sql(
        "CREATE DATABASE shop;"
        "CREATE TABLE shop.customers (id INT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(64) NOT NULL);"
        "CREATE TABLE shop.orders (id INT PRIMARY KEY AUTO_INCREMENT, customer_id INT NOT NULL,"
        " total DECIMAL(10,2), FOREIGN KEY (customer_id) REFERENCES shop.customers(id));"
        "INSERT INTO shop.customers (name) VALUES ('ana'), ('ben'), ('cho');"
        "INSERT INTO shop.orders (customer_id, total) VALUES (1, 9.50), (1, 12.00), (3, 4.25);"
        "CREATE VIEW shop.order_totals AS SELECT customer_id, SUM(total) AS spent FROM shop.orders GROUP BY customer_id;"
        "CREATE PROCEDURE shop.touch() SELECT 1;"
    )
    # the source block an Aurora deployment uses; only host, port and the scratch target differ
    gorde = image_gorde(
        tmp_path,
        f"""
        sources:
          aurora-mysql:
            engine: mysql
            host: {source.ip}
            user: root
            password: env:MYSQL_PASSWORD
            binlog_coordinates: "off"
        repositories:
          local:
            url: /repo
            password: env:RESTIC_PASSWORD
        jobs:
          mysql:
            source: aurora-mysql
            repository: local
            retention: {{keep_last: 1}}
            verify:
              restore:
                provisioner: instance
                instance: {{host: {scratch.ip}, user: root, password: env:MYSQL_PASSWORD}}
        """,
        {"MYSQL_PASSWORD": SERVER_PASSWORD},
    )

    gorde("init", "mysql")
    assert client_version_check(gorde, "mysql")["status"] == "ok"
    first = gorde("run", "mysql")
    assert first["status"] == "ok", first
    source.sql("INSERT INTO shop.orders (customer_id, total) VALUES (2, 1.00)")
    assert gorde("run", "mysql")["status"] == "ok"

    manifest = latest_manifest(gorde, "mysql")
    assert manifest["client_tool"] == "mysqldump"
    assert manifest["client_version"].startswith("8.4."), manifest["client_version"]
    assert manifest["server_version"].startswith("8.0."), manifest["server_version"]

    # a logical MySQL dump reaches level 1 only, so the default prune gate holds everything back
    held = gorde("prune", "mysql")
    assert held["remove"] == [] and short(first["snapshot_id"]) in held["skipped_unverified"], held

    out = gorde("verify", "mysql", "--restore")
    assert out["passed"] and out["level"] == 3, out
    leftovers = scratch.sql(
        "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME LIKE '%gorde_verify%'"
    )
    assert leftovers.strip() == ""

    pruned = gorde("prune", "mysql")
    assert short(first["snapshot_id"]) in pruned["remove"] and pruned["pruned"], pruned


def test_postgres_15_with_matching_client_backup_verify_by_restore_and_prune(
    tmp_path: Path, containers: Containers
) -> None:
    source = containers.server("postgres", "postgres:15")
    scratch = containers.server("postgres", "postgres:15")
    # connects as the application owner, not a superuser
    source.sql(f"CREATE ROLE app_owner LOGIN PASSWORD '{SERVER_PASSWORD}'")
    source.sql("CREATE DATABASE app OWNER app_owner")
    source.sql(
        "CREATE TABLE customers (id serial PRIMARY KEY, name text NOT NULL);"
        "CREATE TABLE orders (id serial PRIMARY KEY, customer_id int REFERENCES customers(id), total numeric(10,2));"
        "INSERT INTO customers (name) VALUES ('ana'), ('ben'), ('cho');"
        "INSERT INTO orders (customer_id, total) VALUES (1, 9.50), (1, 12.00), (3, 4.25);"
        "CREATE VIEW order_totals AS SELECT customer_id, sum(total) AS spent FROM orders GROUP BY customer_id;",
        database="app",
        user="app_owner",
    )
    gorde = image_gorde(
        tmp_path,
        f"""
        sources:
          aurora-postgres:
            engine: postgres
            host: {source.ip}
            user: app_owner
            password: env:POSTGRES_PASSWORD
            databases: [app]
            bin_dir: /usr/lib/postgresql/15/bin
        repositories:
          local:
            url: /repo
            password: env:RESTIC_PASSWORD
        jobs:
          postgres:
            source: aurora-postgres
            repository: local
            retention: {{keep_last: 1}}
            verify:
              restore:
                provisioner: instance
                instance: {{host: {scratch.ip}, user: postgres, password: env:SCRATCH_PASSWORD}}
        """,
        {"POSTGRES_PASSWORD": SERVER_PASSWORD, "SCRATCH_PASSWORD": SERVER_PASSWORD},
    )

    gorde("init", "postgres")
    check = client_version_check(gorde, "postgres")
    assert check["status"] == "ok", check
    first = gorde("run", "postgres")
    assert first["status"] == "ok", first
    source.sql(
        "INSERT INTO orders (customer_id, total) VALUES (2, 1.00)", database="app", user="app_owner"
    )
    assert gorde("run", "postgres")["status"] == "ok"

    manifest = latest_manifest(gorde, "postgres")
    assert manifest["client_tool"] == "pg_dump"
    assert manifest["client_version"].startswith("15."), manifest["client_version"]

    out = gorde("verify", "postgres", "--restore")
    assert out["passed"] and out["level"] == 3, out
    leftovers = scratch.sql("SELECT datname FROM pg_database WHERE datname LIKE '%gorde_verify%'")
    assert leftovers.strip() == ""

    pruned = gorde("prune", "postgres")
    assert short(first["snapshot_id"]) in pruned["remove"] and pruned["pruned"], pruned
