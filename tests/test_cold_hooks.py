"""P7: cold backups and fail-closed hooks, against a real PostgreSQL service."""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from gorde.core.errors import ExitCode
from gorde.sdk import Gorde
from gorde.sources.base import RestoreTarget
from tests import pg_server
from tests.conftest import ConfigWriter, cli_argv
from tests.pg_server import PgServer

pytestmark = [pytest.mark.restic, pytest.mark.postgres]


@pytest.fixture
def cold_pg(tmp_path: Path) -> PgServer:
    if pg_server.find_pg_bin() is None:
        pytest.skip("no PostgreSQL server binaries")
    server = pg_server.start_pg(tmp_path / "coldpg")
    server.psql("CREATE DATABASE app")
    server.psql(
        "CREATE TABLE t (id serial PRIMARY KEY, v text); INSERT INTO t (v) SELECT 'r' || g FROM generate_series(1, 300) g",
        "app",
    )
    return server


def hooks(
    server: PgServer, tmp_path: Path, *, broken_post: bool = False, noop_pre: bool = False
) -> tuple[Path, Path]:
    pg_ctl = server.bin_dir / "pg_ctl"
    stop = tmp_path / "stop.sh"
    start = tmp_path / "start.sh"
    stop.write_text(
        "#!/bin/sh\nexit 0\n"
        if noop_pre
        else f"#!/bin/sh\nexec {pg_ctl} -D {server.datadir} -m fast -w stop\n",
        encoding="utf-8",
    )
    opts = (
        f"-p {server.port} -c unix_socket_directories='' -c listen_addresses=127.0.0.1 -c fsync=off"
    )
    start.write_text(
        "#!/bin/sh\necho 'start hook deliberately broken' >&2\nexit 1\n"
        if broken_post
        else f'#!/bin/sh\nexec {pg_ctl} -D {server.datadir} -l {server.datadir.parent / "pg.log"} -o "{opts}" -w start\n',
        encoding="utf-8",
    )
    stop.chmod(0o755)
    start.chmod(0o755)
    return stop, start


def cold_cfg(
    tmp_path: Path, repo: Path, state_dir: Path, server: PgServer, stop: Path, start: Path
) -> Path:
    cfg = tmp_path / "cold.yaml"
    cfg.write_text(
        textwrap.dedent(
            f"""
            lock_dir: {state_dir / "locks"}
            staging_path: {state_dir / "staging"}
            sources:
              pg:
                engine: postgres
                host: {server.host}
                port: {server.port}
                user: {server.user}
                password: env:GORDE_TEST_PG_PASSWORD
                bin_dir: {server.bin_dir}
                datadir: {server.datadir}
                connect_timeout: 2
            repositories:
              main: {{url: {repo}, password: env:GORDE_TEST_RESTIC_PASSWORD}}
            jobs:
              cold:
                source: pg
                repository: main
                mode: cold
                pre_hook: "{stop}"
                post_hook: "{start}"
                hook_timeout_seconds: 120
                retention: {{keep_last: 2}}
            """
        ),
        encoding="utf-8",
    )
    return cfg


