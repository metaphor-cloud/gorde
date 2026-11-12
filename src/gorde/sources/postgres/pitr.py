"""PostgreSQL physical base backups, WAL shipping and point-in-time restore."""

from __future__ import annotations

import contextlib
import re
import shutil
import subprocess
import tarfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gorde.core.errors import SourceError
from gorde.core.manifest import ArtifactRecord, DatabaseOutcome, Verification
from gorde.core.naming import artifact_filename
from gorde.core.pitr import Chain
from gorde.sources.base import DumpResult, PlannedArtifact, RestoreResult, RestoreTarget, SourcePlan

if TYPE_CHECKING:
    from gorde.sources.postgres.driver import PostgresDriver

FMT_BASEBACKUP = "pg_basebackup"
FMT_WAL = "pg_wal"
CLUSTER = "cluster"
WAL_NAME_RE = re.compile(
    r"^[0-9A-F]{24}(\.partial)?$|^[0-9A-F]{8}\.history$|^[0-9A-F]{24}\.[0-9A-F]{8}\.backup$"
)
_LABEL_RE = {
    "start_lsn": re.compile(r"START WAL LOCATION: (\S+) \(file ([0-9A-F]{24})\)"),
    "checkpoint_lsn": re.compile(r"CHECKPOINT LOCATION: (\S+)"),
    "start_time": re.compile(r"START TIME: (.+)"),
    "label": re.compile(r"LABEL: (.+)"),
    "timeline": re.compile(r"START TIMELINE: (\d+)"),
}


