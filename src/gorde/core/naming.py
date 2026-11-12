"""Stable names. A timestamp in a filename silently costs dedup."""

from __future__ import annotations

import re

TAG_ROOT = "gorde"
TAG_ARTIFACT = "gorde-artifact"
TAG_VERIFY = "gorde-verify"


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def artifact_filename(job: str, obj: str, ext: str) -> str:
    """Deterministic from job + object. Never a timestamp."""
    return f"{safe_name(job)}__{safe_name(obj)}.{ext}"


def job_tags(
    job: str, engine: str, run_id: str, extra: list[str] | None = None, source: str | None = None
) -> list[str]:
    tags = [TAG_ROOT, f"job:{job}", f"engine:{engine}", f"run:{run_id}"]
    if source:
        tags.append(f"source:{source}")
    return tags + list(extra or [])


def artifact_tags(job: str, run_id: str, obj: str) -> list[str]:
    return [TAG_ARTIFACT, f"job:{job}", f"run:{run_id}", f"object:{obj}"]
