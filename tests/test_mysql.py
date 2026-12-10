from __future__ import annotations

import contextlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from gorde.core.errors import ExitCode, SourceError
from gorde.core.versions import Version
from gorde.restic.client import Restic
from gorde.sdk import Gorde
from gorde.sources.base import RestoreTarget
from gorde.sources.mysql.conn import ClientInfo, parse_client_version, parse_server_version
from gorde.sources.mysql.driver import MySQLDriver
from tests import mysql_server
from tests.conftest import scratch_dir
from tests.mysql_server import MyServer

pytestmark = [pytest.mark.restic, pytest.mark.mysql]
VARIANTS = ["mysql", "mariadb"]


def write_cfg(
    tmp_path: Path,
    repo: Path,
    state_dir: Path,
    server: MyServer,
    *,
    staging: str = "always",
    databases: str = "all",
    source_extra: str = "",
    job_extra: str = "",
    bin_dir: Path | None = None,
) -> Path:
    cfg = tmp_path / "gorde.yaml"
    cfg.write_text(
        textwrap.dedent(
            f"""
            lock_dir: {state_dir / "locks"}
            staging_path: {state_dir / "staging"}
            sources:
              my:
                engine: mysql
                host: {server.host}
                port: {server.port}
                user: {server.user}
                password: env:GORDE_TEST_MYSQL_PASSWORD
                databases: {databases}
                bin_dir: {bin_dir or server.bin_dir}
{textwrap.indent(textwrap.dedent(source_extra), " " * 16)}
            repositories:
              main:
                url: {repo}
                password: env:GORDE_TEST_RESTIC_PASSWORD
            jobs:
              my:
                source: my
                repository: main
                staging: {staging}
                retention: {{keep_last: 3}}
{textwrap.indent(textwrap.dedent(job_extra), " " * 16)}
            """
        )
    )
    return cfg


@pytest.fixture(autouse=True)
def _password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GORDE_TEST_MYSQL_PASSWORD", "gorde-pw")


@pytest.fixture(params=VARIANTS)
def server(request: pytest.FixtureRequest) -> MyServer:
    result: MyServer = request.getfixturevalue(request.param)
    return result


@contextlib.contextmanager
def fresh(variant: str) -> Iterator[MyServer]:
    root = Path(tempfile.mkdtemp(prefix=f"gorde-{variant}-fresh-", dir=scratch_dir()))
    srv = mysql_server.start(variant, root)
    try:
        yield srv
    finally:
        srv.stop()
        shutil.rmtree(root, ignore_errors=True)


def inventory(server: MyServer, database: str) -> tuple[dict[str, int], dict[str, int]]:
    from gorde.sources.mysql.conn import objects_sql, parse_objects, tables_sql

    objects = parse_objects(
        [ln.split("\t") for ln in server.sql(objects_sql(database)).splitlines()]
    )
    tables = {}
    for line in server.sql(tables_sql(database)).splitlines():
        name = line.split("\t")[0]
        tables[name] = int(server.sql(f"SELECT COUNT(*) FROM `{database}`.`{name}`"))
    return objects, tables


# -- unit: version parsing and flag selection ---------------------------------------------


def test_parse_versions() -> None:
    assert parse_client_version(
        "mysqldump  Ver 8.0.36 for Linux on x86_64 (MySQL Community Server - GPL)"
    ) == ClientInfo(Version((8, 0, 36)), "mysql")
    assert parse_client_version(
        "mysqldump  Ver 26.7.0 for macos26.6 on arm64 (Homebrew)"
    ) == ClientInfo(Version((26, 7, 0)), "mysql")
    assert parse_client_version(
        "mysqldump  Ver 10.19 Distrib 10.11.6-MariaDB, for osx10.19 (arm64)"
    ) == ClientInfo(Version((10, 11, 6)), "mariadb")
    assert parse_client_version(
        "mariadb-dump from 11.8.9-MariaDB, client 10.20 for osx10.21 (arm64)"
    ) == ClientInfo(Version((11, 8, 9)), "mariadb")
    assert parse_server_version("11.8.9-MariaDB-log") == (Version((11, 8, 9)), "mariadb")
    assert parse_server_version("8.0.36") == (Version((8, 0, 36)), "mysql")


