from __future__ import annotations

import sqlite3
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from gorde.core.errors import ExitCode, SourceError
from gorde.sdk import Gorde
from gorde.sources.base import RestoreTarget
from gorde.sources.sqlite.driver import SQLiteDriver, _row_counts

pytestmark = pytest.mark.restic


def make_db(path: Path, rows: int = 500) -> sqlite3.Connection:
    """Build a WAL-mode database and return an open connection that keeps the WAL alive."""
    keeper = sqlite3.connect(path, isolation_level=None)
    keeper.execute("PRAGMA journal_mode=WAL")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, score REAL)")
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, user_id INT, kind TEXT)")
    conn.execute("CREATE INDEX events_user ON events(user_id)")
    conn.execute("CREATE VIEW top AS SELECT * FROM users WHERE score > 50")
    conn.executemany(
        "INSERT INTO users (name, score) VALUES (?, ?)", [(f"u{i}", i % 100) for i in range(rows)]
    )
    conn.executemany(
        "INSERT INTO events (user_id, kind) VALUES (?, ?)",
        [(i % rows, "login") for i in range(rows * 3)],
    )
    conn.commit()
    # leave uncheckpointed WAL behind so the -wal sibling matters
    conn.execute("INSERT INTO users (name, score) VALUES ('tail', 1)")
    conn.commit()
    # an open read transaction pins the WAL so closing the writer cannot checkpoint it away
    keeper.execute("BEGIN")
    keeper.execute("SELECT count(*) FROM users").fetchone()
    conn.close()
    return keeper


def inventory(path: Path) -> tuple[dict[str, int], dict[str, int]]:
    conn = sqlite3.connect(path)
    try:
        return _row_counts(conn)
    finally:
        conn.close()


@pytest.fixture
def sqlite_cfg(tmp_path: Path, repo: Path, state_dir: Path) -> Iterator[tuple[Path, Path]]:
    db = tmp_path / "app.sqlite"
    keeper = make_db(db)
    assert db.with_name("app.sqlite-wal").stat().st_size > 0, "test needs a live WAL"
    cfg = tmp_path / "gorde.yaml"
    cfg.write_text(
        textwrap.dedent(
            f"""
            lock_dir: {state_dir / "locks"}
            staging_path: {state_dir / "staging"}
            sources:
              app:
                engine: sqlite
                path: {db}
            repositories:
              main:
                url: {repo}
                password: env:GORDE_TEST_RESTIC_PASSWORD
            jobs:
              app:
                source: app
                repository: main
                retention: {{keep_last: 3}}
            """
        ),
        encoding="utf-8",
    )
    try:
        yield cfg, db
    finally:
        keeper.close()


def test_backup_restore_roundtrip(sqlite_cfg: tuple[Path, Path], tmp_path: Path) -> None:
    cfg, db = sqlite_cfg
    g = Gorde.from_file(cfg)
    g.init_repository("app")
    report = g.doctor("app")
    assert report.ok, [c for c in report.checks if c.failed]
    plan = g.plan("app")
    assert plan.capabilities["requires_local_execution"] is True
    assert plan.staging == "always"
    assert plan.artifacts[0].filename == "app__app.sqlite"

    result = g.run_job("app")
    assert result.status == "ok", result.error
    m = g.snapshots("app", with_manifest=True)[0].manifest
    assert m is not None
    assert m.consistency == "online_backup_api"
    assert m.max_verified_level() == 2
    expected_objects, expected_rows = inventory(db)
    assert m.databases[0].tables == expected_rows
    assert m.databases[0].objects == expected_objects
    assert expected_rows["users"] == 501

    dest = tmp_path / "restored" / "app.sqlite"
    out = g.restore("app", target=RestoreTarget(path=dest))
    assert out.result.restored == ["app"]
    assert inventory(dest) == (expected_objects, expected_rows)
    assert not dest.with_name("app.sqlite-wal").exists()

    with pytest.raises(SourceError) as ei:
        g.restore("app", target=RestoreTarget(path=dest))
    assert ei.value.reason == "target_exists"
    # a stale WAL next to the target must be removed, not replayed into the restored file
    dest.with_name("app.sqlite-wal").write_bytes(b"garbage")
    out = g.restore("app", target=RestoreTarget(path=dest), force=True)
    assert out.result.notes and "overwrote" in out.result.notes[0]
    assert not dest.with_name("app.sqlite-wal").exists()
    assert inventory(dest) == (expected_objects, expected_rows)

    v = g.verify("app")
    assert v.passed and v.level == 2
    assert {c.method for c in v.checks} == {"sha256", "integrity_check"}


