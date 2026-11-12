"""P6: point-in-time recovery through WAL, binlogs and SQL Server log chains."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gorde.core.errors import ConfigError, RepositoryError, SourceError
from gorde.core.pitr import Segment, check_contiguity, parse_at
from gorde.restic.client import Restic
from gorde.sdk import Gorde
from gorde.sources.base import RestoreTarget
from tests import mysql_server, pg_server
from tests.conftest import scratch_dir
from tests.mysql_server import MyServer
from tests.pg_server import PgServer

pytestmark = pytest.mark.restic


# -- unit ---------------------------------------------------------------------------------


def test_parse_at() -> None:
    assert parse_at("latest").year == 9999
    assert parse_at("1757000000") == datetime(2025, 9, 4, 15, 33, 20, tzinfo=UTC)
    assert parse_at("2026-09-04T10:00:00Z") == datetime(2026, 9, 4, 10, 0, tzinfo=UTC)
    assert parse_at("2026-09-04T10:00:00+02:00").utcoffset() == timedelta(hours=2)
    assert parse_at("2026-09-04 10:00:00").tzinfo is not None
    with pytest.raises(Exception, match="--at must be"):
        parse_at("yesterday")


def _seg(name: str, **meta: object) -> Segment:
    from unittest.mock import MagicMock

    snap = MagicMock()
    snap.snapshot.short_id = "abcd1234"
    return Segment(name=name, path=name, snapshot=snap, sha256="", size_bytes=0, meta=dict(meta))


def test_contiguity_rules() -> None:
    wal = [
        _seg("000000010000000000000001"),
        _seg("000000010000000000000002"),
        _seg("000000010000000000000005"),
        _seg("00000002.history"),
    ]
    assert check_contiguity("postgres", wal) == [
        "000000010000000000000003",
        "000000010000000000000004",
    ]
    assert (
        check_contiguity(
            "postgres", [_seg("0000000100000000000000FF"), _seg("000000010000000100000000")]
        )
        == []
    )
    assert check_contiguity(
        "mysql", [_seg("binlog.000003"), _seg("binlog.000004"), _seg("binlog.000007")]
    ) == ["binlog.000005", "binlog.000006"]
    logs = [
        _seg("shop", first_lsn="100", last_lsn="200"),
        _seg("shop", first_lsn="200", last_lsn="300"),
        _seg("shop", first_lsn="350", last_lsn="400"),
        _seg("hr", first_lsn="10", last_lsn="20"),
    ]
    gaps = check_contiguity("mssql", logs)
    assert len(gaps) == 1 and gaps[0].startswith("shop: log backup covering LSN 300 to 350")


# -- Postgres -----------------------------------------------------------------------------


@pytest.fixture
def pg_pitr(tmp_path: Path) -> Iterator[tuple[PgServer, Path]]:
    if pg_server.find_pg_bin() is None:
        pytest.skip("no PostgreSQL server binaries")
    spool = tmp_path / "wal-spool"
    spool.mkdir()
    server = pg_server.start_pg(
        tmp_path / "pgp",
        extra_opts=f"-c archive_mode=on -c archive_command='cp %p {spool}/%f' -c wal_level=replica -c max_wal_senders=4",
    )
    try:
        server.psql("CREATE DATABASE app")
        server.psql(
            "CREATE TABLE t (id serial PRIMARY KEY, v text, at timestamptz DEFAULT now())", "app"
        )
        yield server, spool
    finally:
        server.stop()


def pg_cfg(
    tmp_path: Path,
    repo: Path,
    state_dir: Path,
    pg: PgServer,
    spool: Path,
    *,
    base_retention: str = "keep_last: 3",
    wal_retention: str = "keep_last: 3",
) -> Path:
    cfg = tmp_path / "pitr.yaml"
    cfg.write_text(
        f"""
lock_dir: {state_dir / "locks"}
staging_path: {state_dir / "staging"}
sources:
  base:
    engine: postgres
    host: {pg.host}
    port: {pg.port}
    user: {pg.user}
    password: env:GORDE_TEST_PG_PASSWORD
    bin_dir: {pg.bin_dir}
    backup_type: basebackup
    chain_group: cluster
  wal:
    engine: postgres
    host: {pg.host}
    port: {pg.port}
    user: {pg.user}
    password: env:GORDE_TEST_PG_PASSWORD
    bin_dir: {pg.bin_dir}
    backup_type: wal
    wal_spool: {spool}
    chain_group: cluster
