"""Fetch a snapshot's artifacts into a local directory and check their sha256."""

from __future__ import annotations

import shutil
from pathlib import Path

from gorde.core.errors import VerificationError
from gorde.core.hashing import sha256_file
from gorde.core.logging import Logger
from gorde.core.manifest import ArtifactRecord, Manifest, Verification
from gorde.core.snapshots import SnapshotInfo, snapshot_root
from gorde.restic.client import Restic

BULK_THRESHOLD = 8


def fetch_artifacts(
    restic: Restic,
    info: SnapshotInfo,
    dest: Path,
    *,
    only: list[str] | None = None,
    logger: Logger,
) -> list[tuple[ArtifactRecord, Path, Verification]]:
    """Dump each artifact out of restic into `dest`, verifying sha256 (level 1)."""
    manifest = info.manifest
    assert manifest is not None
    wanted = [
        a for a in manifest.artifacts if only is None or a.object in only or a.object == "globals"
    ]
    out: list[tuple[ArtifactRecord, Path, Verification]] = []
    bulk = len(wanted) > BULK_THRESHOLD and not any(a.snapshot_id for a in wanted)
    if bulk:
        # one `restic restore` for the whole tree: a data directory has thousands of files and a
        # `restic dump` per file opens the repository each time
        _bulk_restore(restic, info, wanted, dest, logger)
    for art in wanted:
        target = dest / art.path
        target.parent.mkdir(parents=True, exist_ok=True)
        if bulk:
            pass
        elif art.snapshot_id:
            # a stdin snapshot holds exactly one file at the tree root, on every platform
            restic.dump_to(art.snapshot_id, "/" + art.path, target)
        else:
            root = snapshot_root(info.snapshot)
            restic.dump_to(info.snapshot.id, f"{root}/{art.path}", target)
        digest, size = sha256_file(target)
        passed = digest == art.sha256 and size == art.size_bytes
        v = Verification(
            level=1,
            passed=passed,
            method="sha256",
            object=art.object,
            detail=None
            if passed
            else f"expected {art.sha256[:12]}/{art.size_bytes}b, got {digest[:12]}/{size}b",
        )
        if not passed:
            logger.error(
                "artifact sha256 mismatch",
                reason="verify_sha256_mismatch",
                artifact=art.path,
                detail=v.detail,
            )
        out.append((art, target, v))
    return out


def _bulk_restore(
    restic: Restic, info: SnapshotInfo, wanted: list[ArtifactRecord], dest: Path, logger: Logger
) -> None:
    root = snapshot_root(info.snapshot)
    scratch = dest / ".restic-restore"
    scratch.mkdir(parents=True, exist_ok=True)
    includes = [f"{root}/{a.path}" for a in wanted] if len(wanted) < 200 else []
    restic.restore(info.snapshot.id, scratch, include=includes)
    restored_root = scratch / root.lstrip("/")
    logger.debug("bulk restore fetched", files=len(wanted), root=str(restored_root))
    for art in wanted:
        src = restored_root / art.path
        target = dest / art.path
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.exists():
            src.replace(target)
    shutil.rmtree(scratch, ignore_errors=True)


def require_all_passed(results: list[tuple[ArtifactRecord, Path, Verification]]) -> None:
    bad = [(a, v) for a, _, v in results if not v.passed]
    if bad:
        raise VerificationError(
            "artifact integrity failed: " + "; ".join(f"{a.path}: {v.detail}" for a, v in bad),
            reason="verify_sha256_mismatch",
            artifacts=[a.path for a, _ in bad],
        )


def manifest_for(info: SnapshotInfo) -> Manifest:
    assert info.manifest is not None
    return info.manifest
