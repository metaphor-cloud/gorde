"""Configuration models. Strict: an unknown key is a typo that silently disables something."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from gorde.config.secrets import SecretRef

StagingMode = Literal["auto", "always", "never"]
CompressionMode = Literal["repository", "source"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True, use_attribute_docstrings=True)


class SourceConfig(StrictModel):
    """Base for every engine's source config. Drivers subclass and add connection fields."""

    engine: str
    databases: list[str] | Literal["all"] = "all"
    exclude_databases: list[str] = Field(default_factory=list)
    extra_args: list[str] = Field(default_factory=list)
    """Extra arguments for the dump client. Screened: a compression flag is a hard error."""
    chain_group: str | None = None
    """Sources that describe the same server (a base-backup source and a log-shipping source)
    share a chain group, so `restore --at`, `verify` and `prune` see one recovery chain."""


class RepositoryConfig(StrictModel):
    url: str
    password: SecretRef
    env: dict[str, SecretRef] = Field(default_factory=dict)
    """Backend credentials for restic, e.g. AWS_ACCESS_KEY_ID."""
    restic_binary: str = "restic"
    cache_dir: Path | None = None
    options: list[str] = Field(default_factory=list)
    """Extra `-o key=value` restic options."""


class RetentionConfig(StrictModel):
    keep_last: int | None = None
    keep_hourly: int | None = None
    keep_daily: int | None = None
    keep_weekly: int | None = None
    keep_monthly: int | None = None
    keep_yearly: int | None = None
    keep_within: str | None = None

    def is_empty(self) -> bool:
        return all(v is None for v in self.model_dump().values())


class ScratchInstanceConfig(StrictModel):
    """A pre-existing instance `verify --restore` may restore into, when no container runtime exists."""

    host: str
    port: int | None = None
    user: str | None = None
    password: SecretRef | None = None
    options: dict[str, Any] = Field(default_factory=dict)
    """Engine-specific target options, e.g. mssql `server_staging_path`."""


class RestoreVerifyConfig(StrictModel):
    provisioner: Literal["container", "instance"] = "container"
    runtime: Literal["auto", "docker", "container"] = "auto"
    image: str | None = None
    """Container image; defaults to the engine's image used by the test suite."""
    extra_args: list[str] = Field(default_factory=list)
    """Extra arguments to the container run command."""
    ready_timeout_seconds: float = Field(default=240.0, gt=0)
    instance: ScratchInstanceConfig | None = None
    row_count_tolerance: Annotated[int, Field(ge=0)] = 0
    """Absolute per-table difference tolerated; engines whose counts come from a separate
    session (MySQL) may need a small tolerance under concurrent writes."""


class VerifyConfig(StrictModel):
    level: Annotated[int, Field(ge=0, le=2)] = 2
    """Highest verification level attempted during `run`. 0 none, 1 sha256, 2 engine-level."""
    require_level_for_prune: Annotated[int, Field(ge=0, le=3)] = 2
    """`prune` refuses unless a snapshot newer than the prune candidates passed this level."""
    restore: RestoreVerifyConfig = Field(default_factory=RestoreVerifyConfig)
    """How `verify --restore` provisions its throwaway target."""


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


class BeaconConfig(StrictModel):
    """oceanridge beacon: `POST {api_url}/api/v1/beacon-ingest/{uuid}?status=N`."""

    api_url: str
    uuid: str
    secret: SecretRef
    """hmac: the 64-char hex secret. ecdsa: the P-256 private key as PEM or JWK JSON."""
    scheme: Literal["v1", "legacy"] = "v1"
    key: Literal["hmac", "ecdsa"] = "hmac"
    timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    retries: int = Field(default=2, ge=0, le=5)
    enabled: bool = True

    @field_validator("uuid")
    @classmethod
    def _uuid(cls, v: str) -> str:
        if not UUID_RE.match(v):
            raise ValueError("beacon uuid must be an RFC 4122 UUID")
        return v.lower()

    @field_validator("api_url")
    @classmethod
    def _url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("api_url must start with http:// or https://")
        return v.rstrip("/")


