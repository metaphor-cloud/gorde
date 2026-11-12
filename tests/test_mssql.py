from __future__ import annotations

import os
import stat
import subprocess
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from gorde.core.errors import ConfigError, ExitCode, SourceError
from gorde.restic.client import Restic
from gorde.sdk import Gorde
from gorde.sources.base import RestoreTarget
from tests import mssql_server
from tests.mssql_server import MsServer

pytestmark = [pytest.mark.restic, pytest.mark.mssql]


def write_cfg(
    tmp_path: Path,
    repo: Path,
    state_dir: Path,
    server: MsServer,
    *,
    databases: str = "all",
    source_extra: str = "",
    job_extra: str = "",
    bin_dir: Path | None = None,
    job: str = "ms",
) -> Path:
    auth = (
        "integrated_auth: true"
        if server.integrated
        else f"user: {server.user}\n{' ' * 16}password: env:GORDE_TEST_MSSQL_PASSWORD"
    )
    cfg = tmp_path / f"gorde-{job}.yaml"
    cfg.write_text(
        textwrap.dedent(
            f"""
            lock_dir: '{state_dir / "locks"}'
            staging_path: '{server.staging_root}'
            sources:
              ms:
                engine: mssql
                host: '{server.host}'
                port: {server.port if server.port else "null"}
                {auth}
                trust_server_certificate: true
                databases: {databases}
                server_staging_path: '{server.server_staging}'
                staging_mode: "0777"
                staging_acl_grant: '*S-1-1-0'
            {{source_extra}}
            repositories:
              main:
                url: '{repo}'
                password: env:GORDE_TEST_RESTIC_PASSWORD
            jobs:
              {job}:
                source: ms
                repository: main
                retention: {{keep_last: 3}}
            {{job_extra}}
            """
        )
        .replace(
            "{source_extra}",
            textwrap.indent(textwrap.dedent(source_extra), "    ") if source_extra else "",
        )
        .replace(
            "{job_extra}", textwrap.indent(textwrap.dedent(job_extra), "    ") if job_extra else ""
        )
    )
    if bin_dir is not None:
        text = cfg.read_text(encoding="utf-8").replace(
            "    staging_acl_grant: '*S-1-1-0'\n",
            f"    staging_acl_grant: '*S-1-1-0'\n    bin_dir: {bin_dir}\n",
        )
        cfg.write_text(text, encoding="utf-8")
    return cfg


@pytest.fixture(autouse=True)
def _password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GORDE_TEST_MSSQL_PASSWORD", mssql_server.SA_PASSWORD)


@pytest.fixture
def fresh(mssql: MsServer) -> Iterator[MsServer]:
    """A second empty server sharing the same staging directory."""
    server = mssql_server.start(mssql.staging_root)
    try:
        yield server
    finally:
        server.stop()


def inventory(server: MsServer, database: str) -> tuple[dict[str, int], dict[str, int]]:
    from gorde.sources.mssql.driver import OBJECTS_SQL, ROWCOUNT_SQL

    objects = {
        k: int(v)
        for k, v in (ln.split("\t") for ln in server.sql(OBJECTS_SQL, database).splitlines())
    }
    tables = {
        k: int(v)
        for k, v in (ln.split("\t") for ln in server.sql(ROWCOUNT_SQL, database).splitlines())
    }
    return objects, tables


def target_for(server: MsServer) -> RestoreTarget:
    return RestoreTarget(
        host=server.host,
        port=server.port,
        user=server.user,
        password=server.password,
        options={
            "server_staging_path": server.server_staging,
            "integrated_auth": server.integrated,
        },
    )


def test_differential_is_not_configurable(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer
) -> None:
    with pytest.raises(ConfigError) as ei:
        Gorde.from_file(
            write_cfg(tmp_path, repo, state_dir, mssql, source_extra="backup_type: differential")
        )
    assert "backup_type" in ei.value.message


