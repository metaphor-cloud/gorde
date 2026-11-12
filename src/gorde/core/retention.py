"""`gorde prune`: GFS retention via `restic forget`, then `restic prune`. Never inside `run`.

Nothing is removed unless a more recent snapshot passed the configured verification level.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from gorde.config.models import Config
from gorde.core.context import JobContext, open_job
from gorde.core.errors import ConfigError
from gorde.core.naming import TAG_ARTIFACT, TAG_ROOT, TAG_VERIFY
from gorde.core.pitr import is_base, is_segment
from gorde.core.signals import handle_signals
from gorde.core.snapshots import SnapshotInfo, list_snapshots, list_source_snapshots
from gorde.core.verify import verified_levels
from gorde.restic.client import Restic, Snapshot


@dataclass
class PruneOutcome:
    job: str
    dry_run: bool
    keep: list[str] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)
    skipped_unverified: list[str] = field(default_factory=list)
    skipped_chain: list[str] = field(default_factory=list)
    artifact_snapshots_removed: list[str] = field(default_factory=list)
    pruned: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "job": self.job,
            "dry_run": self.dry_run,
            "keep": self.keep,
            "remove": self.remove,
            "skipped_unverified": self.skipped_unverified,
            "skipped_chain": self.skipped_chain,
            "artifact_snapshots_removed": self.artifact_snapshots_removed,
            "pruned": self.pruned,
        }


def _artifact_snapshots(restic: Restic, job: str, run_ids: set[str]) -> list[Snapshot]:
    if not run_ids:
        return []
    snaps = restic.snapshots(tags=[TAG_ARTIFACT, f"job:{job}"])
    return [s for s in snaps if s.tag_value("run") in run_ids]


def chain_protected(
    ctx: JobContext, job_infos: list[SnapshotInfo], candidates: set[str]
) -> dict[str, str]:
    """Snapshots the recovery chain still needs, with the reason.

    Segment snapshots are pruned only when no retained base can use them: any segment newer
    than the oldest retained base of the same source stays. A base stays while retained
    segments between it and the next retained base exist. Sources without PITR data have no
    chain, so nothing is protected.
    """
    if not candidates:
        return {}
    infos = [i for i in list_source_snapshots(ctx.restic, ctx.chain) if i.manifest is not None]
    bases = [i for i in infos if i.manifest and is_base(i.manifest) and i.manifest.status == "ok"]
    segments = [i for i in infos if i.manifest and is_segment(i.manifest)]
    if not bases or not segments:
        return {}
    protected: dict[str, str] = {}
    retained_bases = [b for b in bases if b.snapshot.id not in candidates]
    oldest_retained_base = min(
        (b.manifest.finished_at for b in retained_bases if b.manifest), default=None
    )
    for seg in segments:
        if (
            seg.snapshot.id in candidates
            and seg.manifest
            and oldest_retained_base is not None
            and seg.manifest.finished_at >= oldest_retained_base
        ):
            protected[seg.snapshot.id] = (
                f"log segments newer than the oldest retained base ({oldest_retained_base.isoformat()})"
            )
    ordered = sorted(
        bases,
        key=lambda b: b.manifest.finished_at if b.manifest else datetime.min.replace(tzinfo=UTC),
    )
    for idx, base in enumerate(ordered):
        if base.snapshot.id not in candidates or base.manifest is None:
            continue
        nxt = next(
            (b for b in ordered[idx + 1 :] if b.snapshot.id not in candidates and b.manifest), None
        )
        upper = nxt.manifest.finished_at if nxt and nxt.manifest else None
        dependents = [
            s
            for s in segments
            if s.snapshot.id not in candidates
            and s.snapshot.id not in protected
            and s.manifest
            and s.manifest.finished_at >= base.manifest.finished_at
            and (upper is None or s.manifest.finished_at < upper)
        ]
        if dependents:
            protected[base.snapshot.id] = (
                f"{len(dependents)} retained log snapshot(s) depend on this base"
            )
    return protected


def prune_job(config: Config, job_name: str, *, dry_run: bool = False) -> PruneOutcome:
    job = config.job(job_name)
    if job.retention.is_empty():
        raise ConfigError(
            f"job {job_name!r} has no retention configured; refusing to prune",
            reason="retention_empty",
        )
    keep = {
        k.removeprefix("keep_"): v for k, v in job.retention.model_dump().items() if v is not None
    }
    outcome = PruneOutcome(job=job_name, dry_run=dry_run)
    with handle_signals() as signals, open_job(config, job_name) as ctx:
        signals.on_signal(ctx.restic.terminate_children)
        ctx.restic.check_version()
        plan = ctx.restic.forget(
            tags=[TAG_ROOT, f"job:{job_name}"], keep=keep, dry_run=True, group_by=""
        )
        remove_ids = {s.id for s in plan.remove}
        if not remove_ids:
            ctx.log.info("nothing to forget", keep=len(plan.keep))
            outcome.keep = [s.short_id for s in plan.keep]
            return outcome

        infos = list_snapshots(ctx.restic, job=job_name, with_manifest=True)
        required = job.verify.require_level_for_prune
        records = verified_levels(ctx.restic, job_name)
        verified_times = [
            i.snapshot.time
            for i in infos
            if i.manifest is not None
            and i.manifest.status == "ok"
            and max(i.manifest.max_verified_level(), records.get(i.snapshot.id, 0)) >= required
        ]
        newest_verified = max(verified_times, default=None)

        protected = chain_protected(ctx, infos, {s.id for s in plan.remove})
        removable: list[Snapshot] = []
        for snap in plan.remove:
            if snap.id in protected:
                outcome.skipped_chain.append(snap.short_id)
                ctx.log.warn(
                    "prune skipped: recovery chain depends on it",
                    reason="prune_skipped_chain",
                    snapshot=snap.short_id,
                    detail=protected[snap.id],
                )
                continue
            if newest_verified is None or snap.time >= newest_verified:
                outcome.skipped_unverified.append(snap.short_id)
                ctx.log.warn(
                    "prune skipped: no newer verified snapshot",
                    reason="prune_skipped_unverified",
                    snapshot=snap.short_id,
                    required_level=required,
                )
                continue
            removable.append(snap)
        outcome.keep = (
            [s.short_id for s in plan.keep] + outcome.skipped_unverified + outcome.skipped_chain
        )
        outcome.remove = [s.short_id for s in removable]
        run_ids = {s.tag_value("run") or "" for s in removable} - {""}
        artifact_snaps = _artifact_snapshots(ctx.restic, job_name, run_ids)
        removed_ids = {s.id for s in removable}
        record_snaps = [
            s
            for s in ctx.restic.snapshots(tags=[TAG_VERIFY, f"job:{job_name}"])
            if s.tag_value("verifies") in removed_ids
        ]
        artifact_snaps += record_snaps
        outcome.artifact_snapshots_removed = [s.short_id for s in artifact_snaps]
        ctx.log.info(
            "prune plan",
            dry_run=dry_run,
            keep=outcome.keep,
            remove=outcome.remove,
            artifact_snapshots=outcome.artifact_snapshots_removed,
            policy=keep,
        )
        if dry_run or not removable:
            return outcome
        ctx.restic.forget_snapshots([s.id for s in removable] + [s.id for s in artifact_snaps])
        ctx.restic.prune()
        outcome.pruned = True
        ctx.log.info("prune finished", removed=len(removable))
    return outcome