def test_dump_header_parsing() -> None:
    head = textwrap.dedent(
        """
        -- MySQL dump 10.13  Distrib 8.0.36, for Linux (x86_64)
        --
        -- Position to start replication or point-in-time recovery from
        --

        -- CHANGE REPLICATION SOURCE TO SOURCE_LOG_FILE='binlog.000003', SOURCE_LOG_POS=157;
        SET @@GLOBAL.GTID_PURGED=/*!80000 '+'*/ '3E11FA47-71CA-11E1-9E33-C80AA9429562:1-5';
        """
    ).encode()
    assert MySQLDriver.parse_header(head) == {
        "binlog_file": "binlog.000003",
        "binlog_position": 157,
        "gtid_purged": "3E11FA47-71CA-11E1-9E33-C80AA9429562:1-5",
    }
    legacy = b"-- CHANGE MASTER TO MASTER_LOG_FILE='mysql-bin.000012', MASTER_LOG_POS=4096;\n"
    assert MySQLDriver.parse_header(legacy) == {
        "binlog_file": "mysql-bin.000012",
        "binlog_position": 4096,
    }
    assert MySQLDriver.parse_header(b"-- no coordinates\n") == {}


def _driver_for_flags(
    tmp_path: Path, client: ClientInfo, server: tuple[Version, str], log_bin: bool = True
) -> MySQLDriver:
    from gorde.config import load_config_text
    from gorde.core.credentials import CredentialDir
    from gorde.core.logging import log
    from gorde.core.tools import ToolLocator
    from gorde.sources.base import DriverContext

    cfg = load_config_text(
        f"""
        sources: {{m: {{engine: mysql, password: inline-x}}}}
        repositories: {{r: {{url: {tmp_path}/r, password: env:GORDE_TEST_RESTIC_PASSWORD}}}}
        jobs: {{j: {{source: m, repository: r}}}}
        """
    )
    creds = CredentialDir().__enter__()
    drv = MySQLDriver(
        cfg.sources["m"],
        DriverContext(
            log=log,
            credentials=creds,
            tools=ToolLocator(),
            job=cfg.jobs["j"],
            job_name="j",
            staging_root=tmp_path,
        ),
    )
    drv._client = client
    drv._server = server
    drv._log_bin = log_bin
    return drv


def test_binlog_flag_chosen_by_client_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GORDE_TEST_RESTIC_PASSWORD", "x")
    old = _driver_for_flags(
        tmp_path, ClientInfo(Version((8, 0, 20)), "mysql"), (Version((8, 0, 20)), "mysql")
    )
    argv = old._dump_argv("db", "single_transaction", None)
    assert (
        "--master-data=2" in argv
        and "--source-data=2" not in argv
        and "--set-gtid-purged=OFF" in argv
    )
    new = _driver_for_flags(
        tmp_path, ClientInfo(Version((8, 0, 26)), "mysql"), (Version((8, 0, 26)), "mysql")
    )
    argv = new._dump_argv("db", "single_transaction", None)
    assert "--source-data=2" in argv and "--master-data=2" not in argv
    maria = _driver_for_flags(
        tmp_path, ClientInfo(Version((11, 8, 9)), "mariadb"), (Version((11, 8, 9)), "mariadb")
    )
    argv = maria._dump_argv("db", "lock_tables", None)
    assert (
        "--master-data=2" in argv
        and "--set-gtid-purged=OFF" not in argv
        and "--lock-tables" in argv
        and "--single-transaction" not in argv
    )
    cross = _driver_for_flags(
        tmp_path, ClientInfo(Version((8, 0, 36)), "mysql"), (Version((11, 8, 9)), "mariadb")
    )
    assert "--column-statistics=0" in cross._dump_argv("db", "single_transaction", None)
    nobinlog = _driver_for_flags(
        tmp_path,
        ClientInfo(Version((8, 0, 36)), "mysql"),
        (Version((8, 0, 36)), "mysql"),
        log_bin=False,
    )
    argv = nobinlog._dump_argv("db", "single_transaction", None)
    assert not any(a.startswith(("--source-data", "--master-data")) for a in argv)
    for d in (old, new, maria, cross, nobinlog):
        d.ctx.credentials.cleanup()