def test_doctor_plan_and_full_backup(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer
) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, mssql))
    g.init_repository("ms")
    report = g.doctor("ms")
    assert report.ok, [c.detail for c in report.checks if c.failed]
    by_name = {c.name: c for c in report.checks}
    assert by_name["source:ms:mssql:staging"].status == "ok"
    # every preflight probes a fresh directory and removes it, so a repeat cannot hit a stale one
    assert g.doctor("ms").ok
    assert list(Path(mssql.staging_root).glob(".gorde-mssql-probe*")) == []

    plan = g.plan("ms")
    assert plan.databases == ["hr", "shop"]
    assert plan.dump_format == "mssql_native_full" and plan.consistency == "native_backup"
    assert (
        plan.capabilities["supports_stream"] is False
        and plan.capabilities["requires_local_execution"] is True
    )
    assert plan.staging == "always"
    assert [a.filename for a in plan.artifacts] == ["ms__hr.bak", "ms__shop.bak"]

    result = g.run_job("ms")
    assert result.status == "ok", result.error
    m = g.snapshots("ms", with_manifest=True)[0].manifest
    assert m is not None
    assert m.max_verified_level() == 2
    assert {v.method for v in m.verification if v.level == 2} == {
        "RESTORE VERIFYONLY WITH CHECKSUM"
    }
    for argv in m.argv:
        sql = argv[-1]
        assert (
            "COPY_ONLY" in sql
            and "CHECKSUM" in sql
            and "NO_COMPRESSION" in sql
            and "TO DISK" in sql
        )
        assert mssql_server.SA_PASSWORD not in sql
    shop = next(d for d in m.databases if d.name == "shop")
    assert shop.tables == {"dbo.audit": 1, "sales.orders": 100, "sales.products": 10}
    assert shop.objects is not None
    assert (
        shop.objects["USER_TABLE"] == 3
        and shop.objects["VIEW"] == 1
        and shop.objects["SQL_STORED_PROCEDURE"] == 1
        and shop.objects["SQL_SCALAR_FUNCTION"] == 1
    )
    assert inventory(mssql, "shop") == (shop.objects, shop.tables)
    coords = m.pitr["shop"]
    assert coords["backup_type"] == "full" and coords["is_copy_only"] == "1"
    assert (
        coords["first_lsn"].isdigit()
        and coords["last_lsn"].isdigit()
        and coords["recovery_model"] == "FULL"
    )
    assert m.restore_hints["server_staging_path"] == mssql.server_staging
    assert list(Path(mssql.staging_root).glob("ms/*")) == [], "staging dir must be cleaned up"


def test_restore_into_fresh_instance(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer, fresh: MsServer
) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, mssql, databases="[shop, hr]"))
    g.init_repository("ms")
    assert g.run_job("ms").status == "ok"
    target = target_for(fresh)
    dry = g.restore("ms", target=target, dry_run=True)
    assert dry.result.dry_run and all("RESTORE DATABASE" in c[-1] for c in dry.result.commands)
    out = g.restore("ms", target=target)
    assert sorted(out.result.restored) == ["hr", "shop"]
    for db in ("shop", "hr"):
        assert inventory(fresh, db) == inventory(mssql, db), db
    assert fresh.sql("SELECT dbo.double_it(21)", "shop") == "42"
    assert (
        fresh.sql("SELECT CONVERT(varchar(16), data, 2) FROM sales.products WHERE id = 1", "shop")
        == "DEADBEEF"
    )
    with pytest.raises(SourceError) as ei:
        g.restore("ms", target=target, databases=["shop"])
    assert ei.value.reason == "target_exists"
    fresh.sql("DELETE TOP (7) FROM sales.orders", "shop")
    out = g.restore("ms", target=target, databases=["shop"], force=True)
    assert out.result.notes and "dropped existing shop" in out.result.notes[-1]
    assert inventory(fresh, "shop") == inventory(mssql, "shop")
    renamed_target = target_for(fresh)
    renamed_target.database = "shop_copy"
    renamed = g.restore("ms", target=renamed_target, databases=["shop"])
    assert renamed.result.restored == ["shop_copy"]
    assert inventory(fresh, "shop_copy")[1] == inventory(mssql, "shop")[1]


def test_log_backup_requires_full_recovery_and_a_base(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer
) -> None:
    g = Gorde.from_file(
        write_cfg(
            tmp_path,
            repo,
            state_dir,
            mssql,
            databases="[hr]",
            source_extra="backup_type: log",
            job="mslog",
        )
    )
    g.init_repository("mslog")
    with pytest.raises(SourceError) as ei:
        g.plan("mslog")
    assert ei.value.reason == "recovery_model_simple"
    result = g.run_job("mslog")
    assert result.exit_code == ExitCode.PREFLIGHT and result.reason == "recovery_model_simple"

    mssql.sql("CREATE DATABASE fresh_full; ALTER DATABASE fresh_full SET RECOVERY FULL;")
    try:
        g = Gorde.from_file(
            write_cfg(
                tmp_path,
                repo,
                state_dir,
                mssql,
                databases="[fresh_full]",
                source_extra="backup_type: log",
                job="mslog2",
            )
        )
        g.init_repository("mslog2")
        with pytest.raises(SourceError) as ei:
            g.plan("mslog2")
        assert ei.value.reason == "no_full_backup_base"
    finally:
        mssql.sql("DROP DATABASE fresh_full")