def test_restore_default_path_is_source(sqlite_cfg: tuple[Path, Path]) -> None:
    cfg, db = sqlite_cfg
    g = Gorde.from_file(cfg)
    g.init_repository("app")
    g.run_job("app")
    with pytest.raises(SourceError) as ei:
        g.restore("app")
    assert ei.value.reason == "target_exists"
    dry = g.restore("app", dry_run=True, force=True)
    assert dry.result.dry_run and str(db) in dry.result.commands[0][2]


def test_corrupt_artifact_fails_verification(sqlite_cfg: tuple[Path, Path], tmp_path: Path) -> None:
    cfg, db = sqlite_cfg
    g = Gorde.from_file(cfg)
    g.init_repository("app")
    driver_cls = SQLiteDriver
    # corrupt a copy and run the driver's level-2 check directly
    bad = tmp_path / "bad.sqlite"
    src, dst = sqlite3.connect(db), sqlite3.connect(bad)
    src.backup(dst)
    src.close()
    dst.close()
    data = bytearray(bad.read_bytes())
    page = 4096
    assert len(data) > page * 6
    data[page * 3 + 8 : page * 3 + 2048] = bytes(2040)
    data[page * 5 + 8 : page * 5 + 2048] = b"\xff" * 2040
    bad.write_bytes(bytes(data))
    from gorde.core.credentials import CredentialDir
    from gorde.core.logging import log
    from gorde.core.manifest import ArtifactRecord
    from gorde.core.tools import ToolLocator
    from gorde.sources.base import DriverContext

    with CredentialDir() as creds:
        drv = driver_cls(
            g.config.sources["app"],
            DriverContext(
                log=log,
                credentials=creds,
                tools=ToolLocator(),
                job=g.config.jobs["app"],
                job_name="app",
                staging_root=tmp_path,
            ),
        )
        v = drv.verify_artifact(
            bad,
            ArtifactRecord(path="x", object="app", format="sqlite_file", size_bytes=1, sha256="x"),
        )
    assert v is not None and not v.passed


@pytest.mark.skipif(sys.platform == "win32", reason="the WAL keeper connection holds the file open")
def test_missing_file_is_preflight_failure(sqlite_cfg: tuple[Path, Path]) -> None:
    cfg, db = sqlite_cfg
    g = Gorde.from_file(cfg)
    g.init_repository("app")
    db.unlink()
    result = g.run_job("app")
    assert result.exit_code == ExitCode.PREFLIGHT
    assert result.reason == "sqlite_missing"
    assert g.snapshots("app") == []


def test_dedup_second_run(sqlite_cfg: tuple[Path, Path]) -> None:
    from gorde.restic.client import Restic

    cfg, _ = sqlite_cfg
    g = Gorde.from_file(cfg)
    g.init_repository("app")
    g.run_job("app")
    with Restic.open(g.config.repositories["main"]) as r:
        before = r.stats(mode="raw-data")["total_size"]
    g.run_job("app")
    with Restic.open(g.config.repositories["main"]) as r:
        after = r.stats(mode="raw-data")["total_size"]
    assert after - before < 16 << 10, f"second run added {after - before} bytes"
