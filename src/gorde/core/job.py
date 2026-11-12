"""The job engine: lock, preflight, plan, dump, hash, verify, manifest, snapshot."""

from __future__ import annotations

import shutil
import socket
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from gorde._version import __version__
from gorde.config.models import Config
from gorde.core.context import JobContext, open_job
from gorde.core.errors import (
    ExitCode,
    GordeError,
    Interrupted,
    SourceError,
    VerificationError,
)
from gorde.core.hashing import sha256_file
from gorde.core.hooks import run_hook
from gorde.core.locks import job_lock
from gorde.core.logging import log
from gorde.core.manifest import (
    MANIFEST_PATH,
    ArtifactRecord,
    DatabaseOutcome,
    Manifest,
    Verification,
)
from gorde.core.naming import artifact_tags, job_tags, safe_name
from gorde.core.notify import Notifier, NullNotifier
from gorde.core.plan import build_plan, resolve_staging
from gorde.core.preflight import preflight
from gorde.core.signals import handle_signals
from gorde.core.staging import StagingDir
from gorde.sources.base import DumpResult, PlannedArtifact, SourcePlan

Status = Literal["ok", "partial", "failed"]


@dataclass
class RunResult:
    job: str
    run_id: str
    status: Status
    exit_code: ExitCode
    snapshot_id: str | None = None
    manifest: Manifest | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: float = 0.0
    bytes_processed: int = 0
    error: str | None = None
    reason: str | None = None
    databases: list[DatabaseOutcome] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "job": self.job,
            "run_id": self.run_id,
            "status": self.status,
            "exit_code": int(self.exit_code),
            "snapshot_id": self.snapshot_id,
            "duration_seconds": round(self.duration_seconds, 3),
            "bytes_processed": self.bytes_processed,
            "error": self.error,
            "reason": self.reason,
            "databases": [d.model_dump(exclude={"tables", "objects"}) for d in self.databases],
        }


def _status_from(databases: list[DatabaseOutcome]) -> Status:
    ok = [d for d in databases if d.status == "ok"]
    bad = [d for d in databases if d.status == "failed"]
    if bad and ok:
        return "partial"
    if bad and not ok:
        return "failed"
    return "ok"


def run_job(config: Config, job_name: str, *, notifier: Notifier | None = None) -> RunResult:
    """Run one job. Never raises for job failures; returns a `RunResult` with the exit code.

    Raises only for a held lock (exit 10), so the caller can distinguish "did not start".
    """
    notify = notifier or NullNotifier()
    run_id = uuid.uuid4().hex[:12]
    started = datetime.now(UTC)
    job_cfg = config.job(job_name)
    lg = log.bind(job=job_name, source=job_cfg.source, run_id=run_id)
    result = RunResult(
        job=job_name, run_id=run_id, status="failed", exit_code=ExitCode.SOURCE, started_at=started
    )
    notified_start = False
    try:
        with handle_signals() as signals, job_lock(config.lock_dir, job_name):
            lg.info("run started", engine=config.sources[job_cfg.source].engine)
            with open_job(config, job_name, run_id=run_id) as ctx:
                signals.on_signal(ctx.restic.terminate_children)
                staging_mode = resolve_staging(ctx.job, ctx.driver.caps())
                preflight(ctx, staging_mode)
                source_plan = ctx.driver.plan()
                plan = build_plan(config, ctx, source_plan)
                lg.info(
                    "plan resolved",
                    staging=plan.staging,
                    databases=plan.databases,
                    artifacts=[a.filename for a in plan.artifacts],
                    consistency=plan.consistency,
                )
                notify.started(job_name, run_id)
                notified_start = True
                hook_env = {
                    "GORDE_JOB": job_name,
                    "GORDE_RUN_ID": run_id,
                    "GORDE_MODE": ctx.job.mode,
                }
                try:
                    if ctx.job.pre_hook:
                        run_hook(
                            "pre_hook",
                            ctx.job.pre_hook,
                            timeout=ctx.job.hook_timeout_seconds,
                            log=lg,
                            env=hook_env,
                        )
                    if ctx.job.mode == "cold" and ctx.driver.is_serving():
                        lg.error(
                            "service still answers; refusing cold copy",
                            reason="cold_service_running",
                        )
                        raise SourceError(
                            "mode: cold but the service still answers; pre_hook did not stop it",
                            reason="cold_service_running",
                        )
                    if not plan.artifacts:
                        lg.info("nothing to back up", reason="nothing_to_do", notes=plan.notes)
                        result.status, result.exit_code, result.reason = (
                            "ok",
                            ExitCode.OK,
                            "nothing_to_do",
                        )
                    elif staging_mode == "always":
                        _run_staged(ctx, source_plan, run_id, started, result, signals.on_signal)
                    else:
                        _run_streamed(ctx, source_plan, run_id, started, result)
                finally:
                    _post_hook(ctx, result, hook_env)
    except Interrupted as e:
        result.status, result.exit_code = "failed", e.exit_code
        result.error, result.reason = e.message, e.reason
        lg.error("run interrupted", reason=e.reason, signal=e.signum)
    except GordeError as e:
        if e.exit_code == ExitCode.LOCK_HELD:
            raise
        result.status, result.exit_code = "failed", e.exit_code
        result.error, result.reason = e.message, e.reason
        lg.error("run failed", **e.log_data(), error=e.message)
    except Exception as e:
        result.status, result.exit_code = "failed", ExitCode.SOURCE
        result.error, result.reason = f"{type(e).__name__}: {e}", "unexpected_error"
        lg.error("run crashed", reason="unexpected_error", error=e)
    finally:
        result.finished_at = datetime.now(UTC)
        result.duration_seconds = (result.finished_at - started).total_seconds()
        if notified_start:
            notify.finished(result)
    if result.status == "ok":
        lg.info(
            "run finished",
            status=result.status,
            snapshot=(result.snapshot_id or "")[:8],
            duration_seconds=round(result.duration_seconds, 2),
            bytes_processed=result.bytes_processed,
        )
    else:
        lg.warn(
            "run finished",
            reason=result.reason or result.status,
            status=result.status,
            snapshot=(result.snapshot_id or "")[:8],
            duration_seconds=round(result.duration_seconds, 2),
        )
    return result


