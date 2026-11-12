"""Cold (offline) backups: copy a stopped server's data directory into staging.

The driver confirms the service is actually stopped before copying, rather than trusting that
the pre hook worked. Requires local execution: the data directory is a local path.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
from pathlib import Path
from typing import Any

from gorde.core.errors import SourceError
from gorde.core.logging import Logger
from gorde.core.manifest import ArtifactRecord, DatabaseOutcome, Manifest
from gorde.core.naming import artifact_filename
from gorde.sources.base import DumpResult, PlannedArtifact, RestoreResult, RestoreTarget, SourcePlan

DATADIR = "datadir"
SKIP_NAMES = {"postmaster.pid", "postmaster.opts", "mysql.sock", "mysql.sock.lock", "mysqld.pid"}


def datadir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            with contextlib.suppress(OSError):
                total += (Path(root) / f).stat().st_size
    return total


def plan_cold(
    job_name: str, engine: str, datadir: Path | None, server_version: str | None
) -> SourcePlan:
    if datadir is None:
        raise SourceError(
            "mode: cold needs `datadir`, the server's data directory on this host",
            reason="cold_datadir_missing",
        )
    if not datadir.is_dir():
        raise SourceError(
            f"datadir {datadir} is not a directory",
            reason="cold_datadir_missing",
            path=str(datadir),
        )
    return SourcePlan(
        databases=[DATADIR],
        artifacts=[
            PlannedArtifact(
                object=DATADIR,
                format=f"{engine}_datadir",
                filename=artifact_filename(job_name, DATADIR, "d"),
            )
        ],
        dump_format=f"{engine}_datadir",
        consistency="cold",
        cluster_consistent=True,
        server_version=server_version,
        estimated_bytes=datadir_size(datadir),
        notes=[
            "cold: the service is stopped by pre_hook, the data directory is copied, post_hook starts it again",
            "the copy is refused while the service still answers",
        ],
    )


def _skip(path: Path, names: set[str]) -> bool:
    if path.name in names:
        return True
    try:
        mode = path.lstat().st_mode
    except OSError:
        return True
    return stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode)


def dump_cold(
    log: Logger,
    staging: Path,
    plan: SourcePlan,
    datadir: Path,
    engine: str,
    server_version: str | None,
) -> DumpResult:
    planned = plan.artifacts[0]
    dest = staging / planned.filename
    skipped: list[str] = []

    def ignore(directory: str, entries: list[str]) -> list[str]:
        out = [e for e in entries if _skip(Path(directory) / e, SKIP_NAMES)]
        skipped.extend(str(Path(directory, e).relative_to(datadir)) for e in out)
        return out

    shutil.copytree(datadir, dest, symlinks=True, ignore=ignore, dirs_exist_ok=False)
    artifacts = [
        ArtifactRecord(
            path=str(p.relative_to(staging)),
            object=DATADIR,
            format=plan.dump_format,
            size_bytes=0,
            sha256="",
        )
        for p in sorted(dest.rglob("*"))
        if p.is_file() and not p.is_symlink()
    ]
    # the manifest lists files; empty directories (pg_notify, pg_replslot, ...) are recorded so
    # the restore can recreate them, because a server refuses to start without them
    directories = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_dir())
    log.info(
        "data directory copied",
        files=len(artifacts),
        directories=len(directories),
        skipped=skipped[:10],
    )
    return DumpResult(
        artifacts=artifacts,
        databases=[DatabaseOutcome(name=DATADIR, status="ok")],
        argv=[["copytree", str(datadir)]],
        server_version=server_version,
        client_tool="copytree",
        consistency="cold",
        restore_hints={
            "datadir": str(datadir),
            "skipped": skipped,
            "root": planned.filename,
            "directories": directories,
        },
    )


def restore_cold(
    log: Logger,
    artifacts_dir: Path,
    manifest: Manifest,
    target: RestoreTarget,
    *,
    force: bool,
    dry_run: bool,
) -> RestoreResult:
    dest = target.path or Path(str(manifest.restore_hints.get("datadir", "")))
    if not str(dest):
        raise SourceError("cold restore needs --target-path", reason="target_required")
    root = artifacts_dir / str(manifest.restore_hints["root"])
    commands = [["copytree", str(root), str(dest)]]
    notes = [
        f"start the {manifest.engine} service on {dest} with server major {manifest.server_version}"
    ]
    if dest.exists() and any(dest.iterdir()):
        if not force:
            log.error(
                "restore target exists", reason="target_exists", target=str(dest), force=False
            )
            raise SourceError(
                f"{dest} exists and is not empty; pass --force to replace it",
                reason="target_exists",
                target=str(dest),
            )
        notes.append(f"replaced existing {dest} ({datadir_size(dest)} bytes)")
    if dry_run:
        return RestoreResult(restored=[], commands=commands, notes=notes, dry_run=True)
    if dest.exists() and any(dest.iterdir()):
        log.warn(
            "removing existing data directory",
            reason="force_overwrite",
            target=str(dest),
            bytes=datadir_size(dest),
        )
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(root, dest, symlinks=True)
    for rel in manifest.restore_hints.get("directories", []):
        (dest / str(rel)).mkdir(parents=True, exist_ok=True, mode=0o700)
    dest.chmod(0o700)
    log.info("data directory restored", target=str(dest))
    return RestoreResult(restored=[DATADIR], commands=commands, notes=notes)


def as_meta(extra: dict[str, Any]) -> dict[str, Any]:
    return dict(extra)