class JobConfig(StrictModel):
    source: str
    repository: str
    staging: StagingMode = "always"
    staging_path: Path | None = None
    compression: CompressionMode = "repository"
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    verify: VerifyConfig = Field(default_factory=VerifyConfig)
    tags: list[str] = Field(default_factory=list)
    parallel: Annotated[int, Field(ge=1, le=64)] = 1
    """Parallel dump jobs where the engine supports it (`pg_dump -Fd -j N`)."""
    beacon: BeaconConfig | None = None
    mode: Literal["online", "cold"] = "online"
    """`cold`: pre_hook stops the service, the data directory is copied, post_hook starts it."""
    pre_hook: str | None = None
    """Shell command run before the backup. Failure aborts the run; post_hook still runs."""
    post_hook: str | None = None
    """Shell command run after the backup on every exit path. Failure is an error and a
    non-zero exit even when the backup succeeded."""
    hook_timeout_seconds: float = Field(default=600.0, gt=0)

    @field_validator("tags")
    @classmethod
    def _no_reserved_tags(cls, tags: list[str]) -> list[str]:
        for t in tags:
            if t == "gorde" or t.startswith(("job:", "engine:", "run:", "source:")):
                raise ValueError(f"tag {t!r} is reserved")
        return tags


def default_state_dir() -> Path:
    return Path(tempfile.gettempdir()) / "gorde"


class Config(StrictModel):
    sources: dict[str, SourceConfig] = Field(default_factory=dict)
    repositories: dict[str, RepositoryConfig] = Field(default_factory=dict)
    jobs: dict[str, JobConfig] = Field(default_factory=dict)
    lock_dir: Path = Field(default_factory=lambda: default_state_dir() / "locks")
    staging_path: Path = Field(default_factory=lambda: default_state_dir() / "staging")

    @model_validator(mode="before")
    @classmethod
    def _resolve_sources(cls, data: Any) -> Any:
        """Validate each source with the config model its engine's driver declares."""
        if not isinstance(data, dict):
            return data
        raw_sources = data.get("sources")
        if not isinstance(raw_sources, dict):
            return data
        from gorde.sources.registry import get_driver_class

        resolved: dict[str, Any] = {}
        for name, raw in raw_sources.items():
            if isinstance(raw, SourceConfig):
                resolved[name] = raw
                continue
            if not isinstance(raw, dict) or "engine" not in raw:
                raise ValueError(f"sources.{name}: must be a mapping with an `engine` key")
            driver = get_driver_class(str(raw["engine"]))
            try:
                resolved[name] = driver.config_model.model_validate(raw)
            except ValidationError as e:
                parts = []
                for err in e.errors():
                    loc = ".".join(str(p) for p in err["loc"])
                    msg = "unknown key" if err["type"] == "extra_forbidden" else err["msg"]
                    parts.append(
                        f"sources.{name}.{loc}: {msg}" if loc else f"sources.{name}: {msg}"
                    )
                raise ValueError("; ".join(parts)) from None
        return {**data, "sources": resolved}

    @model_validator(mode="after")
    def _check_references(self) -> Config:
        for name, job in self.jobs.items():
            if job.source not in self.sources:
                raise ValueError(f"jobs.{name}.source: unknown source {job.source!r}")
            if job.repository not in self.repositories:
                raise ValueError(f"jobs.{name}.repository: unknown repository {job.repository!r}")
        return self

    def job(self, name: str) -> JobConfig:
        from gorde.core.errors import ConfigError

        try:
            return self.jobs[name]
        except KeyError:
            raise ConfigError(
                f"no job named {name!r}; known jobs: {', '.join(sorted(self.jobs)) or 'none'}",
                reason="job_unknown",
                job=name,
            ) from None

    def staging_root(self, job: JobConfig) -> Path:
        return job.staging_path or self.staging_path