# -- integration against real servers -------------------------------------------------------


def test_doctor_plan_and_staged_backup(
    tmp_path: Path, repo: Path, state_dir: Path, server: MyServer
) -> None:
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, server, source_extra="exclude_databases: [legacy]")
    )
    g.init_repository("my")
    report = g.doctor("my")
    assert report.ok, [c.detail for c in report.checks if c.failed]
    by_name = {c.name: c for c in report.checks}
    assert by_name["source:my:mysql:connect"].data["variant"] == server.variant
    assert by_name["source:my:mysql:verification"].reason == "no_level2_verification"

    plan = g.plan("my")
    assert plan.databases == ["analytics", "shop"]
    assert plan.consistency == "single_transaction" and not plan.cluster_consistent
    assert plan.engine_variant == server.variant
    assert plan.capabilities["verification_level"] == 1
    assert any("no engine-level" in n for n in plan.notes)

    result = g.run_job("my")
    assert result.status == "ok", result.error
    m = g.snapshots("my", with_manifest=True)[0].manifest
    assert m is not None
    assert m.dump_format == "mysql_logical" and m.engine_variant == server.variant
    assert m.consistency == "single_transaction"
    assert m.max_verified_level() == 1
    for argv in m.argv:
        assert "gorde-pw" not in " ".join(argv)
        assert argv[1].startswith("--defaults-extra-file=")
        assert "--single-transaction" in argv
        if server.variant == "mysql":
            assert "--source-data=2" in argv and "--set-gtid-purged=OFF" in argv
        else:
            assert "--master-data=2" in argv
    shop = next(d for d in m.databases if d.name == "shop")
    assert shop.tables == {"orders": 100, "products": 10}
    assert shop.objects == {
        "table": 2,
        "view": 1,
        "procedure": 1,
        "function": 1,
        "trigger": 1,
        "event": 1,
        "index": 3,
    }
    assert inventory(server, "shop") == (shop.objects, shop.tables)
    coords = m.pitr["shop"]
    assert coords["binlog_file"].startswith("binlog.") and coords["binlog_position"] > 0
    if server.variant == "mysql":
        assert ":" in coords["gtid_executed"]
    else:
        assert "-" in coords["gtid_executed"]
    assert m.restore_hints["databases"]["shop"]["charset"] == "utf8mb4"
    assert m.restore_hints["row_counts_consistency"] == "separate_snapshot_session"


def test_restore_into_fresh_instance(
    tmp_path: Path, repo: Path, state_dir: Path, server: MyServer
) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, server, databases="[shop, analytics]"))
    g.init_repository("my")
    assert g.run_job("my").status == "ok"
    with fresh(server.variant) as target_srv:
        target = RestoreTarget(
            host=target_srv.host,
            port=target_srv.port,
            user=target_srv.user,
            password=target_srv.password,
        )
        dry = g.restore("my", target=target, dry_run=True)
        assert dry.result.dry_run and any(
            "CREATE DATABASE `shop` CHARACTER SET utf8mb4" in " ".join(c)
            for c in dry.result.commands
        )
        out = g.restore("my", target=target)
        assert sorted(out.result.restored) == ["analytics", "shop"]
        for db in ("shop", "analytics"):
            assert inventory(target_srv, db) == inventory(server, db), db
        assert target_srv.sql("SELECT double_it(21)", database="shop") == "42"
        assert (
            target_srv.sql("SELECT HEX(blob_col) FROM products WHERE id = 1", database="shop")
            == "DEADBEEF"
        )
        with pytest.raises(SourceError) as ei:
            g.restore("my", target=target, databases=["shop"])
        assert ei.value.reason == "target_exists"
        target_srv.sql("DELETE FROM orders LIMIT 7", database="shop")
        out = g.restore("my", target=target, databases=["shop"], force=True)
        assert out.result.notes and "dropped existing shop" in out.result.notes[-1]
        assert inventory(target_srv, "shop") == inventory(server, "shop")
        renamed = g.restore(
            "my",
            target=RestoreTarget(
                host=target_srv.host,
                port=target_srv.port,
                user=target_srv.user,
                password=target_srv.password,
                database="shop_copy",
            ),
            databases=["shop"],
        )
        assert renamed.result.restored == ["shop_copy"]
        assert inventory(target_srv, "shop_copy")[1] == inventory(server, "shop")[1]