repositories:
  main: {{url: {repo}, password: env:GORDE_TEST_RESTIC_PASSWORD}}
jobs:
  base: {{source: base, repository: main, retention: {{{base_retention}}}, verify: {{require_level_for_prune: 1}}}}
  wal: {{source: wal, repository: main, retention: {{{wal_retention}}}, verify: {{require_level_for_prune: 1}}}}
""",
        encoding="utf-8",
    )
    return cfg


@pytest.mark.postgres
def test_postgres_pitr(
    tmp_path: Path,
    repo: Path,
    state_dir: Path,
    pg_pitr: tuple[PgServer, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg, spool = pg_pitr
    monkeypatch.setenv("GORDE_TEST_PG_PASSWORD", pg.password)
    # the wal source shares the base source's data: tag them as one source for chain purposes
    cfg = pg_cfg(tmp_path, repo, state_dir, pg, spool)
    text = (
        cfg.read_text(encoding="utf-8")
        .replace("  wal:\n    engine: postgres", "  wal:\n    engine: postgres")
        .replace("source: wal,", "source: base,")
    )
    cfg.write_text(
        text.replace("backup_type: basebackup\n  wal:", "backup_type: basebackup\n  wal_unused:"),
        encoding="utf-8",
    )
    # simpler: one source with two jobs cannot have two backup_types, so use base source + wal job via alias
    cfg.write_text(pg_cfg(tmp_path, repo, state_dir, pg, spool).read_text(encoding="utf-8"))
    g = Gorde.from_file(cfg)
    g.init_repository("base")
    plan = g.plan("base")
    assert (
        plan.dump_format == "pg_basebackup"
        and plan.capabilities["supports_pitr"] is True
        and plan.staging == "always"
    )

    r = g.run_job("base")
    assert r.status == "ok", r.error
    base_m = g.snapshots("base", with_manifest=True)[0].manifest
    assert base_m is not None
    assert {a.path for a in base_m.artifacts} == {
        "base__cluster.base.tar",
        "base__cluster.pg_wal.tar",
    }
    assert re.fullmatch(r"[0-9A-F]{24}", base_m.pitr["start_wal_segment"])
    assert base_m.max_verified_level() == 2

    pg.psql("INSERT INTO t (v) SELECT 'before-' || g FROM generate_series(1, 100) g", "app")
    time.sleep(1.5)
    at = datetime.now(UTC)
    time.sleep(1.5)
    pg.psql("INSERT INTO t (v) SELECT 'after-' || g FROM generate_series(1, 50) g", "app")
    pg.psql("SELECT pg_switch_wal()", "app")
    time.sleep(1)
    assert any(spool.iterdir()), "archive_command must have spooled segments"

    r = g.run_job("wal")
    assert r.status == "ok", r.error
    wal_m = g.snapshots("wal", with_manifest=True)[0].manifest
    assert wal_m is not None and wal_m.dump_format == "pg_wal" and len(wal_m.artifacts) >= 1
    assert list(spool.iterdir()) == [], "shipped segments are removed from the spool"
    again = g.run_job("wal")
    assert again.status == "ok" and again.reason == "nothing_to_do" and again.snapshot_id is None

    # a chain restore is required for base/wal snapshots
    with pytest.raises(SourceError) as ei:
        g.restore("base", target=RestoreTarget(path=tmp_path / "x"))
    assert ei.value.reason == "pitr_required"

    datadir = tmp_path / "restored"
    port = pg_server.free_port()
    dry = g.restore(
        "base",
        at=at.isoformat(),
        target=RestoreTarget(path=datadir, options={"port": port}),
        dry_run=True,
    )
    assert dry.result.dry_run and any(
        "recovery_target_time" in " ".join(c) for c in dry.result.commands
    )
    assert not datadir.exists()
    out = g.restore(
        "base",
        at=at.isoformat(),
        target=RestoreTarget(path=datadir, options={"port": port, "start": True}),
    )
    try:
        assert out.result.restored == ["cluster"]
        restored = PgServer(
            bin_dir=pg.bin_dir, datadir=datadir, port=port, user=pg.user, password=pg.password
        )
        assert restored.psql("SELECT count(*) FROM t", "app") == "100"
        assert restored.psql("SELECT count(*) FROM t WHERE v LIKE 'after-%'", "app") == "0"
        assert restored.psql("SELECT pg_is_in_recovery()") == "f"
        assert "archive_mode = 'off'" in (datadir / "postgresql.auto.conf").read_text(
            encoding="utf-8"
        )
    finally:
        subprocess.run(
            [str(pg.bin_dir / "pg_ctl"), "-D", str(datadir), "-m", "immediate", "stop"],
            capture_output=True,
            check=False,
        )

    # latest: everything replays
    datadir2 = tmp_path / "restored2"
    port2 = pg_server.free_port()
    out = g.restore(
        "base",
        at="latest",
        target=RestoreTarget(path=datadir2, options={"port": port2, "start": True}),
    )
    try:
        restored2 = PgServer(
            bin_dir=pg.bin_dir, datadir=datadir2, port=port2, user=pg.user, password=pg.password
        )
        assert restored2.psql("SELECT count(*) FROM t", "app") == "150"
    finally:
        subprocess.run(
            [str(pg.bin_dir / "pg_ctl"), "-D", str(datadir2), "-m", "immediate", "stop"],
            capture_output=True,
            check=False,
        )

    # a point before the base refuses
    with pytest.raises(RepositoryError) as ri:
        g.restore(
            "base",
            at=(base_m.started_at - timedelta(hours=1)).isoformat(),
            target=RestoreTarget(path=tmp_path / "y"),
        )
    assert ri.value.reason == "pitr_no_base"
    # a point after the last shipped segment refuses rather than restoring to the nearest point
    with pytest.raises(RepositoryError) as ri:
        g.restore(
            "base",
            at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            target=RestoreTarget(path=tmp_path / "z"),
        )
    assert ri.value.reason == "pitr_not_covered"

    # chain integrity: verify on the wal job reports the chain; forgetting a middle segment names it
    v = g.verify("wal")
    chain = next(c for c in v.checks if c.method == "chain_integrity")
    assert chain.passed, chain.detail
    for _ in range(2):
        pg.psql("INSERT INTO t (v) VALUES ('more')", "app")
        pg.psql("SELECT pg_switch_wal()", "app")
        time.sleep(1)
        assert g.run_job("wal").status == "ok"
    infos = g.snapshots("wal", with_manifest=True)
    assert len(infos) == 3
    victim = infos[1]
    assert victim.manifest is not None
    missing = [a.object for a in victim.manifest.artifacts if len(a.object) == 24]
    with Restic.open(g.config.repositories["main"]) as restic:
        restic.forget_snapshots([victim.snapshot.id])
    v = g.verify("wal")
    chain = next(c for c in v.checks if c.method == "chain_integrity")
    assert not chain.passed and missing and missing[0] in (chain.detail or "")
    with pytest.raises(RepositoryError) as ri:
        g.restore("base", at="latest", target=RestoreTarget(path=tmp_path / "w"))
    assert ri.value.reason == "pitr_chain_gap" and missing[0] in ri.value.data["missing"]


@pytest.mark.postgres
def test_chain_aware_retention(
    tmp_path: Path,
    repo: Path,
    state_dir: Path,
    pg_pitr: tuple[PgServer, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pg, spool = pg_pitr
    monkeypatch.setenv("GORDE_TEST_PG_PASSWORD", pg.password)
    g = Gorde.from_file(
        pg_cfg(
            tmp_path,
            repo,
            state_dir,
            pg,
            spool,
            base_retention="keep_last: 1",
            wal_retention="keep_last: 1",
        )
    )
    g.init_repository("base")
    base1 = g.run_job("base").snapshot_id or ""
    pg.psql("INSERT INTO t (v) VALUES ('a')", "app")
    pg.psql("SELECT pg_switch_wal()", "app")
    time.sleep(1)
    wal1 = g.run_job("wal").snapshot_id or ""
    time.sleep(1)
    base2 = g.run_job("base").snapshot_id or ""
    pg.psql("INSERT INTO t (v) VALUES ('b')", "app")
    pg.psql("SELECT pg_switch_wal()", "app")
    time.sleep(1)
    wal2 = g.run_job("wal").snapshot_id or ""
    assert base1 and wal1 and base2 and wal2

    # policy wants base1 gone, but wal1 (retained by its own policy? no: wal keep_last 1 wants wal1 gone too)
    out = g.prune("wal", dry_run=True)
    # wal1 is older than the oldest retained base (base2)? base1 is still retained at this point, so wal1 is protected
    assert out.remove == [] and out.skipped_chain == [wal1[:8]]
    out = g.prune("base", dry_run=True)
    assert out.remove == [] and out.skipped_chain == [base1[:8]], (
        "wal1 depends on base1 while wal1 is retained"
    )

    # once wal1 is gone, base1 may go; then wal snapshots older than base2 may go
    with Restic.open(g.config.repositories["main"]) as r:
        r.forget_snapshots([wal1])
    out = g.prune("base")
    assert out.pruned and out.remove == [base1[:8]]
    out = g.prune("wal", dry_run=True)
    assert out.remove == [] and out.skipped_chain == [], (
        "wal2 is the only wal snapshot and the policy keeps it"
    )


# -- MySQL --------------------------------------------------------------------------------


def my_cfg(tmp_path: Path, repo: Path, state_dir: Path, server: MyServer) -> Path:
    cfg = tmp_path / "my-pitr.yaml"
    cfg.write_text(
        f"""
