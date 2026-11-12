from datetime import UTC, datetime

import pytest

from gorde.core.errors import RepositoryError
from gorde.core.manifest import (
    MANIFEST_SCHEMA_VERSION,
    ArtifactRecord,
    DatabaseOutcome,
    Manifest,
    Verification,
    read_manifest,
)


def _manifest() -> Manifest:
    now = datetime.now(UTC)
    return Manifest(
        gorde_version="0.1.0",
        run_id="r1",
        job="j",
        source="s",
        engine="fake",
        dump_format="fake_text",
        consistency="none",
        staging="always",
        artifacts=[
            ArtifactRecord(
                path="a.txt", object="a", format="fake_text", size_bytes=3, sha256="x" * 64
            )
        ],
        databases=[DatabaseOutcome(name="a", status="ok")],
        started_at=now,
        finished_at=now,
        duration_seconds=0.0,
        status="ok",
        verification=[Verification(level=1, passed=True, method="sha256", object="a")],
    )


def test_round_trip() -> None:
    m = _manifest()
    again = read_manifest(m.to_json())
    assert again == m
    assert again.schema_version == MANIFEST_SCHEMA_VERSION


def test_newer_schema_is_refused() -> None:
    m = _manifest()
    data = m.to_json().replace(b'"schema_version": 1', b'"schema_version": 99')
    with pytest.raises(RepositoryError) as ei:
        read_manifest(data)
    assert ei.value.reason == "manifest_too_new"


def test_invalid_manifest() -> None:
    with pytest.raises(RepositoryError) as ei:
        read_manifest(b"not json")
    assert ei.value.reason == "manifest_invalid"
    with pytest.raises(RepositoryError) as ei:
        read_manifest(b'{"schema_version": 1, "unknown": 1}')
    assert ei.value.reason == "manifest_invalid"


def test_max_verified_level() -> None:
    m = _manifest()
    assert m.max_verified_level() == 1
    m.verification.append(Verification(level=2, passed=False, method="x", object="a"))
    assert m.max_verified_level() == 0
    m.verification = []
    assert m.max_verified_level() == 0
    # an auxiliary artifact with only level 1 does not lower the databases' level
    m.verification = [
        Verification(level=2, passed=True, method="x", object="a"),
        Verification(level=1, passed=True, method="sha256", object="globals"),
    ]
    assert m.max_verified_level() == 2