def test_myisam_refused_or_escalated(
    tmp_path: Path, repo: Path, state_dir: Path, server: MyServer
) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, server, databases="[legacy]"))
    g.init_repository("my")
    with pytest.raises(SourceError) as ei:
        g.plan("my")
    assert ei.value.reason == "non_transactional_tables"
    assert ei.value.data["tables"] == {"legacy": ["old_stuff"]}
    result = g.run_job("my")
    assert result.exit_code == ExitCode.SOURCE and result.reason == "non_transactional_tables"
    assert g.snapshots("my") == []

    g = Gorde.from_file(
        write_cfg(
            tmp_path,
            repo,
            state_dir,
            server,
            databases="[legacy]",
            source_extra="non_transactional: lock_tables",
        )
    )
    plan = g.plan("my")
    assert plan.consistency == "lock_tables"
    result = g.run_job("my")
    assert result.status == "ok", result.error
    m = g.snapshots("my", with_manifest=True)[0].manifest
    assert m is not None and m.consistency == "lock_tables"
    assert "--lock-tables" in m.argv[0] and "--single-transaction" not in m.argv[0]
    assert m.databases[0].tables == {"new_stuff": 0, "old_stuff": 2}


def test_stream_mode_and_dedup(
    tmp_path: Path, repo: Path, state_dir: Path, server: MyServer
) -> None:
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, server, staging="never", databases="[shop]")
    )
    g.init_repository("my")
    r1 = g.run_job("my")
    assert r1.status == "ok", r1.error
    m = g.snapshots("my", with_manifest=True)[0].manifest
    assert m is not None and m.staging == "never" and m.artifacts[0].snapshot_id
    assert m.pitr["shop"]["binlog_file"].startswith("binlog."), "header parsed from the stream"
    assert m.databases[0].tables == {"orders": 100, "products": 10}
    with Restic.open(g.config.repositories["main"]) as r:
        before = r.stats(mode="raw-data")["total_size"]
    assert g.run_job("my").status == "ok"
    with Restic.open(g.config.repositories["main"]) as r:
        after = r.stats(mode="raw-data")["total_size"]
    assert after - before < 64 << 10, f"unchanged data added {after - before} bytes"
    v = g.verify("my")
    assert v.passed and v.level == 1 and all(c.method == "sha256" for c in v.checks)
    with fresh(server.variant) as target_srv:
        out = g.restore(
            "my",
            target=RestoreTarget(
                host=target_srv.host,
                port=target_srv.port,
                user=target_srv.user,
                password=target_srv.password,
            ),
        )
        assert out.result.restored == ["shop"]
        assert inventory(target_srv, "shop") == inventory(server, "shop")