lock_dir: {state_dir / "locks"}
staging_path: {state_dir / "staging"}
sources:
  shop:
    engine: mysql
    host: {server.host}
    port: {server.port}
    user: {server.user}
    password: env:GORDE_TEST_MYSQL_PASSWORD
    bin_dir: {server.bin_dir}
    databases: [shop]
    chain_group: shopsrv
  shop_binlog:
    engine: mysql
    host: {server.host}
    port: {server.port}
    user: {server.user}
    password: env:GORDE_TEST_MYSQL_PASSWORD
    bin_dir: {server.bin_dir}
    backup_type: binlog
    chain_group: shopsrv
repositories:
  main: {{url: {repo}, password: env:GORDE_TEST_RESTIC_PASSWORD}}
jobs:
  shop: {{source: shop, repository: main, retention: {{keep_last: 5}}}}
  binlog: {{source: shop_binlog, repository: main, retention: {{keep_last: 5}}}}
""",
        encoding="utf-8",
    )
    return cfg


@pytest.mark.mysql
def test_mysql_pitr(
    tmp_path: Path, repo: Path, state_dir: Path, mysql: MyServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GORDE_TEST_MYSQL_PASSWORD", mysql.password)
    g = Gorde.from_file(my_cfg(tmp_path, repo, state_dir, mysql))
    g.init_repository("shop")
    mysql.sql(
        "CREATE TABLE IF NOT EXISTS pitr_t (id INT AUTO_INCREMENT PRIMARY KEY, v VARCHAR(20)) ENGINE=InnoDB",
        database="shop",
    )
    mysql.sql("DELETE FROM pitr_t", database="shop")
    assert g.run_job("shop").status == "ok"
    mysql.sql(
        "INSERT INTO pitr_t (v) VALUES ('before1'), ('before2'), ('before3')", database="shop"
    )
    time.sleep(2)
    at = datetime.now(UTC)
    time.sleep(2)
    mysql.sql("INSERT INTO pitr_t (v) VALUES ('after1'), ('after2')", database="shop")
    r = g.run_job("binlog")
    assert r.status == "ok", r.error
    m = g.snapshots("binlog", with_manifest=True)[0].manifest
    assert m is not None and m.dump_format == "mysql_binlog" and m.artifacts
    # every run rotates the current log first, so a second run ships exactly that one new log
    second = g.run_job("binlog")
    assert second.status == "ok" and len(second.databases) == 1

    root = Path(tempfile.mkdtemp(prefix="gorde-mypitr-", dir=scratch_dir()))
    fresh = mysql_server.start("mysql", root, gtid=False)
    try:
        target = RestoreTarget(
            host=fresh.host, port=fresh.port, user=fresh.user, password=fresh.password
        )
        out = g.restore("shop", at=at.isoformat(), target=target)
        assert out.result.restored == ["shop"]
        assert fresh.sql("SELECT COUNT(*) FROM pitr_t", database="shop") == "3"
        assert fresh.sql("SELECT COUNT(*) FROM orders", database="shop") == "100"
        out = g.restore("shop", at="latest", target=target, force=True)
        assert fresh.sql("SELECT COUNT(*) FROM pitr_t", database="shop") == "5"
        with pytest.raises(SourceError) as ei:
            g.restore("binlog", target=target, force=True)
        assert ei.value.reason == "pitr_required"
    finally:
        fresh.stop()
        shutil.rmtree(root, ignore_errors=True)


# -- SQL Server ---------------------------------------------------------------------------


@pytest.mark.mssql
def test_mssql_pitr(tmp_path: Path, repo: Path, state_dir: Path, mssql: object) -> None:
    from tests.mssql_server import MsServer, start
    from tests.test_mssql import target_for, write_cfg

    assert isinstance(mssql, MsServer)
    os.environ["GORDE_TEST_MSSQL_PASSWORD"] = mssql.password or ""
    full_cfg = write_cfg(tmp_path, repo, state_dir, mssql, databases="[shop]", job="msfull")
    log_cfg = write_cfg(
        tmp_path,
        repo,
        state_dir,
        mssql,
        databases="[shop]",
        source_extra="backup_type: log",
        job="mslog",
    )
    # one repository, two jobs, same source name `ms`: both configs point at the same source
    gf = Gorde.from_file(full_cfg)
    gl = Gorde.from_file(log_cfg)
    gf.init_repository("msfull")
    mssql.sql(
        "IF OBJECT_ID('dbo.pitr_t') IS NULL CREATE TABLE dbo.pitr_t (id INT IDENTITY PRIMARY KEY, v NVARCHAR(20)); DELETE FROM dbo.pitr_t;",
        "shop",
    )
    # a copy-only backup never starts a log chain: the customer's own full backup does
    cust = mssql.staging_root / "customer-pitr"
    cust.mkdir(exist_ok=True)
    os.chmod(cust, 0o777)
    mssql.sql(
        f"BACKUP DATABASE shop TO DISK = N'{mssql.server_path(cust / 'full.bak')}' WITH INIT, FORMAT, CHECKSUM"
    )
    assert gf.run_job("msfull").status == "ok"
    mssql.sql("INSERT INTO dbo.pitr_t (v) VALUES ('before1'), ('before2'), ('before3')", "shop")
    time.sleep(1.5)
    at = datetime.now(UTC)
    time.sleep(1.5)
    mssql.sql("INSERT INTO dbo.pitr_t (v) VALUES ('after1'), ('after2')", "shop")
    r = gl.run_job("mslog")
    assert r.status == "ok", r.error
    fresh = start(mssql.staging_root)
    try:
        target = target_for(fresh)
        out = gf.restore("msfull", at=at.isoformat(), target=target)
        assert out.result.restored == ["shop"]
        assert fresh.sql("SELECT COUNT(*) FROM dbo.pitr_t", "shop") == "3"
        out = gf.restore("msfull", at="latest", target=target, force=True)
        assert fresh.sql("SELECT COUNT(*) FROM dbo.pitr_t", "shop") == "5"
        v = gl.verify("mslog")
        chain = next(c for c in v.checks if c.method == "chain_integrity")
        assert chain.passed, chain.detail
    finally:
        fresh.stop()
        os.environ.pop("GORDE_TEST_MSSQL_PASSWORD", None)


def test_unsupported_engine_refuses_at(tmp_path: Path, repo: Path, state_dir: Path) -> None:
    from tests.test_sqlite import make_db
    from tests.test_verify_restore import sqlite_config

    db = tmp_path / "a.sqlite"
    keeper = make_db(db)
    try:
        g = Gorde.from_file(sqlite_config(tmp_path, repo, state_dir, db))
        g.init_repository("app")
        with pytest.raises(ConfigError) as ei:
            g.restore("app", at="latest", target=RestoreTarget(path=tmp_path / "out.sqlite"))
        assert ei.value.reason == "pitr_unsupported"
    finally:
        keeper.close()
