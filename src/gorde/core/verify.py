"""`gorde verify`: levels 1-2 against a stored snapshot; `--restore` is level 3, the only proof.

Level 3 restores the snapshot into a throwaway target, compares object inventory and
per-table row counts with what the manifest recorded at dump time, tears the target down,
and records the outcome in the repository so `prune` can honour it.
"""

from __future__ import annotations

import contextlib
import json
import socket
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gorde._version import __version__
from gorde.config.models import Config
from gorde.core.context import JobContext, open_job
from gorde.core.errors import GordeError, RepositoryError, VerificationError
from gorde.core.fetch import fetch_artifacts
from gorde.core.manifest import Manifest, Verification
from gorde.core.naming import TAG_VERIFY
from gorde.core.pitr import check_contiguity, is_base, requires_chain, segments_of
from gorde.core.provision import container_target, scratch_instance
from gorde.core.signals import handle_signals
from gorde.core.snapshots import (
    SnapshotInfo,
    list_source_snapshots,
    read_snapshot_manifest,
    resolve_snapshot,
)
from gorde.core.staging import StagingDir
from gorde.restic.client import Restic
from gorde.sources.base import RestoreTarget, SourceDriver

VERIFICATION_PATH = ".gorde/verification.json"
UNREADABLE_REASONS = frozenset(
    {"restic_failed", "manifest_invalid", "manifest_too_new", "backup_incomplete"}
)


@dataclass
class VerifyOutcome:
    job: str
    snapshot_id: str
    level: int
    passed: bool
    checks: list[Verification] = field(default_factory=list)
    record_snapshot_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "job": self.job,
            "snapshot_id": self.snapshot_id,
            "level": self.level,
            "passed": self.passed,
            "checks": [c.model_dump() for c in self.checks],
            "record_snapshot_id": self.record_snapshot_id,
        }


@dataclass
class VerificationRecord:
    """What `verify --restore` stores in the repository: a tiny snapshot tagged with the verdict."""

    verifies: str
    job: str
    level: int
    passed: bool
    at: str
    gorde_version: str
    checks: list[dict[str, Any]]

    def to_json(self) -> bytes:
        return json.dumps(self.__dict__, indent=2).encode() + b"\n"


def verified_levels(restic: Restic, job: str) -> dict[str, int]:
    """snapshot id -> highest level a passed verification record claims for it."""
    out: dict[str, int] = {}
    for snap in restic.snapshots(tags=[TAG_VERIFY, f"job:{job}"]):
        target = snap.tag_value("verifies")
        level = snap.tag_value("level")
        if target and level and snap.tag_value("passed") == "true":
            out[target] = max(out.get(target, 0), int(level))
    return out


def _record(
    ctx: JobContext, info: SnapshotInfo, level: int, passed: bool, checks: list[Verification]
) -> str:
    record = VerificationRecord(
        verifies=info.snapshot.id,
        job=ctx.job_name,
        level=level,
        passed=passed,
        at=datetime.now(UTC).isoformat(),
        gorde_version=__version__,
        checks=[c.model_dump() for c in checks],
    )
    with StagingDir(ctx.config.staging_root(ctx.job), f"{ctx.job_name}-verify-record") as tmp:
        path = tmp / VERIFICATION_PATH
        path.parent.mkdir(parents=True, mode=0o700)
        path.write_bytes(record.to_json())
        summary = ctx.restic.backup(
            [tmp],
            tags=[
                TAG_VERIFY,
                f"job:{ctx.job_name}",
                f"verifies:{info.snapshot.id}",
                f"level:{level}",
                f"passed:{'true' if passed else 'false'}",
            ],
            host=socket.gethostname(),
        )
    return summary.snapshot_id


def _levels_1_2(ctx: JobContext, info: SnapshotInfo, tmp: Path) -> tuple[list[Verification], int]:
    checks: list[Verification] = []
    level = 1
    try:
        fetched = fetch_artifacts(ctx.restic, info, tmp, logger=ctx.log)
    except RepositoryError as e:
        # a blob that cannot be decrypted or read is a failed backup, not a repository outage
        ctx.log.error(
            "artifact could not be read from the repository",
            reason="verify_fetch_failed",
            error=e.message,
        )
        return [Verification(level=1, passed=False, method="restic dump", detail=e.message)], 1
    for art, path, v1 in fetched:
        checks.append(v1)
        if not v1.passed:
            continue
        v2 = ctx.driver.verify_artifact(path, art)
        if v2 is not None:
            checks.append(v2)
            level = 2
            if not v2.passed:
                ctx.log.error(
                    "artifact failed engine-level verification",
                    reason="verify_level2_failed",
                    artifact=art.path,
                    detail=v2.detail,
                )
    return checks, level