def _post_hook(ctx: JobContext, result: RunResult, env: dict[str, str]) -> None:
    """Runs on every exit path. A failed post hook or a service that stays down fails the run."""
    job = ctx.job
    if not job.post_hook and job.mode != "cold":
        return
    failure: GordeError | None = None
    if job.post_hook:
        try:
            run_hook(
                "post_hook", job.post_hook, timeout=job.hook_timeout_seconds, log=ctx.log, env=env
            )
        except GordeError as e:
            failure = e
    if job.mode == "cold" and failure is None:
        if not ctx.driver.wait_serving(job.hook_timeout_seconds):
            ctx.log.error(
                "service did not come back",
                reason="service_not_back",
                timeout_seconds=job.hook_timeout_seconds,
            )
            failure = SourceError(
                f"service did not answer within {job.hook_timeout_seconds:.0f}s after post_hook",
                reason="service_not_back",
            )
    elif failure is not None and job.mode == "cold":
        ctx.log.error("service did not come back", reason="service_not_back", cause=failure.reason)
    if failure is not None:
        result.status = "failed"
        result.exit_code = failure.exit_code
        result.error = failure.message
        result.reason = failure.reason


def _fixed_staging(ctx: JobContext) -> StagingDir:
    """A stable per-job staging path so restic's parent-snapshot selection hits."""
    root = ctx.config.staging_root(ctx.job)
    return StagingDir(root, ctx.job_name)


