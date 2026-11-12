"""`.gorde/manifest.json`: every snapshot is self-describing, gorde keeps no state store."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gorde.core.errors import RepositoryError

MANIFEST_SCHEMA_VERSION = 1
MANIFEST_PATH = ".gorde/manifest.json"


class ArtifactRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    """Path relative to the snapshot root (staging) or the stdin filename (stream)."""
    object: str
    """Logical object held: a database name, or `globals`."""
    format: str
    size_bytes: int
    sha256: str
    snapshot_id: str | None = None
    """Stream mode only: the artifact lives in its own snapshot."""


class DatabaseOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    status: Literal["ok", "failed", "skipped"]
    error: str | None = None
    reason: str | None = None
    tables: dict[str, int] | None = None
    """Per-table row counts at dump time, compared by `verify --restore`."""
    objects: dict[str, int] | None = None
    """Object inventory counts by kind (table, view, index, ...)."""


class Verification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: int
    passed: bool
    method: str
    object: str | None = None
    detail: str | None = None


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = MANIFEST_SCHEMA_VERSION
    gorde_version: str
    run_id: str
    job: str
    source: str
    engine: str
    engine_variant: str | None = None
    server_version: str | None = None
    client_tool: str | None = None
    client_version: str | None = None
    argv: list[list[str]] = Field(default_factory=list)
    """Client command lines as executed, credentials redacted."""
    dump_format: str
    consistency: str
    cluster_consistent: bool = False
    mode: Literal["online", "cold"] = "online"
    staging: Literal["always", "never"]
    artifacts: list[ArtifactRecord] = Field(default_factory=list)
    databases: list[DatabaseOutcome] = Field(default_factory=list)
    pitr: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    status: Literal["ok", "partial", "failed"]
    verification: list[Verification] = Field(default_factory=list)
    restore_hints: dict[str, Any] = Field(default_factory=dict)

    def to_json(self) -> bytes:
        return self.model_dump_json(indent=2).encode() + b"\n"

    def max_verified_level(self) -> int:
        """Highest level every successfully dumped database passed; 0 if any check failed.

        Auxiliary artifacts (Postgres globals) are excluded: they are SQL text with no
        engine-level check, and the level describes the databases.
        """
        if not self.verification or any(not v.passed for v in self.verification):
            return 0
        databases = {d.name for d in self.databases if d.status == "ok"}
        if not databases:
            return 0
        best: dict[str, int] = dict.fromkeys(databases, 0)
        for v in self.verification:
            if v.object in best:
                best[v.object] = max(best[v.object], v.level)
        return min(best.values())


def read_manifest(data: bytes) -> Manifest:
    """Parse a manifest. A newer schema than this gorde understands is a hard refusal."""
    try:
        raw = json.loads(data)
    except json.JSONDecodeError as e:
        raise RepositoryError(f"manifest is not valid JSON: {e}", reason="manifest_invalid") from e
    if not isinstance(raw, dict):
        raise RepositoryError("manifest is not a JSON object", reason="manifest_invalid")
    version = raw.get("schema_version")
    if not isinstance(version, int):
        raise RepositoryError("manifest has no integer schema_version", reason="manifest_invalid")
    if version > MANIFEST_SCHEMA_VERSION:
        raise RepositoryError(
            f"manifest schema_version {version} is newer than this gorde supports "
            f"({MANIFEST_SCHEMA_VERSION}); upgrade gorde",
            reason="manifest_too_new",
            schema_version=version,
            supported=MANIFEST_SCHEMA_VERSION,
        )
    try:
        return Manifest.model_validate(raw)
    except ValidationError as e:
        raise RepositoryError(
            f"manifest failed validation: {e.errors()[0]['msg']} at "
            f"{'.'.join(str(p) for p in e.errors()[0]['loc'])}",
            reason="manifest_invalid",
        ) from e
