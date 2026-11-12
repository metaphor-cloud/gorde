from __future__ import annotations

import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from gorde.core.errors import ExitCode, SourceError
from gorde.restic.client import Restic
from gorde.sdk import Gorde
from gorde.sources.base import RestoreTarget
from tests.pg_server import PgServer

pytestmark = [pytest.mark.restic, pytest.mark.postgres]


def write_cfg(
    tmp_path: Path,
    repo: Path,
    state_dir: Path,
    pg: PgServer,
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
              pg:
                engine: postgres
                host: {pg.host}
                port: {pg.port}
                user: {pg.user}
                password: env:GORDE_TEST_PG_PASSWORD
                databases: {databases}
                bin_dir: {bin_dir or pg.bin_dir}
{textwrap.indent(textwrap.dedent(source_extra), " " * 16)}
            repositories:
              main:
                url: {repo}
                password: env:GORDE_TEST_RESTIC_PASSWORD
            jobs:
              pg:
                source: pg
                repository: main
                staging: {staging}
                retention: {{keep_last: 3}}
{textwrap.indent(textwrap.dedent(job_extra), " " * 16)}
            """
        )
    )
    return cfg


@pytest.fixture(autouse=True)
def _pg_password(monkeypatch: pytest.MonkeyPatch, pg: PgServer) -> None:
    monkeypatch.setenv("GORDE_TEST_PG_PASSWORD", pg.password)


def pg_inventory(server: PgServer, database: str) -> tuple[dict[str, int], dict[str, int]]:
    from gorde.sources.postgres.conn import (
        OBJECTS_SQL,
        ROWCOUNT_SQL,
        parse_objects,
        parse_rowcounts,
    )

    objects = parse_objects(
        [ln.split("|") for ln in server.psql(OBJECTS_SQL, database).splitlines()]
    )
    tables = parse_rowcounts(
        [ln.split("|") for ln in server.psql(ROWCOUNT_SQL, database).splitlines()]
    )
    return objects, tables


def test_doctor_plan_and_staged_backup(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer
) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, pg))
    g.init_repository("pg")
    report = g.doctor("pg")
    assert report.ok, [c.detail for c in report.checks if c.failed]
    names = {c.name for c in report.checks}
    assert "source:pg:postgres:connect" in names and "source:pg:postgres:client_version" in names

    plan = g.plan("pg")
    assert plan.databases == ["appdb", "otherdb", "postgres"]
    assert [a.object for a in plan.artifacts] == ["globals", "appdb", "otherdb", "postgres"]
    assert plan.artifacts[1].filename == "pg__appdb.pgdump"
    assert plan.consistency == "repeatable_read_snapshot" and not plan.cluster_consistent
    assert plan.estimated_bytes and plan.estimated_bytes > 1 << 20

    result = g.run_job("pg")
    assert result.status == "ok", result.error
    m = g.snapshots("pg", with_manifest=True)[0].manifest
    assert m is not None
    assert m.dump_format == "pg_custom" and m.staging == "always"
    assert m.client_tool == "pg_dump" and m.client_version and m.server_version
    assert m.max_verified_level() == 2
    for argv in m.argv:
        assert pg.password not in " ".join(argv)
    dump_argvs = [a for a in m.argv if a[0].endswith("pg_dump")]
    assert len(dump_argvs) == 3
    for argv in dump_argvs:
        assert "-Z" in argv and argv[argv.index("-Z") + 1] == "0", argv
        assert any(x.startswith("--snapshot=") for x in argv)
    assert m.restore_hints["globals_artifact"] == "pg__globals.sql"
    assert "lsn" in m.pitr["appdb"] and "snapshot" in m.pitr["appdb"]
    appdb = next(d for d in m.databases if d.name == "appdb")
    assert appdb.tables == {"inventory.items": 1000, "public.customers": 250}
    assert appdb.objects and appdb.objects["view"] == 1 and appdb.objects["function"] == 1
    assert pg_inventory(pg, "appdb") == (appdb.objects, appdb.tables)


def test_restore_into_fresh_instance_matches(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer, pg_fresh: PgServer
) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, pg, databases="[appdb, otherdb]"))
    g.init_repository("pg")
    assert g.run_job("pg").status == "ok"
    target = RestoreTarget(
        host=pg_fresh.host, port=pg_fresh.port, user=pg_fresh.user, password=pg_fresh.password
    )
    dry = g.restore("pg", target=target, dry_run=True)
    assert dry.result.dry_run and any("pg_restore" in c[0] for c in dry.result.commands)
    assert (
        pg_fresh.psql("SELECT count(*) FROM pg_database WHERE datname IN ('appdb','otherdb')")
        == "0"
    )

    out = g.restore("pg", target=target)
    assert sorted(out.result.restored) == ["appdb", "otherdb"]
    for db in ("appdb", "otherdb"):
        assert pg_inventory(pg_fresh, db) == pg_inventory(pg, db), db
    # globals came along: roles and ownership survive
    assert (
        pg_fresh.psql("SELECT count(*) FROM pg_roles WHERE rolname IN ('app_owner','readonly')")
        == "2"
    )
    assert (
        pg_fresh.psql("SELECT tableowner FROM pg_tables WHERE tablename = 'items'", "appdb")
        == "app_owner"
    )
    assert pg_fresh.psql("SELECT public.item_count()", "appdb") == "1000"

    with pytest.raises(SourceError) as ei:
        g.restore("pg", target=target, databases=["appdb"])
    assert ei.value.reason == "target_exists"
    pg_fresh.psql("DELETE FROM inventory.items WHERE id <= 10", "appdb")
    out = g.restore("pg", target=target, databases=["appdb"], force=True)
    assert (
        out.result.restored == ["appdb"]
        and out.result.notes
        and "dropped existing appdb" in out.result.notes[-1]
    )
    assert pg_inventory(pg_fresh, "appdb") == pg_inventory(pg, "appdb")

    renamed = g.restore(
        "pg",
        target=RestoreTarget(
            host=pg_fresh.host,
            port=pg_fresh.port,
            user=pg_fresh.user,
            password=pg_fresh.password,
            database="appdb_copy",
        ),
        databases=["appdb"],
    )
    assert renamed.result.restored == ["appdb_copy"]
    assert pg_inventory(pg_fresh, "appdb_copy")[1] == pg_inventory(pg, "appdb")[1]
    with pytest.raises(SourceError) as ei:
        g.restore("pg", target=RestoreTarget(host=pg_fresh.host, port=pg_fresh.port, database="x"))
    assert ei.value.reason == "rename_needs_single_database"


def test_stream_mode_and_dedup(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer, pg_fresh: PgServer
) -> None:
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, pg, staging="never", databases="[appdb]")
    )
    g.init_repository("pg")
    r1 = g.run_job("pg")
    assert r1.status == "ok", r1.error
    m = g.snapshots("pg", with_manifest=True)[0].manifest
    assert m is not None and m.staging == "never"
    assert [a.object for a in m.artifacts] == ["globals", "appdb"]
    assert all(a.snapshot_id for a in m.artifacts)
    assert m.databases[0].tables == {"inventory.items": 1000, "public.customers": 250}
    with Restic.open(g.config.repositories["main"]) as r:
        before = r.stats(mode="raw-data")["total_size"]
        arts = r.snapshots(tags=["gorde-artifact", "job:pg"])
        assert {Path(a.paths[0]).name for a in arts} == {"pg__globals.sql", "pg__appdb.pgdump"}
    r2 = g.run_job("pg")
    assert r2.status == "ok"
    with Restic.open(g.config.repositories["main"]) as r:
        after = r.stats(mode="raw-data")["total_size"]
    assert after - before < 64 << 10, (
        f"unchanged data added {after - before} bytes: compression or filename instability"
    )
    v = g.verify("pg")
    assert v.passed and v.level == 2
    out = g.restore(
        "pg",
        target=RestoreTarget(
            host=pg_fresh.host, port=pg_fresh.port, user=pg_fresh.user, password=pg_fresh.password
        ),
    )
    assert out.result.restored == ["appdb"]
    assert pg_inventory(pg_fresh, "appdb") == pg_inventory(pg, "appdb")


def test_staged_dedup(tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, pg, databases="[otherdb]"))
    g.init_repository("pg")
    g.run_job("pg")
    with Restic.open(g.config.repositories["main"]) as r:
        before = r.stats(mode="raw-data")["total_size"]
    g.run_job("pg")
    with Restic.open(g.config.repositories["main"]) as r:
        after = r.stats(mode="raw-data")["total_size"]
    assert after - before < 64 << 10, f"unchanged data added {after - before} bytes"


def test_directory_format_parallel(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer, pg_fresh: PgServer
) -> None:
    g = Gorde.from_file(
        write_cfg(
            tmp_path,
            repo,
            state_dir,
            pg,
            databases="[appdb]",
            source_extra="format: directory",
            job_extra="parallel: 2",
        )
    )
    g.init_repository("pg")
    result = g.run_job("pg")
    assert result.status == "ok", result.error
    m = g.snapshots("pg", with_manifest=True)[0].manifest
    assert m is not None
    files = [a.path for a in m.artifacts if a.object == "appdb"]
    assert any(p.endswith("toc.dat") for p in files) and len(files) > 2
    assert m.max_verified_level() == 2
    out = g.restore(
        "pg",
        target=RestoreTarget(
            host=pg_fresh.host, port=pg_fresh.port, user=pg_fresh.user, password=pg_fresh.password
        ),
    )
    assert out.result.restored == ["appdb"]
    assert pg_inventory(pg_fresh, "appdb") == pg_inventory(pg, "appdb")


def test_compression_and_reserved_extra_args(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer
) -> None:
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, pg, source_extra="extra_args: ['-Z', '6']")
    )
    with pytest.raises(SourceError) as ei:
        g.plan("pg")
    assert ei.value.reason == "compression_flag"
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, pg, source_extra="extra_args: ['--compress=zstd']")
    )
    with pytest.raises(SourceError):
        g.plan("pg")
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, pg, source_extra="extra_args: ['-f', '/tmp/x']")
    )
    with pytest.raises(SourceError) as ei:
        g.plan("pg")
    assert ei.value.reason == "extra_args_reserved"


def test_missing_database_named(tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, pg, databases="[appdb, nosuch]"))
    with pytest.raises(SourceError) as ei:
        g.plan("pg")
    assert ei.value.reason == "database_missing" and ei.value.data["missing"] == ["nosuch"]


def _wrapper_bin(tmp_path: Path, real: Path, name: str, body: str) -> Path:
    """A bin dir where every tool links to the real one except `name`, which runs `body`."""
    d = tmp_path / "wrapbin"
    d.mkdir(exist_ok=True)
    for tool in ("pg_dump", "pg_dumpall", "pg_restore", "psql"):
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
def test_old_client_is_refused_in_preflight(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer
) -> None:
    wrap = _wrapper_bin(
        tmp_path,
        pg.bin_dir,
        "pg_dump",
        'if [ "$1" = "--version" ]; then echo "pg_dump (PostgreSQL) 12.4"; exit 0; fi\nexec "$REAL" "$@"',
    )
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, pg, databases="[otherdb]", bin_dir=wrap)
    )
    g.init_repository("pg")
    report = g.doctor("pg")
    assert not report.ok
    assert [c.reason for c in report.checks if c.failed] == ["client_older_than_server"]
    result = g.run_job("pg")
    assert result.exit_code == ExitCode.PREFLIGHT and result.reason == "client_older_than_server"
    assert g.snapshots("pg") == []


@pytest.mark.skipif(sys.platform == "win32", reason="wrapper scripts are POSIX")
def test_newer_client_warns_that_restores_need_its_version(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer
) -> None:
    wrap = _wrapper_bin(
        tmp_path,
        pg.bin_dir,
        "pg_dump",
        'if [ "$1" = "--version" ]; then echo "pg_dump (PostgreSQL) 99.1"; exit 0; fi\nexec "$REAL" "$@"',
    )
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, pg, databases="[otherdb]", bin_dir=wrap)
    )
    g.init_repository("pg")
    report = g.doctor("pg")
    assert report.ok
    [check] = [c for c in report.checks if c.name.endswith(":postgres:client_version")]
    assert check.status == "warn" and check.reason == "client_newer_than_server"
    assert "bin_dir" in check.detail


@pytest.mark.skipif(sys.platform == "win32", reason="wrapper scripts are POSIX")
def test_interrupted_dump_leaves_no_successful_snapshot(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer
) -> None:
    # pg_dump writes part of its output then dies, staged and streamed
    body = textwrap.dedent(
        """
        if [ "$1" = "--version" ]; then exec "$REAL" "$@"; fi
        out=""
        prev=""
        for a in "$@"; do if [ "$prev" = "-f" ]; then out="$a"; fi; prev="$a"; done
        if [ -n "$out" ]; then
          "$REAL" "$@" || exit $?
          head -c 2000 "$out" > "$out.part" && mv "$out.part" "$out"
          kill -TERM $$
        else
          "$REAL" "$@" | head -c 2000
          kill -TERM $$
        fi
        """
    )
    wrap = _wrapper_bin(tmp_path, pg.bin_dir, "pg_dump", body)
    g = Gorde.from_file(
        write_cfg(tmp_path, repo, state_dir, pg, databases="[otherdb]", bin_dir=wrap)
    )
    g.init_repository("pg")
    result = g.run_job("pg")
    assert result.status == "failed" and result.exit_code == ExitCode.SOURCE
    assert result.reason == "pg_dump_failed"
    assert g.snapshots("pg") == []
    assert list((state_dir / "staging").iterdir()) == []

    g2 = Gorde.from_file(
        write_cfg(
            tmp_path, repo, state_dir, pg, databases="[otherdb]", bin_dir=wrap, staging="never"
        )
    )
    result = g2.run_job("pg")
    assert result.status == "failed"
    assert g2.snapshots("pg") == []
    with Restic.open(g2.config.repositories["main"]) as r:
        assert r.snapshots(tags=["gorde-artifact", "object:otherdb"]) == [], (
            "partial artifact snapshot must be forgotten"
        )


@pytest.mark.skipif(sys.platform == "win32", reason="wrapper scripts are POSIX")
def test_password_never_in_process_list(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer
) -> None:
    body = textwrap.dedent(
        """
        if [ "$1" = "--version" ]; then exec "$REAL" "$@"; fi
        ps -axo command > "$GORDE_TEST_PS_OUT"
        env > "$GORDE_TEST_ENV_OUT"
        exec "$REAL" "$@"
        """
    )
    wrap = _wrapper_bin(tmp_path, pg.bin_dir, "pg_dump", body)
    ps_out = tmp_path / "ps.txt"
    env_out = tmp_path / "env.txt"
    os.environ["GORDE_TEST_PS_OUT"] = str(ps_out)
    os.environ["GORDE_TEST_ENV_OUT"] = str(env_out)
    try:
        g = Gorde.from_file(
            write_cfg(tmp_path, repo, state_dir, pg, databases="[otherdb]", bin_dir=wrap)
        )
        g.init_repository("pg")
        assert g.run_job("pg").status == "ok"
    finally:
        os.environ.pop("GORDE_TEST_PS_OUT")
        os.environ.pop("GORDE_TEST_ENV_OUT")
    assert ps_out.exists()
    ps = [ln for ln in ps_out.read_text(encoding="utf-8").splitlines() if str(wrap) in ln]
    assert ps and not any(pg.password in ln for ln in ps)
    env = env_out.read_text(encoding="utf-8")
    assert "PGPASSWORD=" not in env
    assert "PGPASSFILE=" in env
    pgpass = Path(
        next(ln.split("=", 1)[1] for ln in env.splitlines() if ln.startswith("PGPASSFILE="))
    )
    assert not pgpass.exists(), "credential file must be removed after the run"


def test_prune_end_to_end(tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, pg, databases="[otherdb]"))
    g.init_repository("pg")
    ids = [g.run_job("pg").snapshot_id or "" for _ in range(4)]
    out = g.prune("pg")
    assert out.pruned and out.remove == [ids[0][:8]]
    assert [i.snapshot.id for i in g.snapshots("pg")] == ids[1:]
    with Restic.open(g.config.repositories["main"]) as r:
        assert "no errors were found" in r.check().lower()


def test_cli_end_to_end(
    tmp_path: Path, repo: Path, state_dir: Path, pg: PgServer, cli_env: dict[str, str]
) -> None:
    from tests.conftest import cli_argv

    cfg = write_cfg(tmp_path, repo, state_dir, pg, databases="[otherdb]")
    env = dict(cli_env, GORDE_TEST_PG_PASSWORD=pg.password)
    for args in (
        ["init", "pg"],
        ["doctor", "pg"],
        ["plan", "pg"],
        ["run", "pg"],
        ["verify", "pg"],
        ["snapshots", "--manifest"],
        ["prune", "pg", "--dry-run"],
    ):
        proc = subprocess.run(
            cli_argv("-c", str(cfg), *args), capture_output=True, text=True, env=env, check=False
        )
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
