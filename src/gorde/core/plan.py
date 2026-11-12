"""`gorde plan`: the resolved plan and declared capabilities, with no side effects."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from gorde.config.models import Config, JobConfig
from gorde.core.context import JobContext
from gorde.core.errors import ConfigError
from gorde.core.naming import artifact_filename
from gorde.sources.base import Capabilities, PlannedArtifact, SourcePlan

ResolvedStaging = Literal["always", "never"]


def resolve_staging(job: JobConfig, caps: Capabilities) -> ResolvedStaging:
    if job.staging == "always":
        return "always"
    if job.staging == "never":
        if not caps.supports_stream:
            raise ConfigError(
                "staging: never requires an engine that can stream, and this one cannot",
                reason="stream_unsupported",
            )
        return "never"
    # auto: stream where possible and no explicit staging path is configured
    if caps.supports_stream and job.staging_path is None:
        return "never"
    return "always"


@dataclass
class JobPlan:
    job: str
    source: str
    engine: str
    engine_variant: str | None
    repository: str
    repository_url: str
    staging: ResolvedStaging
    staging_path: str | None
    compression: str
    databases: list[str]
    artifacts: list[PlannedArtifact]
    dump_format: str
    consistency: str
    cluster_consistent: bool
    server_version: str | None
    capabilities: dict[str, Any]
    verify_level: int
    retention: dict[str, Any]
    tags: list[str]
    notes: list[str] = field(default_factory=list)
    estimated_bytes: int | None = None

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    def render(self) -> str:
        lines = [
            f"job:         {self.job}",
            f"source:      {self.source} ({self.engine}{' / ' + self.engine_variant if self.engine_variant else ''})",
            f"server:      {self.server_version or 'unknown'}",
            f"repository:  {self.repository} -> {self.repository_url}",
            f"staging:     {self.staging}"
            + (f" at {self.staging_path}" if self.staging == "always" else " (stream)"),
            f"compression: {self.compression}",
            f"format:      {self.dump_format}",
            f"consistency: {self.consistency}"
            + ("" if self.cluster_consistent else " (not cluster-consistent)"),
            f"verify:      level {self.verify_level}",
            f"retention:   {', '.join(f'{k}={v}' for k, v in self.retention.items()) or 'none configured'}",
            f"tags:        {' '.join(self.tags)}",
            "databases:   " + (", ".join(self.databases) if self.databases else "none"),
            "artifacts:",
        ]
        lines += [f"  {a.filename}  ({a.object}, {a.format})" for a in self.artifacts]
        if self.estimated_bytes is not None:
            lines.append(f"estimated:   {self.estimated_bytes} bytes")
        lines.append("capabilities:")
        lines += [f"  {k}: {v}" for k, v in self.capabilities.items()]
        if self.notes:
            lines.append("notes:")
            lines += [f"  - {n}" for n in self.notes]
        return "\n".join(lines)


def redact_url(url: str) -> str:
    if "@" in url and "://" in url:
        scheme, rest = url.split("://", 1)
        creds, host = rest.rsplit("@", 1)
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:***@{host}"
    return url


def build_plan(config: Config, ctx: JobContext, source_plan: SourcePlan) -> JobPlan:
    job = ctx.job
    caps = ctx.driver.caps()
    staging = resolve_staging(job, caps)
    notes = list(source_plan.notes)
    if staging == "never":
        notes.append(
            "stream mode: no pre-ingest engine-level verification; a mid-stream failure is "
            "cleaned up by forgetting the partial artifact snapshot"
        )
    if not source_plan.cluster_consistent and len(source_plan.databases) > 1:
        notes.append("per-database dumps are individually consistent, not as a cluster")
    for a in source_plan.artifacts:
        expected = artifact_filename(ctx.job_name, a.object, a.filename.rsplit(".", 1)[-1])
        if a.filename != expected:
            notes.append(f"driver chose filename {a.filename} (expected pattern {expected})")
    return JobPlan(
        job=ctx.job_name,
        source=job.source,
        engine=ctx.source.engine,
        engine_variant=source_plan.engine_variant,
        repository=job.repository,
        repository_url=redact_url(ctx.repository.url),
        staging=staging,
        staging_path=str(config.staging_root(job)) if staging == "always" else None,
        compression=job.compression,
        databases=list(source_plan.databases),
        artifacts=list(source_plan.artifacts),
        dump_format=source_plan.dump_format,
        consistency=source_plan.consistency,
        cluster_consistent=source_plan.cluster_consistent,
        server_version=source_plan.server_version,
        capabilities=caps.as_dict(),
        verify_level=min(job.verify.level, caps.verification_level),
        retention={k: v for k, v in job.retention.model_dump().items() if v is not None},
        tags=[
            "gorde",
            f"job:{ctx.job_name}",
            f"engine:{ctx.source.engine}",
            "run:<run-id>",
            *job.tags,
        ],
        notes=notes,
        estimated_bytes=source_plan.estimated_bytes,
    )