def _run_staged(
    ctx: JobContext,
    plan: SourcePlan,
    run_id: str,
    started: datetime,
    result: RunResult,
    on_signal: Any,
) -> None:
    root = ctx.config.staging_root(ctx.job)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    fixed = root / safe_name(ctx.job_name)
    if fixed.exists():
        ctx.log.warn("removing leftover staging dir", reason="staging_leftover", path=fixed)
        shutil.rmtree(fixed, ignore_errors=True)
    staging = StagingDir(root, ctx.job_name, required_free_bytes=plan.estimated_bytes or 0)
    staging.path = None
    with staging as tmp:
        # rename the random mkdtemp dir to the stable name so snapshot paths are stable
        tmp.rename(fixed)
        staging.path = fixed
        ctx.driver.prepare_staging(fixed)
        dump = ctx.driver.dump(fixed, plan)
        result.databases = dump.databases
        status = _status_from(dump.databases)
        if status == "failed":
            raise SourceError(
                "every database failed: "
                + "; ".join(f"{d.name}: {d.error}" for d in dump.databases if d.status == "failed"),
                reason=next((d.reason for d in dump.databases if d.reason), "dump_failed"),
            )
        verification = _hash_and_verify(ctx, fixed, dump, plan)
        manifest = _manifest(ctx, plan, dump, run_id, started, "always", status, verification)
        manifest_file = fixed / MANIFEST_PATH
        manifest_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        manifest_file.write_bytes(manifest.to_json())
        summary = ctx.restic.backup(
            [fixed],
            tags=job_tags(ctx.job_name, ctx.source.engine, run_id, ctx.job.tags, source=ctx.chain),
            host=_host(),
        )
        ctx.driver.after_snapshot(manifest, summary.snapshot_id)
        result.snapshot_id = summary.snapshot_id
        result.bytes_processed = summary.total_bytes_processed
        result.manifest = manifest
        result.status = status
        result.exit_code = ExitCode.OK if status == "ok" else ExitCode.PARTIAL
        if status == "partial":
            result.reason = "partial"
            result.error = "; ".join(
                f"{d.name}: {d.error}" for d in dump.databases if d.status == "failed"
            )


def _hash_and_verify(
    ctx: JobContext, staging: Path, dump: DumpResult, plan: SourcePlan
) -> list[Verification]:
    verification: list[Verification] = []
    level = min(ctx.job.verify.level, ctx.driver.caps().verification_level)
    for art in dump.artifacts:
        path = staging / art.path
        if not path.is_file():
            raise SourceError(
                f"driver reported artifact {art.path} but it does not exist",
                reason="artifact_missing",
                artifact=art.path,
            )
        digest, size = sha256_file(path)
        art.sha256, art.size_bytes = digest, size
        if level >= 1:
            verification.append(
                Verification(level=1, passed=True, method="sha256", object=art.object)
            )
        if level >= 2:
            v = ctx.driver.verify_artifact(path, art)
            if v is None:
                continue
            verification.append(v)
            if not v.passed:
                ctx.log.error(
                    "artifact failed engine-level verification",
                    reason="verify_level2_failed",
                    artifact=art.path,
                    method=v.method,
                    detail=v.detail,
                )
                raise VerificationError(
                    f"{art.path} failed {v.method}: {v.detail}",
                    reason="verify_level2_failed",
                    artifact=art.path,
                    method=v.method,
                )
            ctx.log.info("artifact verified", artifact=art.path, method=v.method, level=2)
    return verification


def _run_streamed(
    ctx: JobContext, plan: SourcePlan, run_id: str, started: datetime, result: RunResult
) -> None:
    artifacts: list[ArtifactRecord] = []
    databases: list[DatabaseOutcome] = []
    argv: list[list[str]] = []
    merged = DumpResult(artifacts=[], databases=[])
    total_bytes = 0
    for planned in plan.artifacts:
        outcome = _stream_one(ctx, plan, planned, run_id, artifacts, argv, merged)
        if planned.object not in plan.databases:
            # auxiliary artifact (Postgres globals): its failure fails the run, its success
            # is not a database outcome
            if outcome.status == "failed":
                raise SourceError(
                    f"{planned.object} failed: {outcome.error}",
                    reason=outcome.reason or "dump_failed",
                )
            continue
        databases.append(outcome)
    total_bytes = sum(a.size_bytes for a in artifacts)
    result.databases = databases
    status = _status_from(databases)
    if status == "failed":
        raise SourceError(
            "every artifact failed: "
            + "; ".join(f"{d.name}: {d.error}" for d in databases if d.status == "failed"),
            reason=next((d.reason for d in databases if d.reason), "dump_failed"),
        )
    merged.artifacts = artifacts
    merged.databases = databases
    merged.argv = argv
    verification = [
        Verification(level=1, passed=True, method="sha256", object=a.object) for a in artifacts
    ]
    manifest = _manifest(ctx, plan, merged, run_id, started, "never", status, verification)
    with StagingDir(ctx.config.staging_root(ctx.job), f"{ctx.job_name}-manifest") as tmp:
        mpath = tmp / MANIFEST_PATH
        mpath.parent.mkdir(parents=True, mode=0o700)
        mpath.write_bytes(manifest.to_json())
        summary = ctx.restic.backup(
            [tmp],
            tags=job_tags(ctx.job_name, ctx.source.engine, run_id, ctx.job.tags),
            host=_host(),
        )
    result.snapshot_id = summary.snapshot_id
    result.bytes_processed = total_bytes
    result.manifest = manifest
    result.status = status
    result.exit_code = ExitCode.OK if status == "ok" else ExitCode.PARTIAL
    if status == "partial":
        result.reason = "partial"
        result.error = "; ".join(f"{d.name}: {d.error}" for d in databases if d.status == "failed")