def parse_backup_label(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    m = _LABEL_RE["start_lsn"].search(text)
    if m:
        out["start_lsn"], out["start_wal_segment"] = m.group(1), m.group(2)
    for key in ("checkpoint_lsn", "start_time", "label"):
        m = _LABEL_RE[key].search(text)
        if m:
            out[key] = m.group(1).strip()
    m = _LABEL_RE["timeline"].search(text)
    if m:
        out["timeline"] = int(m.group(1))
    return out


def backup_label_from_tar(path: Path) -> dict[str, Any]:
    with tarfile.open(path, "r:") as tar:
        try:
            member = tar.getmember("backup_label")
        except KeyError:
            return {}
        fh = tar.extractfile(member)
        return parse_backup_label(fh.read().decode(errors="replace")) if fh else {}


def plan_basebackup(drv: PostgresDriver) -> SourcePlan:
    server = drv.server_version()
    sizes = drv.conn().query(
        "SELECT COALESCE(SUM(pg_database_size(oid)), 0)::text FROM pg_database"
    )
    return SourcePlan(
        databases=[CLUSTER],
        artifacts=[
            PlannedArtifact(
                object=CLUSTER,
                format=FMT_BASEBACKUP,
                filename=artifact_filename(drv.ctx.job_name, CLUSTER, "base.tar"),
            ),
            PlannedArtifact(
                object=CLUSTER,
                format=FMT_BASEBACKUP,
                filename=artifact_filename(drv.ctx.job_name, CLUSTER, "pg_wal.tar"),
            ),
        ],
        dump_format=FMT_BASEBACKUP,
        consistency="physical_base_backup",
        cluster_consistent=True,
        server_version=str(server),
        estimated_bytes=int(sizes[0][0]) if sizes else None,
        notes=[
            "pg_basebackup -Ft -Xstream: the whole cluster, restorable on its own, and the base for WAL replay",
            "a base backup has no per-table row counts; verify --restore is not available for it",
        ],
    )


def dump_basebackup(drv: PostgresDriver, staging: Path, plan: SourcePlan) -> DumpResult:
    work = staging / ".basebackup"
    work.mkdir(mode=0o700)
    argv = [
        drv.conn().tool("pg_basebackup"),
        "-w",
        "-D",
        str(work),
        "-Ft",
        "-Xstream",
        "-c",
        "fast",
        "-l",
        f"gorde:{drv.ctx.job_name}",
        "--no-manifest",
    ]
    argv += drv.cfg.extra_args
    drv.log.debug("client exec", argv=argv)
    proc = subprocess.run(argv, capture_output=True, text=True, env=drv.conn().env(), check=False)
    if proc.returncode != 0:
        err = proc.stderr.strip()
        shutil.rmtree(work, ignore_errors=True)
        drv.log.error("pg_basebackup failed", reason="pg_basebackup_failed", stderr=err[-1000:])
        return DumpResult(
            artifacts=[],
            databases=[
                DatabaseOutcome(
                    name=CLUSTER,
                    status="failed",
                    error=err.splitlines()[-1] if err else str(proc.returncode),
                    reason="pg_basebackup_failed",
                )
            ],
            argv=[argv],
        )
    base, wal = plan.artifacts[0], plan.artifacts[1]
    (work / "base.tar").rename(staging / base.filename)
    (work / "pg_wal.tar").rename(staging / wal.filename)
    shutil.rmtree(work, ignore_errors=True)
    coords = backup_label_from_tar(staging / base.filename)
    with contextlib.suppress(SourceError):
        coords["end_lsn"] = drv.conn().scalar("SELECT pg_current_wal_lsn()::text")
    coords["finished_at"] = datetime.now(UTC).isoformat()
    tool = drv.find_tool("pg_basebackup")
    return DumpResult(
        artifacts=[
            ArtifactRecord(
                path=base.filename, object=CLUSTER, format=FMT_BASEBACKUP, size_bytes=0, sha256=""
            ),
            ArtifactRecord(
                path=wal.filename, object=CLUSTER, format=FMT_BASEBACKUP, size_bytes=0, sha256=""
            ),
        ],
        databases=[DatabaseOutcome(name=CLUSTER, status="ok")],
        argv=[argv],
        server_version=str(drv.server_version()),
        client_tool="pg_basebackup",
        client_version=str(tool.version) if tool.version else None,
        consistency="physical_base_backup",
        pitr={**coords, CLUSTER: coords},
        restore_hints={
            "min_server_version": str(drv.server_version().major),
            "base_tar": base.filename,
            "wal_tar": wal.filename,
        },
    )


def spool_files(spool: Path) -> list[Path]:
    if not spool.is_dir():
        raise SourceError(
            f"wal_spool {spool} is not a directory", reason="wal_spool_missing", path=str(spool)
        )
    files = [
        p
        for p in spool.iterdir()
        if p.is_file() and WAL_NAME_RE.match(p.name) and not p.name.endswith(".partial")
    ]
    return sorted(files, key=lambda p: p.name)


def plan_wal(drv: PostgresDriver) -> SourcePlan:
    spool = drv.cfg.wal_spool
    if spool is None:
        raise SourceError(
            "backup_type: wal needs wal_spool, the directory archive_command copies segments into",
            reason="wal_spool_missing",
        )
    files = spool_files(spool)
    server = drv.server_version()
    return SourcePlan(
        databases=[f.name for f in files],
        artifacts=[PlannedArtifact(object=f.name, format=FMT_WAL, filename=f.name) for f in files],
        dump_format=FMT_WAL,
        consistency="wal_archive",
        cluster_consistent=True,
        server_version=str(server),
        estimated_bytes=sum(f.stat().st_size for f in files),
        notes=[f"{len(files)} WAL file(s) waiting in {spool}"]
        + ([] if files else ["nothing to ship"]),
    )


def dump_wal(drv: PostgresDriver, staging: Path, plan: SourcePlan) -> DumpResult:
    spool = drv.cfg.wal_spool
    assert spool is not None
    artifacts: list[ArtifactRecord] = []
    outcomes: list[DatabaseOutcome] = []
    pitr: dict[str, Any] = {}
    for planned in plan.artifacts:
        src = spool / planned.object
        try:
            shutil.copy2(src, staging / planned.filename)
        except OSError as e:
            drv.log.error(
                "wal segment copy failed",
                reason="wal_copy_failed",
                segment=planned.object,
                error=str(e),
            )
            outcomes.append(
                DatabaseOutcome(
                    name=planned.object, status="failed", error=str(e), reason="wal_copy_failed"
                )
            )
            continue
        artifacts.append(
            ArtifactRecord(
                path=planned.filename,
                object=planned.object,
                format=FMT_WAL,
                size_bytes=0,
                sha256="",
            )
        )
        outcomes.append(DatabaseOutcome(name=planned.object, status="ok"))
        meta: dict[str, Any] = {}
        if re.fullmatch(r"[0-9A-F]{24}", planned.object):
            meta["timeline"] = int(planned.object[:8], 16)
        pitr[planned.object] = meta
    return DumpResult(
        artifacts=artifacts,
        databases=outcomes,
        server_version=str(drv.server_version()),
        client_tool="archive_command",
        consistency="wal_archive",
        pitr=pitr,
        restore_hints={"wal_spool": str(spool)},
    )


def after_wal_snapshot(drv: PostgresDriver, shipped: list[str]) -> None:
    if not drv.cfg.wal_spool_delete or drv.cfg.wal_spool is None:
        return
    for name in shipped:
        with contextlib.suppress(OSError):
            (drv.cfg.wal_spool / name).unlink()
    drv.log.info("shipped WAL segments removed from spool", count=len(shipped))


def restore_pitr(
    drv: PostgresDriver,
    artifacts_dir: Path,
    chain: Chain,
    target: RestoreTarget,
    *,
    force: bool,
    dry_run: bool,
) -> RestoreResult:
    """Lay out a data directory: base tar + pg_wal tar + a WAL archive + recovery config."""
    if target.path is None:
        raise SourceError(
            "point-in-time restore needs --target-path: the new data directory",
            reason="target_required",
        )
    datadir = target.path
    archive = Path(
        str(target.options.get("wal_archive") or datadir.with_name(datadir.name + "_wal_archive"))
    )
    base_m = chain.base_manifest
    base_tar = artifacts_dir / str(base_m.restore_hints["base_tar"])
    wal_tar = artifacts_dir / str(base_m.restore_hints["wal_tar"])
    latest = chain.target.year == 9999
    port = int(target.port or target.options.get("port") or 5432)
    commands = [
        ["tar", "-xf", str(base_tar), "-C", str(datadir)],
        ["tar", "-xf", str(wal_tar), "-C", str(datadir / "pg_wal")],
        ["cp", f"<{len(chain.segments)} WAL files>", str(archive)],
        ["write", str(datadir / "recovery.signal")],
        [
            "append",
            str(datadir / "postgresql.auto.conf"),
            f"restore_command='cp {archive}/%f %p'",
            "recovery_target_time" if not latest else "recovery to end of archive",
            "recovery_target_action='promote'",
            "archive_mode='off'",
        ],
    ]
    notes = [
        f"start the server with: pg_ctl -D {datadir} -o '-p {port}' start ; it replays WAL to the target and promotes",
        "archive_mode is forced off so the restored server never ships WAL into the production spool",
    ]
    if dry_run:
        return RestoreResult(restored=[], commands=commands, notes=notes, dry_run=True)
    if datadir.exists() and any(datadir.iterdir()):
        if not force:
            drv.log.error(
                "restore target exists", reason="target_exists", target=str(datadir), force=False
            )
            raise SourceError(
                f"{datadir} exists and is not empty; pass --force to replace it",
                reason="target_exists",
                target=str(datadir),
            )
        drv.log.warn(
            "removing existing data directory", reason="force_overwrite", target=str(datadir)
        )
        shutil.rmtree(datadir)
    datadir.mkdir(parents=True, exist_ok=True, mode=0o700)
    datadir.chmod(0o700)
    with tarfile.open(base_tar, "r:") as tar:
        tar.extractall(datadir, filter="data")
    (datadir / "pg_wal").mkdir(exist_ok=True, mode=0o700)
    with tarfile.open(wal_tar, "r:") as tar:
        tar.extractall(datadir / "pg_wal", filter="data")
    archive.mkdir(parents=True, exist_ok=True, mode=0o700)
    for seg in chain.segments:
        shutil.copy2(artifacts_dir / seg.path, archive / seg.name)
    (datadir / "recovery.signal").write_text("", encoding="utf-8")
    conf = [
        "",
        "# written by gorde restore --at",
        f"restore_command = 'cp {archive}/%f %p'",
        "recovery_target_action = 'promote'",
        "archive_mode = 'off'",
        f"port = {port}",
        "listen_addresses = '127.0.0.1'",
        "unix_socket_directories = ''",
    ]
    if not latest:
        conf.append(
            f"recovery_target_time = '{chain.target.astimezone(UTC).strftime('%Y-%m-%d %H:%M:%S.%f%z')}'"
        )
        conf.append("recovery_target_inclusive = true")
    with (datadir / "postgresql.auto.conf").open("a") as fh:
        fh.write("\n".join(conf) + "\n")
    drv.log.info(
        "data directory laid out",
        datadir=str(datadir),
        segments=len(chain.segments),
        target=chain.target.isoformat() if not latest else "latest",
    )
    if target.options.get("start"):
        _start_and_wait(drv, datadir, port, notes)
    return RestoreResult(restored=[CLUSTER], commands=commands, notes=notes)


def _start_and_wait(drv: PostgresDriver, datadir: Path, port: int, notes: list[str]) -> None:
    pg_ctl = drv.conn().tool("pg_ctl")
    log = datadir.with_name(datadir.name + ".log")
    proc = subprocess.run(
        [pg_ctl, "-D", str(datadir), "-l", str(log), "-w", "-t", "120", "start"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SourceError(
            f"pg_ctl start failed: {proc.stderr.strip()[-500:]}", reason="pg_start_failed"
        )
    psql = drv.conn().tool("psql")
    deadline = time.time() + 300
    while time.time() < deadline:
        probe = subprocess.run(
            [
                psql,
                "-X",
                "-A",
                "-t",
                "-h",
                "127.0.0.1",
                "-p",
                str(port),
                "-d",
                "postgres",
                "-c",
                "SELECT pg_is_in_recovery()",
            ],
            capture_output=True,
            text=True,
            env=drv.conn().env(),
            check=False,
        )
        if probe.returncode == 0 and probe.stdout.strip() == "f":
            notes.append(f"server started on port {port} and promoted")
            drv.log.info("restored server promoted", port=port)
            return
        time.sleep(1)
    raise SourceError(
        "restored server did not finish recovery within 300s",
        reason="pg_recovery_timeout",
        log=str(log),
    )


def verify_tar(path: Path, artifact: ArtifactRecord) -> Verification:
    """Level 2 for a base backup: the tar parses end to end and holds the expected files."""
    try:
        with tarfile.open(path, "r:") as tar:
            names = tar.getnames()
    except (tarfile.TarError, OSError) as e:
        return Verification(
            level=2, passed=False, method="tar listing", object=artifact.object, detail=str(e)
        )
    expect = "backup_label" if artifact.path.endswith("base.tar") else None
    ok = expect is None or expect in names
    return Verification(
        level=2,
        passed=ok,
        method="tar listing",
        object=artifact.object,
        detail=f"{len(names)} members" if ok else f"{expect} missing from {artifact.path}",
    )