def test_mysql_client_against_mariadb_server(
    tmp_path: Path, repo: Path, state_dir: Path, mariadb: MyServer
) -> None:
    mysql_bin = mysql_server.find_bin("mysql")
    if mysql_bin is None:
        pytest.skip("no MySQL client")
    client = parse_client_version(
        subprocess.run(
            [str(mysql_bin / "mysqldump"), "--version"], capture_output=True, text=True, check=False
        ).stdout
    )
    if client.version >= Version((9,)):
        pytest.skip(
            "MySQL client >= 9 dropped mysql_native_password and cannot authenticate to MariaDB"
        )
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, mariadb, databases="[shop]", bin_dir=mysql_bin)
    )
    g.init_repository("my")
    report = g.doctor("my")
    assert report.ok, [c.detail for c in report.checks if c.failed]
    assert {c.reason for c in report.checks if c.status == "warn"} >= {"client_variant_mismatch"}
    result = g.run_job("my")
    assert result.status == "ok", result.error
    m = g.snapshots("my", with_manifest=True)[0].manifest
    assert m is not None and m.engine_variant == "mariadb" and m.client_tool == "mysqldump"
    assert "--column-statistics=0" in m.argv[0]
    with fresh("mariadb") as target_srv:
        out = g.restore(
            "my",
            target=RestoreTarget(
                host=target_srv.host,
                port=target_srv.port,
                user=target_srv.user,
                password=target_srv.password,
            ),
        )
        assert out.result.restored == ["shop"]
        assert inventory(target_srv, "shop") == inventory(mariadb, "shop")


def _wrapper_bin(tmp_path: Path, real: Path, name: str, body: str, variant: str) -> Path:
    d = tmp_path / "wrapbin"
    d.mkdir(exist_ok=True)
    names = ["mysqldump", "mysql"] if variant == "mysql" else ["mariadb-dump", "mariadb"]
    for tool in names:
        target = d / tool
        if target.exists():
            target.unlink()
        if tool == name:
            target.write_text(f"#!/bin/sh\nREAL={real / tool}\n{body}\n", encoding="utf-8")
            target.chmod(target.stat().st_mode | stat.S_IEXEC)
        else:
            os.symlink(real / tool, target)
    return d


@pytest.mark.skipif(sys.platform == "win32", reason="wrapper scripts are POSIX")
def test_old_client_refused(tmp_path: Path, repo: Path, state_dir: Path, mysql: MyServer) -> None:
    server_major = int(mysql.sql("SELECT VERSION()").split(".")[0])
    fake = f"{server_major - 1}.0.20"
    wrap = _wrapper_bin(
        tmp_path,
        mysql.bin_dir,
        "mysqldump",
        f'if [ "$1" = "--version" ]; then echo "mysqldump  Ver {fake} for Linux on x86_64 (MySQL Community Server - GPL)"; exit 0; fi\nexec "$REAL" "$@"',
        "mysql",
    )
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, mysql, databases="[shop]", bin_dir=wrap)
    )
    g.init_repository("my")
    report = g.doctor("my")
    assert [c.reason for c in report.checks if c.failed] == ["client_older_than_server"]
    result = g.run_job("my")
    assert result.exit_code == ExitCode.PREFLIGHT and result.reason == "client_older_than_server"