def verify_job(
    config: Config, job_name: str, *, snapshot: str = "latest", restore: bool = False
) -> VerifyOutcome:
    with handle_signals() as signals, open_job(config, job_name) as ctx:
        signals.on_signal(ctx.restic.terminate_children)
        info = resolve_snapshot(ctx.restic, job_name, snapshot, with_manifest=False)
        try:
            info.manifest = read_snapshot_manifest(ctx.restic, info.snapshot)
        except RepositoryError as e:
            if e.reason not in UNREADABLE_REASONS:
                raise
            # the snapshot exists but its manifest cannot be read: that backup is unusable
            ctx.log.error(
                "manifest unreadable",
                reason="verify_manifest_unreadable",
                snapshot=info.snapshot.short_id,
                error=e.message,
            )
            checks = [Verification(level=1, passed=False, method="manifest", detail=e.message)]
            outcome = VerifyOutcome(job_name, info.snapshot.id, 0, False, checks)
            if restore:
                outcome.record_snapshot_id = _record(ctx, info, 1, False, checks)
            return outcome
        manifest = info.manifest
        with StagingDir(config.staging_root(ctx.job), f"{job_name}-verify") as tmp:
            ctx.driver.prepare_staging(tmp)
            checks, level = _levels_1_2(ctx, info, tmp)
            if requires_chain(manifest):
                checks.append(_chain_check(ctx, manifest))
            passed = all(c.passed for c in checks) and bool(checks)
            if restore and passed and requires_chain(manifest):
                ctx.log.warn(
                    "verify --restore is not available for chain snapshots; use restore --at",
                    reason="verify_restore_pitr_unsupported",
                )
                restore = False
            if restore and passed:
                level = 3
                restore_checks = _level_3(ctx, info, manifest, tmp)
                checks.extend(restore_checks)
                passed = all(c.passed for c in checks)
        outcome = VerifyOutcome(job_name, info.snapshot.id, level if passed else 0, passed, checks)
        if restore:
            outcome.record_snapshot_id = _record(ctx, info, level, passed, checks)
        if passed:
            ctx.log.info(
                "verification passed", snapshot=info.snapshot.short_id, level=level, restore=restore
            )
        else:
            failed = [c for c in checks if not c.passed]
            ctx.log.error(
                "verification failed",
                reason="verify_failed",
                snapshot=info.snapshot.short_id,
                level=level,
                failed=[f"{c.object}: {c.detail}" for c in failed],
            )
        return outcome


def _chain_check(ctx: JobContext, manifest: Manifest) -> Verification:
    """A broken WAL/binlog/log chain is invisible until the restore that needs it."""
    infos = list_source_snapshots(ctx.restic, ctx.chain)
    segs = segments_of([i for i in infos if i.manifest and i.manifest.status == "ok"])
    gaps = check_contiguity(ctx.source.engine, segs)
    bases = [i for i in infos if i.manifest and is_base(i.manifest) and i.manifest.status == "ok"]
    detail = f"{len(segs)} segment(s), {len(bases)} base(s)"
    if gaps:
        detail += "; missing: " + ", ".join(gaps[:5])
        ctx.log.error(
            "recovery chain has gaps", reason="chain_gap", missing=gaps[:20], source=ctx.chain
        )
    if not bases:
        detail += "; no base snapshot: segments alone cannot be restored"
        ctx.log.warn("no base for recovery chain", reason="chain_no_base", source=ctx.chain)
    return Verification(
        level=1, passed=not gaps and bool(bases), method="chain_integrity", detail=detail
    )


@contextlib.contextmanager
def _target(ctx: JobContext, manifest: Manifest) -> Iterator[RestoreTarget]:
    cfg = ctx.job.verify.restore
    if ctx.source.engine == "sqlite":
        path = ctx.config.staging_root(ctx.job) / f".{ctx.job_name}-verify-{manifest.run_id}.sqlite"
        try:
            yield RestoreTarget(path=path)
        finally:
            for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
                with contextlib.suppress(OSError):
                    p.unlink()
        return
    if cfg.provisioner == "instance":
        if cfg.instance is None:
            raise VerificationError(
                "verify.restore.provisioner is `instance` but verify.restore.instance is not configured",
                reason="verify_instance_missing",
            )
        with scratch_instance(cfg, ctx.log) as target:
            yield target
        return
    with container_target(
        ctx.source.engine,
        manifest.engine_variant,
        manifest.server_version,
        cfg,
        ctx.job,
        ctx.config.staging_root(ctx.job),
        ctx.log,
        ready=lambda t: _ready(ctx.driver, t),
    ) as target:
        yield target


