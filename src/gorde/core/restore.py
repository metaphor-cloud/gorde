"""`gorde restore`: select a snapshot, fetch and check artifacts, hand to the driver."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from gorde.config.models import Config
from gorde.core.context import open_job
from gorde.core.errors import ConfigError
from gorde.core.fetch import fetch_artifacts, require_all_passed
from gorde.core.pitr import parse_at, resolve_chain
from gorde.core.signals import handle_signals
from gorde.core.snapshots import list_source_snapshots, resolve_snapshot
from gorde.core.staging import StagingDir
from gorde.sources.base import RestoreResult, RestoreTarget


@dataclass
class RestoreOutcome:
    job: str
    snapshot_id: str
    result: RestoreResult
    databases: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "job": self.job,
            "snapshot_id": self.snapshot_id,
            "restored": self.result.restored,
            "dry_run": self.result.dry_run,
            "commands": self.result.commands,
            "notes": self.result.notes,
        }


def restore_job(
    config: Config,
    job_name: str,
    *,
    snapshot: str = "latest",
    at: str | None = None,
    target: RestoreTarget | None = None,
    databases: list[str] | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> RestoreOutcome:
    target = target or RestoreTarget()
    if at is not None:
        return restore_pitr(config, job_name, at=at, target=target, force=force, dry_run=dry_run)
    with handle_signals() as signals, open_job(config, job_name) as ctx:
        signals.on_signal(ctx.restic.terminate_children)
        info = resolve_snapshot(ctx.restic, job_name, snapshot)
        manifest = info.manifest
        assert manifest is not None
        if manifest.engine != ctx.source.engine:
            raise ConfigError(
                f"snapshot {info.snapshot.short_id} is a {manifest.engine} backup but job "
                f"{job_name!r} uses {ctx.source.engine}",
                reason="engine_mismatch",
            )
        if databases:
            known = {d.name for d in manifest.databases}
            missing = [d for d in databases if d not in known]
            if missing:
                raise ConfigError(
                    f"snapshot has no database {', '.join(missing)}; it holds {', '.join(sorted(known))}",
                    reason="database_not_in_snapshot",
                    missing=missing,
                )
        ctx.log.info(
            "restore selected",
            snapshot=info.snapshot.short_id,
            taken=info.snapshot.time.isoformat(),
            databases=databases or [d.name for d in manifest.databases],
            force=force,
            dry_run=dry_run,
        )
        if dry_run:
            with StagingDir(config.staging_root(ctx.job), f"{job_name}-restore") as tmp:
                result = ctx.driver.restore(
                    tmp, manifest, target, databases=databases, force=force, dry_run=True
                )
            return RestoreOutcome(job_name, info.snapshot.id, result, databases or [])
        with StagingDir(config.staging_root(ctx.job), f"{job_name}-restore") as tmp:
            ctx.driver.prepare_staging(tmp)
            fetched = fetch_artifacts(ctx.restic, info, tmp, only=databases, logger=ctx.log)
            require_all_passed(fetched)
            result = ctx.driver.restore(
                tmp, manifest, target, databases=databases, force=force, dry_run=False
            )
        ctx.log.info("restore finished", restored=result.restored)
        return RestoreOutcome(job_name, info.snapshot.id, result, result.restored)


def restore_pitr(
    config: Config,
    job_name: str,
    *,
    at: str,
    target: RestoreTarget,
    force: bool = False,
    dry_run: bool = False,
) -> RestoreOutcome:
    """`--at`: newest base before the target plus the log segments needed to reach it."""
    point = parse_at(at)
    with handle_signals() as signals, open_job(config, job_name) as ctx:
        signals.on_signal(ctx.restic.terminate_children)
        if not ctx.driver.caps().supports_pitr:
            raise ConfigError(
                f"{ctx.source.engine} does not support point-in-time restore",
                reason="pitr_unsupported",
            )
        infos = list_source_snapshots(ctx.restic, ctx.chain)
        chain = resolve_chain(ctx.source.engine, infos, point)
        ctx.log.info(
            "recovery chain resolved",
            base=chain.base.snapshot.short_id,
            base_time=chain.base_manifest.finished_at.isoformat(),
            segments=len(chain.segments),
            target=point.isoformat() if point.year != 9999 else "latest",
            dry_run=dry_run,
        )
        with StagingDir(config.staging_root(ctx.job), f"{job_name}-pitr") as tmp:
            ctx.driver.prepare_staging(tmp)
            if not dry_run:
                fetched = fetch_artifacts(ctx.restic, chain.base, tmp, logger=ctx.log)
                require_all_passed(fetched)
                seen: set[str] = set()
                for seg in chain.segments:
                    if seg.snapshot.snapshot.id in seen:
                        continue
                    seen.add(seg.snapshot.snapshot.id)
                    require_all_passed(
                        fetch_artifacts(ctx.restic, seg.snapshot, tmp, logger=ctx.log)
                    )
            result = ctx.driver.restore_pitr(tmp, chain, target, force=force, dry_run=dry_run)
        ctx.log.info("point-in-time restore finished", restored=result.restored)
        return RestoreOutcome(job_name, chain.base.snapshot.id, result, result.restored)