def test_gorde_never_disturbs_the_customers_chain(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer, fresh: MsServer
) -> None:
    """Customer full -> gorde copy-only full -> customer differential; the customer's chain must
    still restore. Then customer log -> gorde copy-only log -> customer log; likewise."""
    cust = mssql.staging_root / "customer"
    cust.mkdir(exist_ok=True)
    os.chmod(cust, 0o777)
    sp = mssql.server_path
    mssql.sql(
        f"BACKUP DATABASE shop TO DISK = N'{sp(cust / 'full.bak')}' WITH INIT, FORMAT, CHECKSUM"
    )
    mssql.sql("INSERT INTO dbo.audit (what) VALUES ('after customer full')", "shop")

    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, mssql, databases="[shop]"))
    g.init_repository("ms")
    assert g.run_job("ms").status == "ok"
    mssql.sql("INSERT INTO dbo.audit (what) VALUES ('after gorde full')", "shop")
    mssql.sql(
        f"BACKUP DATABASE shop TO DISK = N'{sp(cust / 'diff.bak')}' WITH DIFFERENTIAL, INIT, FORMAT, CHECKSUM"
    )

    glog = Gorde.from_file(
        write_cfg(
            tmp_path,
            repo,
            state_dir,
            mssql,
            databases="[shop]",
            source_extra="backup_type: log",
            job="mslog",
        )
    )
    glog.init_repository("mslog")
    mssql.sql(f"BACKUP LOG shop TO DISK = N'{sp(cust / 'log1.trn')}' WITH INIT, FORMAT, CHECKSUM")
    mssql.sql("INSERT INTO dbo.audit (what) VALUES ('after customer log1')", "shop")
    r = glog.run_job("mslog")
    assert r.status == "ok", r.error
    m = glog.snapshots("mslog", with_manifest=True)[0].manifest
    assert (
        m is not None
        and m.dump_format == "mssql_native_log"
        and m.pitr["shop"]["backup_type"] == "log"
        and m.pitr["shop"]["is_copy_only"] == "1"
    )
    mssql.sql("INSERT INTO dbo.audit (what) VALUES ('after gorde log')", "shop")
    mssql.sql(f"BACKUP LOG shop TO DISK = N'{sp(cust / 'log2.trn')}' WITH INIT, FORMAT, CHECKSUM")
    expected_rows = int(mssql.sql("SELECT COUNT(*) FROM dbo.audit", "shop"))

    fsp = fresh.server_path
    data = fresh.sql("SELECT CAST(SERVERPROPERTY('InstanceDefaultDataPath') AS nvarchar(400))")
    moves = f"MOVE 'shop' TO N'{data}cust_shop.mdf', MOVE 'shop_log' TO N'{data}cust_shop_log.ldf'"
    # differential chain: full + diff must restore, proving gorde's copy-only full did not reset the base
    fresh.sql(
        f"RESTORE DATABASE cust_diff FROM DISK = N'{fsp(cust / 'full.bak')}' WITH NORECOVERY, CHECKSUM, {moves.replace('cust_shop', 'cust_diff')}"
    )
    fresh.sql(
        f"RESTORE DATABASE cust_diff FROM DISK = N'{fsp(cust / 'diff.bak')}' WITH RECOVERY, CHECKSUM"
    )
    assert fresh.sql("SELECT COUNT(*) FROM dbo.audit", "cust_diff") == "3"
    # log chain: full + log1 + log2 must restore, proving gorde's copy-only log did not truncate or break it
    fresh.sql(
        f"RESTORE DATABASE cust_log FROM DISK = N'{fsp(cust / 'full.bak')}' WITH NORECOVERY, CHECKSUM, {moves.replace('cust_shop', 'cust_log')}"
    )
    fresh.sql(
        f"RESTORE LOG cust_log FROM DISK = N'{fsp(cust / 'log1.trn')}' WITH NORECOVERY, CHECKSUM"
    )
    fresh.sql(
        f"RESTORE LOG cust_log FROM DISK = N'{fsp(cust / 'log2.trn')}' WITH RECOVERY, CHECKSUM"
    )
    assert int(fresh.sql("SELECT COUNT(*) FROM dbo.audit", "cust_log")) == expected_rows
    # and gorde's own log snapshot refuses a standalone restore, naming the reason
    with pytest.raises(SourceError) as ei:
        glog.restore("mslog", target=target_for(fresh))
    assert ei.value.reason == "log_needs_base"