def _ready(driver: SourceDriver, target: RestoreTarget) -> bool:
    probe = getattr(driver, "target_ready", None)
    if probe is None:
        return True
    result: bool = probe(target)
    return result


def _level_3(
    ctx: JobContext, info: SnapshotInfo, manifest: Manifest, tmp: Path
) -> list[Verification]:
    cfg = ctx.job.verify.restore
    checks: list[Verification] = []
    databases = [d for d in manifest.databases if d.status == "ok"]
    with _target(ctx, manifest) as target:
        scratch_names: dict[str, str] = {}
        restored: list[str] = []
        try:
            for db in databases:
                dest = (
                    db.name
                    if cfg.provisioner != "instance"
                    else f"{db.name}__gorde_verify_{manifest.run_id}"
                )
                scratch_names[db.name] = dest
                single = RestoreTarget(
                    host=target.host,
                    port=target.port,
                    user=target.user,
                    password=target.password,
                    path=target.path,
                    options=dict(target.options),
                    database=dest if dest != db.name else None,
                )
                try:
                    result = ctx.driver.restore(
                        tmp,
                        manifest,
                        single,
                        databases=[db.name],
                        force=cfg.provisioner == "instance",
                        dry_run=False,
                    )
                    restored.extend(result.restored)
                except GordeError as e:
                    ctx.log.error(
                        "verify restore failed",
                        reason="verify_restore_failed",
                        database=db.name,
                        error=e.message,
                    )
                    checks.append(
                        Verification(
                            level=3,
                            passed=False,
                            method="restore",
                            object=db.name,
                            detail=e.message,
                        )
                    )
                    continue
                checks.append(Verification(level=3, passed=True, method="restore", object=db.name))
                checks.extend(
                    _compare(
                        ctx, db.name, dest, db.tables, db.objects, single, cfg.row_count_tolerance
                    )
                )
        finally:
            # a failed or interrupted restore may have left a half-created database behind
            if cfg.provisioner == "instance" and scratch_names:
                _drop_scratch(ctx.driver, target, list(scratch_names.values()), ctx)
    return checks


def _compare(
    ctx: JobContext,
    name: str,
    dest: str,
    expected_tables: dict[str, int] | None,
    expected_objects: dict[str, int] | None,
    target: RestoreTarget,
    tolerance: int,
) -> list[Verification]:
    checks: list[Verification] = []
    try:
        inv = ctx.driver.inventory(target, dest)
    except GordeError as e:
        return [
            Verification(level=3, passed=False, method="inventory", object=name, detail=e.message)
        ]
    if expected_objects is not None:
        diffs = {
            k: (expected_objects.get(k, 0), inv.objects.get(k, 0))
            for k in set(expected_objects) | set(inv.objects)
            if expected_objects.get(k, 0) != inv.objects.get(k, 0)
        }
        detail = (
            "; ".join(f"{k}: expected {e}, got {g}" for k, (e, g) in sorted(diffs.items())) or None
        )
        checks.append(
            Verification(
                level=3, passed=not diffs, method="object_inventory", object=name, detail=detail
            )
        )
        if diffs:
            ctx.log.error(
                "object inventory mismatch",
                reason="verify_inventory_mismatch",
                database=name,
                diffs=diffs,
            )
    if expected_tables is not None:
        bad: dict[str, tuple[int, int | None]] = {}
        for table, expected in expected_tables.items():
            got = inv.tables.get(table)
            if got is None or abs(got - expected) > tolerance:
                bad[table] = (expected, got)
        for table in set(inv.tables) - set(expected_tables):
            bad[table] = (0, inv.tables[table])
        detail = (
            "; ".join(
                f"{t}: expected {e}, got {'missing' if g is None else g}"
                for t, (e, g) in sorted(bad.items())
            )
            or None
        )
        checks.append(
            Verification(level=3, passed=not bad, method="row_counts", object=name, detail=detail)
        )
        if bad:
            ctx.log.error(
                "row count mismatch", reason="verify_rowcount_mismatch", database=name, tables=bad
            )
    return checks


def _drop_scratch(
    driver: SourceDriver, target: RestoreTarget, names: list[str], ctx: JobContext
) -> None:
    dropper = getattr(driver, "drop_database", None)
    if dropper is None:
        ctx.log.warn(
            "scratch databases left on the instance",
            reason="verify_scratch_not_dropped",
            databases=names,
        )
        return
    for n in names:
        try:
            dropper(target, n)
        except GordeError as e:
            ctx.log.error(
                "scratch database not dropped",
                reason="verify_scratch_not_dropped",
                database=n,
                error=e.message,
            )