def _stream_one(
    ctx: JobContext,
    plan: SourcePlan,
    planned: PlannedArtifact,
    run_id: str,
    artifacts: list[ArtifactRecord],
    argv: list[list[str]],
    merged: DumpResult,
) -> DatabaseOutcome:
    snapshot_id: str | None = None
    try:
        with ctx.driver.open_stream(planned, plan) as handle:
            argv.append(list(handle.argv))
            try:
                streamed = ctx.restic.backup_stdin(
                    handle.reader,
                    filename=planned.filename,
                    tags=artifact_tags(ctx.job_name, run_id, planned.object),
                    host=_host(),
                    on_chunk=handle.on_chunk,
                )
                snapshot_id = streamed.summary.snapshot_id
            finally:
                # restic may have exited early; the client must not block on a closed pipe
                if handle.reader.closed is False:
                    pass
            part: DumpResult = handle.finish()
    except GordeError as e:
        if snapshot_id:
            ctx.log.warn(
                "forgetting partial artifact snapshot",
                reason="stream_partial_cleanup",
                snapshot=snapshot_id[:8],
                object=planned.object,
            )
            ctx.restic.forget_snapshots([snapshot_id])
        ctx.log.error(
            "artifact stream failed", reason=e.reason, object=planned.object, error=e.message
        )
        return DatabaseOutcome(
            name=planned.object, status="failed", error=e.message, reason=e.reason
        )
    artifacts.append(
        ArtifactRecord(
            path=planned.filename,
            object=planned.object,
            format=planned.format,
            size_bytes=streamed.size_bytes,
            sha256=streamed.sha256,
            snapshot_id=snapshot_id,
        )
    )
    for key in ("server_version", "client_tool", "client_version", "consistency", "engine_variant"):
        if getattr(part, key) is not None:
            setattr(merged, key, getattr(part, key))
    merged.pitr.update(part.pitr)
    merged.restore_hints.update(part.restore_hints)
    outcome = next((d for d in part.databases if d.name == planned.object), None)
    ctx.log.info(
        "artifact streamed",
        object=planned.object,
        bytes=streamed.size_bytes,
        snapshot=(snapshot_id or "")[:8],
    )
    return outcome or DatabaseOutcome(name=planned.object, status="ok")


def _manifest(
    ctx: JobContext,
    plan: SourcePlan,
    dump: DumpResult,
    run_id: str,
    started: datetime,
    staging: Literal["always", "never"],
    status: Status,
    verification: list[Verification],
) -> Manifest:
    finished = datetime.now(UTC)
    return Manifest(
        mode=ctx.job.mode,
        gorde_version=__version__,
        run_id=run_id,
        job=ctx.job_name,
        source=ctx.chain,
        engine=ctx.source.engine,
        engine_variant=dump.engine_variant or plan.engine_variant,
        server_version=dump.server_version or plan.server_version,
        client_tool=dump.client_tool,
        client_version=dump.client_version,
        argv=dump.argv,
        dump_format=plan.dump_format,
        consistency=dump.consistency or plan.consistency,
        cluster_consistent=plan.cluster_consistent,
        staging=staging,
        artifacts=dump.artifacts,
        databases=dump.databases,
        pitr=dump.pitr,
        started_at=started,
        finished_at=finished,
        duration_seconds=(finished - started).total_seconds(),
        status=status,
        verification=verification,
        restore_hints=dump.restore_hints,
    )


def _host() -> str:
    return socket.gethostname()