@pytest.mark.skipif(sys.platform == "win32", reason="wrapper scripts are POSIX")
def test_password_never_visible_to_a_concurrent_process(
    tmp_path: Path, repo: Path, state_dir: Path, server: MyServer
) -> None:
    dump_name = "mysqldump" if server.variant == "mysql" else "mariadb-dump"
    body = textwrap.dedent(
        """
        if [ "$1" = "--version" ]; then exec "$REAL" "$@"; fi
        ps -axo command > "$GORDE_TEST_PS_OUT"
        env > "$GORDE_TEST_ENV_OUT"
        exec "$REAL" "$@"
        """
    )
    wrap = _wrapper_bin(tmp_path, server.bin_dir, dump_name, body, server.variant)
    ps_out, env_out = tmp_path / "ps.txt", tmp_path / "env.txt"
    os.environ["GORDE_TEST_PS_OUT"] = str(ps_out)
    os.environ["GORDE_TEST_ENV_OUT"] = str(env_out)
    try:
        g = Gorde.from_file(
            write_cfg(tmp_path, repo, state_dir, server, databases="[analytics]", bin_dir=wrap)
        )
        g.init_repository("my")
        assert g.run_job("my").status == "ok"
    finally:
        os.environ.pop("GORDE_TEST_PS_OUT")
        os.environ.pop("GORDE_TEST_ENV_OUT")
    # only processes launched through the wrapper dir are gorde's; the test runner's own
    # command line may legitimately contain the literal password
    ps = [ln for ln in ps_out.read_text(encoding="utf-8").splitlines() if str(wrap) in ln]
    assert ps and not any("gorde-pw" in ln for ln in ps)
    dump_lines = [ln for ln in ps if dump_name in ln and "--defaults-extra-file=" in ln]
    assert dump_lines, "the dump process should be visible with its credential file argument"
    cnf = Path(dump_lines[0].split("--defaults-extra-file=")[1].split()[0])
    assert not cnf.exists(), "credential file must be removed after the run"
    env_lines = env_out.read_text(encoding="utf-8").splitlines()
    assert not any(ln.startswith("MYSQL_PWD=") for ln in env_lines)
    # the only place the password may appear is the variable the config references
    assert [ln for ln in env_lines if "gorde-pw" in ln] == ["GORDE_TEST_MYSQL_PASSWORD=gorde-pw"]


@pytest.mark.skipif(sys.platform == "win32", reason="wrapper scripts are POSIX")
def test_stream_without_completion_trailer_saves_nothing(
    tmp_path: Path, repo: Path, state_dir: Path, server: MyServer
) -> None:
    dump_name = "mysqldump" if server.variant == "mysql" else "mariadb-dump"
    # exits 0 but drops the last line: a stream cut short by something other than mysqldump
    body = 'if [ "$1" = "--version" ]; then exec "$REAL" "$@"; fi\n"$REAL" "$@" | sed \'$d\''
    wrap = _wrapper_bin(tmp_path, server.bin_dir, dump_name, body, server.variant)
    g = Gorde.from_file(
        write_cfg(
            tmp_path, repo, state_dir, server, staging="never", databases="[shop]", bin_dir=wrap
        )
    )
    g.init_repository("my")
    result = g.run_job("my")
    assert result.status == "failed"
    assert result.reason == "mysqldump_truncated"
    with Restic.open(g.config.repositories["main"]) as r:
        assert r.snapshots() == []


def test_prune_gate_without_level2(
    tmp_path: Path, repo: Path, state_dir: Path, mysql: MyServer
) -> None:
    g = Gorde.from_file(
        write_cfg(
            tmp_path,
            repo,
            state_dir,
            mysql,
            databases="[analytics]",
            job_extra="retention: {keep_last: 1}",
        )
    )
    g.init_repository("my")
    ids = [g.run_job("my").snapshot_id or "" for _ in range(2)]
    out = g.prune("my")
    assert out.remove == [] and out.skipped_unverified == [ids[0][:8]], (
        "no level-2 check exists, so the default gate must refuse"
    )
    g = Gorde.from_file(
        write_cfg(
            tmp_path,
            repo,
            state_dir,
            mysql,
            databases="[analytics]",
            job_extra="retention: {keep_last: 1}\nverify: {require_level_for_prune: 1}",
        )
    )
    out = g.prune("my")
    assert out.pruned and out.remove == [ids[0][:8]]


def test_cli_end_to_end(
    tmp_path: Path, repo: Path, state_dir: Path, mysql: MyServer, cli_env: dict[str, str]
) -> None:
    from tests.conftest import cli_argv

    cfg = write_cfg(tmp_path, repo, state_dir, mysql, databases="[analytics]")
    env = dict(cli_env, GORDE_TEST_MYSQL_PASSWORD="gorde-pw")
    for args in (
        ["init", "my"],
        ["doctor", "my"],
        ["plan", "my"],
        ["run", "my"],
        ["verify", "my"],
        ["snapshots", "--manifest"],
    ):
        proc = subprocess.run(
            cli_argv("-c", str(cfg), *args), capture_output=True, text=True, env=env, check=False
        )
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