def test_verifyonly_failure_is_detected(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer
) -> None:
    from gorde.core.credentials import CredentialDir
    from gorde.core.logging import log
    from gorde.core.manifest import ArtifactRecord
    from gorde.core.tools import ToolLocator
    from gorde.sources.base import DriverContext
    from gorde.sources.mssql.driver import MSSQLDriver

    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, mssql, databases="[hr]"))
    scratch = mssql.staging_root / "verify-scratch"
    scratch.mkdir(exist_ok=True)
    os.chmod(scratch, 0o777)
    mssql.sql(
        f"BACKUP DATABASE hr TO DISK = N'{mssql.server_path(scratch / 'hr.bak')}' WITH COPY_ONLY, CHECKSUM, NO_COMPRESSION, INIT, FORMAT"
    )
    good = scratch / "hr.bak"
    bad = scratch / "hr-bad.bak"
    data = bytearray(good.read_bytes())
    data[len(data) // 2 : len(data) // 2 + 4096] = b"\xff" * 4096
    bad.write_bytes(bytes(data))
    os.chmod(bad, 0o644)
    with CredentialDir() as creds:
        drv = MSSQLDriver(
            g.config.sources["ms"],
            DriverContext(
                log=log,
                credentials=creds,
                tools=ToolLocator(),
                job=g.config.jobs["ms"],
                job_name="ms",
                staging_root=mssql.staging_root,
            ),
        )
        ok = drv.verify_artifact(
            good,
            ArtifactRecord(
                path="hr.bak", object="hr", format="mssql_native_full", size_bytes=1, sha256="x"
            ),
        )
        broken = drv.verify_artifact(
            bad,
            ArtifactRecord(
                path="hr-bad.bak", object="hr", format="mssql_native_full", size_bytes=1, sha256="x"
            ),
        )
    assert ok is not None and ok.passed
    assert broken is not None and not broken.passed and broken.detail


def test_dedup_second_full_backup(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer
) -> None:
    g = Gorde.from_file(write_cfg(tmp_path, repo, state_dir, mssql, databases="[hr]"))
    g.init_repository("ms")
    assert g.run_job("ms").status == "ok"
    with Restic.open(g.config.repositories["main"]) as r:
        before = r.stats(mode="raw-data")["total_size"]
    assert g.run_job("ms").status == "ok"
    with Restic.open(g.config.repositories["main"]) as r:
        after = r.stats(mode="raw-data")["total_size"]
    size = g.snapshots("ms", with_manifest=True)[-1].manifest.artifacts[0].size_bytes  # type: ignore[union-attr]
    assert after - before < max(512 << 10, size // 4), (
        f"unchanged database added {after - before} of {size} bytes"
    )


def _wrapper_bin(tmp_path: Path, body: str) -> Path:
    import shutil

    real = shutil.which("sqlcmd")
    assert real
    d = tmp_path / "wrapbin"
    d.mkdir(exist_ok=True)
    target = d / "sqlcmd"
    target.write_text(f"#!/bin/sh\nREAL={real}\n{body}\n", encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IEXEC)
    return d


@pytest.mark.skipif(os.name == "nt", reason="ps inspection is POSIX")
def test_password_never_in_argv(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer
) -> None:
    wrap = _wrapper_bin(
        tmp_path,
        'if [ "$1" = "--version" ]; then exec "$REAL" "$@"; fi\nps -axo command >> "$GORDE_TEST_PS_OUT"\nexec "$REAL" "$@"',
    )
    ps_out = tmp_path / "ps.txt"
    os.environ["GORDE_TEST_PS_OUT"] = str(ps_out)
    try:
        g = Gorde.from_file(
            write_cfg(tmp_path, repo, state_dir, mssql, databases="[hr]", bin_dir=wrap)
        )
        g.init_repository("ms")
        assert g.run_job("ms").status == "ok"
    finally:
        os.environ.pop("GORDE_TEST_PS_OUT")
    lines = [ln for ln in ps_out.read_text(encoding="utf-8").splitlines() if str(wrap) in ln]
    assert lines
    assert not any(mssql_server.SA_PASSWORD in ln for ln in lines)
    assert not any(" -P " in ln for ln in lines)


def test_cli_end_to_end(
    tmp_path: Path, repo: Path, state_dir: Path, mssql: MsServer, cli_env: dict[str, str]
) -> None:
    from tests.conftest import cli_argv

    cfg = write_cfg(tmp_path, repo, state_dir, mssql, databases="[hr]")
    env = dict(cli_env, GORDE_TEST_MSSQL_PASSWORD=mssql_server.SA_PASSWORD)
    for args in (
        ["init", "ms"],
        ["doctor", "ms"],
        ["plan", "ms"],
        ["run", "ms"],
        ["verify", "ms"],
        ["snapshots", "--manifest"],
    ):
        proc = subprocess.run(
            cli_argv("-c", str(cfg), *args), capture_output=True, text=True, env=env, check=False
        )
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