def test_cold_backup_and_restore(
    tmp_path: Path, repo: Path, state_dir: Path, cold_pg: PgServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GORDE_TEST_PG_PASSWORD", cold_pg.password)
    stop, start = hooks(cold_pg, tmp_path)
    g = Gorde.from_file(cold_cfg(tmp_path, repo, state_dir, cold_pg, stop, start))
    g.init_repository("cold")
    try:
        plan = g.plan("cold")
        assert plan.dump_format == "postgres_datadir" and plan.consistency == "cold"
        result = g.run_job("cold")
        assert result.status == "ok", result.error
        assert cold_pg.psql("SELECT count(*) FROM t", "app") == "300", (
            "the service must be back after the post hook"
        )
        m = g.snapshots("cold", with_manifest=True)[0].manifest
        assert m is not None and m.mode == "cold" and m.consistency == "cold"
        assert any(a.path.endswith("PG_VERSION") for a in m.artifacts)
        assert not any(a.path.endswith("postmaster.pid") for a in m.artifacts)
        assert m.max_verified_level() == 1

        dest = tmp_path / "restored"
        out = g.restore("cold", target=RestoreTarget(path=dest))
        assert out.result.restored == ["datadir"]
        assert (dest / "PG_VERSION").read_text(encoding="utf-8") == (
            cold_pg.datadir / "PG_VERSION"
        ).read_text(encoding="utf-8")
        port = pg_server.free_port()
        proc = subprocess.run(
            [
                str(cold_pg.bin_dir / "pg_ctl"),
                "-D",
                str(dest),
                "-l",
                str(tmp_path / "restored.log"),
                "-o",
                f"-p {port} -c unix_socket_directories='' -c listen_addresses=127.0.0.1",
                "-w",
                "start",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (
            proc.stderr + (tmp_path / "restored.log").read_text(encoding="utf-8")[-2000:]
        )
        try:
            restored = PgServer(
                bin_dir=cold_pg.bin_dir,
                datadir=dest,
                port=port,
                user=cold_pg.user,
                password=cold_pg.password,
            )
            assert restored.psql("SELECT count(*) FROM t", "app") == "300"
        finally:
            subprocess.run(
                [str(cold_pg.bin_dir / "pg_ctl"), "-D", str(dest), "-m", "immediate", "stop"],
                capture_output=True,
                check=False,
            )
    finally:
        cold_pg.stop()


def test_broken_post_hook_is_an_error_not_a_warning(
    tmp_path: Path, repo: Path, state_dir: Path, cold_pg: PgServer, cli_env: dict[str, str]
) -> None:
    stop, start = hooks(cold_pg, tmp_path, broken_post=True)
    cfg = cold_cfg(tmp_path, repo, state_dir, cold_pg, stop, start)
    env = dict(cli_env, GORDE_TEST_PG_PASSWORD=cold_pg.password)
    try:
        subprocess.run(
            cli_argv("-c", str(cfg), "init", "cold"), env=env, check=True, capture_output=True
        )
        proc = subprocess.run(
            cli_argv("-c", str(cfg), "--log-format", "json", "--json", "run", "cold"),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == ExitCode.SOURCE, proc.stderr
        out = json.loads(proc.stdout)
        assert out["status"] == "failed" and out["reason"] == "post_hook_failed"
        assert out["snapshot_id"], (
            "the backup itself was taken; the failed restart is what fails the run"
        )
        logs = [json.loads(ln) for ln in proc.stderr.splitlines() if ln.startswith("{")]
        errors = [r for r in logs if r["level"] == "error"]
        assert any(
            r["message"] == "hook failed" and r["data"]["reason"] == "post_hook_failed"
            for r in errors
        )
        assert any(r["message"] == "service did not come back" for r in errors)
    finally:
        # the service really is down: bring it back for teardown
        subprocess.run(
            [
                str(cold_pg.bin_dir / "pg_ctl"),
                "-D",
                str(cold_pg.datadir),
                "-l",
                str(tmp_path / "pg.log"),
                "-o",
                f"-p {cold_pg.port} -c unix_socket_directories='' -c listen_addresses=127.0.0.1",
                "-w",
                "start",
            ],
            capture_output=True,
            check=False,
        )
        cold_pg.stop()


def test_cold_refuses_a_running_service(
    tmp_path: Path, repo: Path, state_dir: Path, cold_pg: PgServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GORDE_TEST_PG_PASSWORD", cold_pg.password)
    stop, start = hooks(cold_pg, tmp_path, noop_pre=True)
    g = Gorde.from_file(cold_cfg(tmp_path, repo, state_dir, cold_pg, stop, start))
    g.init_repository("cold")
    try:
        result = g.run_job("cold")
        assert result.status == "failed" and result.reason == "cold_service_running"
        assert g.snapshots("cold") == []
        assert cold_pg.psql("SELECT 1") == "1"
    finally:
        cold_pg.stop()


def test_hooks_run_in_online_mode_and_pre_hook_failure_aborts(
    write_config: ConfigWriter, tmp_path: Path
) -> None:
    marker = tmp_path / "post-ran"
    g = Gorde.from_file(write_config(job_extra=f"pre_hook: 'exit 3'\npost_hook: 'touch {marker}'"))
    g.init_repository("nightly")
    result = g.run_job("nightly")
    assert result.status == "failed" and result.reason == "pre_hook_failed"
    assert marker.exists(), "the post hook runs even when the pre hook failed"
    assert g.snapshots("nightly") == []
