"""Level 3: `gorde verify --restore`. A backup nobody has restored is a hypothesis."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

from gorde.core.errors import ExitCode
from gorde.core.provision import container_cli
from gorde.core.snapshots import snapshot_root
from gorde.restic.client import Restic
from gorde.sdk import Gorde
from gorde.sources.base import Inventory, RestoreTarget
from tests import mysql_server
from tests.conftest import cli_argv, scratch_dir
from tests.mysql_server import MyServer
from tests.pg_server import PgServer
from tests.test_sqlite import make_db

pytestmark = pytest.mark.restic


def sqlite_config(
    tmp_path: Path, repo: Path, state_dir: Path, db: Path, *, job_extra: str = ""
) -> Path:
    cfg = tmp_path / "gorde.yaml"
    cfg.write_text(
        textwrap.dedent(
            f"""
            lock_dir: {state_dir / "locks"}
            staging_path: {state_dir / "staging"}
            sources:
              app: {{engine: sqlite, path: {db}}}
            repositories:
              main: {{url: {repo}, password: env:GORDE_TEST_RESTIC_PASSWORD}}
            jobs:
              app:
                source: app
                repository: main
                retention: {{keep_last: 1}}
            """
        )
        + textwrap.indent(textwrap.dedent(job_extra), "    "),
        encoding="utf-8",
    )
    return cfg


def test_sqlite_restore_verification_passes_and_unlocks_prune(
    tmp_path: Path, repo: Path, state_dir: Path
) -> None:
    db = tmp_path / "app.sqlite"
    keeper = make_db(db)
    try:
        # level-2 disabled at run time: only a real restore can qualify these snapshots for pruning
        g = Gorde.from_file(
            sqlite_config(tmp_path, repo, state_dir, db, job_extra="verify: {level: 1}")
        )
        g.init_repository("app")
        first = g.run_job("app").snapshot_id or ""
        second = g.run_job("app").snapshot_id or ""
        pruned = g.prune("app")
        assert pruned.remove == [] and pruned.skipped_unverified == [first[:8]]

        out = g.verify("app", restore=True)
        assert out.passed and out.level == 3, out.as_dict()
        methods = [(c.level, c.method) for c in out.checks]
        assert (
            (3, "restore") in methods
            and (3, "object_inventory") in methods
            and (3, "row_counts") in methods
        )
        assert out.record_snapshot_id
        with Restic.open(g.config.repositories["main"]) as r:
            records = r.snapshots(tags=["gorde-verify", "job:app"])
            assert len(records) == 1
            assert (
                records[0].tag_value("verifies") == second
                and records[0].tag_value("level") == "3"
                and records[0].tag_value("passed") == "true"
            )
            content = json.loads(
                r.dump(records[0].id, snapshot_root(records[0]) + "/.gorde/verification.json")
            )
            assert content["verifies"] == second and content["passed"] is True
        assert not list((state_dir / "staging").glob(".app-verify-*")), (
            "throwaway sqlite target must be removed"
        )

        pruned = g.prune("app")
        assert pruned.pruned and pruned.remove == [first[:8]]
        with Restic.open(g.config.repositories["main"]) as r:
            assert len(r.snapshots(tags=["gorde-verify"])) == 1, (
                "the record of a kept snapshot stays"
            )
    finally:
        keeper.close()


def test_corrupted_repository_blob_is_caught(tmp_path: Path, repo: Path, state_dir: Path) -> None:
    db = tmp_path / "app.sqlite"
    keeper = make_db(db, rows=3000)
    try:
        g = Gorde.from_file(sqlite_config(tmp_path, repo, state_dir, db))
        g.init_repository("app")
        assert g.run_job("app").status == "ok"
        assert g.verify("app", restore=True).passed
        packs = sorted(
            (p for p in (repo / "data").rglob("*") if p.is_file()),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        target = packs[0]
        target.chmod(0o600)
        data = bytearray(target.read_bytes())
        data[len(data) // 3 : len(data) // 3 + 64] = b"\x00" * 64
        target.write_bytes(bytes(data))
        out = g.verify("app", restore=True)
        assert not out.passed and out.level == 0
        failed = [c for c in out.checks if not c.passed]
        # restic either refuses to decrypt the blob or hands back bytes whose sha256 differs
        assert failed and failed[0].method in ("sha256", "restic dump")
        with Restic.open(g.config.repositories["main"]) as r:
            records = r.snapshots(tags=["gorde-verify", "passed:false"])
            assert len(records) == 1
    finally:
        keeper.close()


def test_row_count_mismatch_names_the_table(
    tmp_path: Path, repo: Path, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gorde.sources.sqlite.driver import SQLiteDriver

    db = tmp_path / "app.sqlite"
    keeper = make_db(db)
    try:
        g = Gorde.from_file(sqlite_config(tmp_path, repo, state_dir, db))
        g.init_repository("app")
        assert g.run_job("app").status == "ok"
        real = SQLiteDriver.inventory

        def skewed(self: SQLiteDriver, target: RestoreTarget, database: str) -> Inventory:
            inv = real(self, target, database)
            inv.tables["events"] -= 7
            inv.tables.pop("users")
            inv.objects["index"] += 1
            return inv

        monkeypatch.setattr(SQLiteDriver, "inventory", skewed)
        out = g.verify("app", restore=True)
        assert not out.passed
        rows = next(c for c in out.checks if c.method == "row_counts")
        assert not rows.passed and rows.detail
        assert (
            "events: expected 1500, got 1493" in rows.detail
            and "users: expected 501, got missing" in rows.detail
        )
        objs = next(c for c in out.checks if c.method == "object_inventory")
        assert not objs.passed and "index: expected 1, got 2" in (objs.detail or "")
    finally:
        keeper.close()


def test_cli_exit_code_4_on_failed_restore_verification(
    tmp_path: Path, repo: Path, state_dir: Path, cli_env: dict[str, str]
) -> None:
    db = tmp_path / "app.sqlite"
    keeper = make_db(db)
    try:
        cfg = sqlite_config(tmp_path, repo, state_dir, db)
        subprocess.run(
            cli_argv("-c", str(cfg), "init", "app"), env=cli_env, check=True, capture_output=True
        )
        subprocess.run(
            cli_argv("-c", str(cfg), "run", "app"), env=cli_env, check=True, capture_output=True
        )
        ok = subprocess.run(
            cli_argv("-c", str(cfg), "verify", "app", "--restore"),
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert ok.returncode == 0, ok.stderr
        assert "level 3" in ok.stdout
        # corrupt the largest data pack (the dump), leaving the manifest readable
        pack = max(
            (p for p in (repo / "data").rglob("*") if p.is_file()), key=lambda p: p.stat().st_size
        )
        pack.chmod(0o600)
        pack.write_bytes(b"\x00" * pack.stat().st_size)
        bad = subprocess.run(
            cli_argv("-c", str(cfg), "verify", "app", "--restore"),
            env=cli_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad.returncode == ExitCode.VERIFICATION, bad.stderr
    finally:
        keeper.close()


# -- Postgres: scratch instance provisioner ------------------------------------------------


@pytest.mark.postgres
def test_postgres_instance_provisioner(
    tmp_path: Path,
    repo: Path,
    state_dir: Path,
    pg: PgServer,
    pg_fresh: PgServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_postgres import write_cfg

    monkeypatch.setenv("GORDE_TEST_PG_PASSWORD", pg.password)
    monkeypatch.setenv("GORDE_TEST_PG2_PASSWORD", pg_fresh.password)
    cfg = write_cfg(
        tmp_path,
        repo,
        state_dir,
        pg,
        databases="[appdb, otherdb]",
        job_extra=f"""
        verify:
          restore:
            provisioner: instance
            instance: {{host: {pg_fresh.host}, port: {pg_fresh.port}, user: {pg_fresh.user}, password: env:GORDE_TEST_PG2_PASSWORD}}
        """,
    )
    g = Gorde.from_file(cfg)
    g.init_repository("pg")
    assert g.run_job("pg").status == "ok"
    out = g.verify("pg", restore=True)
    assert out.passed and out.level == 3, [c.model_dump() for c in out.checks if not c.passed]
    assert {c.object for c in out.checks if c.level == 3} == {"appdb", "otherdb"}
    leftovers = pg_fresh.psql("SELECT datname FROM pg_database WHERE datname LIKE '%gorde_verify%'")
    assert leftovers == "", f"scratch databases not dropped: {leftovers}"

    from gorde.sources.postgres.driver import PostgresDriver

    real_restore = PostgresDriver.restore
    calls = {"n": 0}

    def flaky(self: PostgresDriver, *args: object, **kwargs: object) -> object:
        calls["n"] += 1
        result = real_restore(self, *args, **kwargs)  # type: ignore[arg-type]
        if calls["n"] == 2:
            raise RuntimeError("simulated failure after the second restore")
        return result

    monkeypatch.setattr(PostgresDriver, "restore", flaky)
    with pytest.raises(RuntimeError):
        g.verify("pg", restore=True)
    leftovers = pg_fresh.psql("SELECT datname FROM pg_database WHERE datname LIKE '%gorde_verify%'")
    assert leftovers == "", f"scratch databases not dropped after failure: {leftovers}"


# -- MySQL: a truncated logical dump has no level-2 check; only execution catches it -----------


@pytest.mark.mysql
@pytest.mark.skipif(sys.platform == "win32", reason="wrapper scripts are POSIX")
def test_mysql_truncated_dump_is_caught_by_restore(
    tmp_path: Path, repo: Path, state_dir: Path, mysql: MyServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_mysql import _wrapper_bin, write_cfg

    monkeypatch.setenv("GORDE_TEST_MYSQL_PASSWORD", "gorde-pw")
    # a mysqldump that silently drops the last 30% of its output and still exits 0
    body = textwrap.dedent(
        """
        if [ "$1" = "--version" ]; then exec "$REAL" "$@"; fi
        out=""
        prev=""
        for a in "$@"; do if [ "$prev" = "--result-file" ]; then out="$a"; fi; prev="$a"; done
        "$REAL" "$@" || exit $?
        size=$(wc -c < "$out")
        keep=$((size * 7 / 10))
        head -c "$keep" "$out" > "$out.part" && mv "$out.part" "$out"
        exit 0
        """
    )
    wrap = _wrapper_bin(tmp_path, mysql.bin_dir, "mysqldump", body, "mysql")
    root = Path(tempfile.mkdtemp(prefix="gorde-vfy-", dir=scratch_dir()))
    fresh = mysql_server.start("mysql", root)
    try:
        monkeypatch.setenv("GORDE_TEST_MYSQL2_PASSWORD", fresh.password)
        cfg = write_cfg(
            tmp_path,
            repo,
            state_dir,
            mysql,
            databases="[shop]",
            bin_dir=wrap,
            job_extra=f"""
            verify:
              restore:
                provisioner: instance
                instance: {{host: {fresh.host}, port: {fresh.port}, user: {fresh.user}, password: env:GORDE_TEST_MYSQL2_PASSWORD}}
            """,
        )
        g = Gorde.from_file(cfg)
        g.init_repository("my")
        result = g.run_job("my")
        assert result.status == "ok", "the truncation is silent: run cannot know"
        m = g.snapshots("my", with_manifest=True)[0].manifest
        assert m is not None and m.max_verified_level() == 1
        plain = g.verify("my")
        assert plain.passed and plain.level == 1, (
            "sha256 matches the truncated file: levels 1-2 cannot see this"
        )
        out = g.verify("my", restore=True)
        assert not out.passed
        failed = [c for c in out.checks if not c.passed]
        assert failed and failed[0].level == 3 and failed[0].object == "shop"
        assert leftovers_empty(fresh)
    finally:
        fresh.stop()
        shutil.rmtree(root, ignore_errors=True)


def leftovers_empty(server: MyServer) -> bool:
    return (
        server.sql(
            "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME LIKE '%gorde_verify%'"
        )
        == ""
    )


# -- container provisioner -------------------------------------------------------------------


@pytest.mark.postgres
def test_postgres_container_provisioner_and_teardown_on_signal(
    tmp_path: Path,
    repo: Path,
    state_dir: Path,
    pg: PgServer,
    cli_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_postgres import write_cfg

    cli = container_cli("auto")
    if cli is None:
        pytest.skip("no container runtime")
    monkeypatch.setenv("GORDE_TEST_PG_PASSWORD", pg.password)
    # no image configured: the default follows the backup's server major
    cfg = write_cfg(tmp_path, repo, state_dir, pg, databases="[otherdb]")
    g = Gorde.from_file(cfg)
    g.init_repository("pg")
    assert g.run_job("pg").status == "ok"
    out = g.verify("pg", restore=True)
    assert out.passed and out.level == 3, [c.model_dump() for c in out.checks if not c.passed]
    assert _gorde_containers(cli) == []

    env = dict(cli_env, GORDE_TEST_PG_PASSWORD=pg.password)
    proc = subprocess.Popen(
        cli_argv("-c", str(cfg), "--log-format", "json", "verify", "pg", "--restore"),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 120
    while time.time() < deadline and not _gorde_containers(cli):
        time.sleep(0.5)
    assert _gorde_containers(cli), "container never appeared"
    proc.terminate()
    _, err = proc.communicate(timeout=120)
    assert proc.returncode == ExitCode.INTERRUPTED, err
    deadline = time.time() + 60
    while time.time() < deadline and _gorde_containers(cli):
        time.sleep(0.5)
    assert _gorde_containers(cli) == [], "throwaway container must be torn down on SIGTERM"
    logs = [json.loads(ln) for ln in err.splitlines() if ln.startswith("{")]
    assert any(r["message"] == "verify target removed" for r in logs)


def _gorde_containers(cli: list[str]) -> list[str]:
    listing = subprocess.run(
        [*cli, "ls", "-a"] if cli[0].endswith("container") else [*cli, "ps", "-a"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return [ln.split()[0] for ln in listing.splitlines() if "gorde-verify-" in ln]


@pytest.mark.mssql
@pytest.mark.skipif(
    sys.platform == "win32", reason="Docker on Windows runners cannot run Linux images"
)
def test_mssql_container_provisioner(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: object
) -> None:
    from tests.mssql_server import MsServer
    from tests.test_mssql import write_cfg

    assert isinstance(mssql, MsServer)
    if container_cli("auto") is None:
        pytest.skip("no container runtime")
    os.environ["GORDE_TEST_MSSQL_PASSWORD"] = mssql.password or ""
    try:
        g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, mssql, databases="[hr]"))
        g.init_repository("ms")
        assert g.run_job("ms").status == "ok"
        out = g.verify("ms", restore=True)
        assert out.passed and out.level == 3, [c.model_dump() for c in out.checks if not c.passed]
    finally:
        os.environ.pop("GORDE_TEST_MSSQL_PASSWORD", None)


def test_sqlite_verify_target_is_a_real_restore(
    tmp_path: Path, repo: Path, state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison must read the restored file, not the source."""
    from gorde.sources.sqlite.driver import SQLiteDriver

    db = tmp_path / "app.sqlite"
    keeper = make_db(db)
    try:
        g = Gorde.from_file(sqlite_config(tmp_path, repo, state_dir, db))
        g.init_repository("app")
        assert g.run_job("app").status == "ok"
        seen: list[Path] = []
        real = SQLiteDriver.inventory

        def spy(self: SQLiteDriver, target: RestoreTarget, database: str) -> Inventory:
            assert target.path is not None
            seen.append(target.path)
            return real(self, target, database)

        monkeypatch.setattr(SQLiteDriver, "inventory", spy)
        # mutate the source after the backup: the verification must still pass against the restore
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM events WHERE id % 2 = 0")
        conn.commit()
        conn.close()
        assert g.verify("app", restore=True).passed
        assert seen and seen[0] != db and not seen[0].exists()
    finally:
        keeper.close()


def test_default_images_follow_server_version() -> None:
    from gorde.core.provision import default_image

    assert default_image("postgres", None, "17.11 (Homebrew)") == "postgres:17"
    assert default_image("mysql", "mysql", "8.0.36") == "mysql:8.0"
    assert default_image("mysql", "mariadb", "11.8.9") == "mariadb:11.8"
    assert (
        default_image("mssql", "linux", "16.0.4265.3")
        == "mcr.microsoft.com/mssql/server:2022-latest"
    )
    assert default_image("mssql", "linux", "15.0.4") == "mcr.microsoft.com/mssql/server:2019-latest"
    assert default_image("sqlite", None, "3.45") is None
