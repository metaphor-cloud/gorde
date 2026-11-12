"""Discovery: `restic snapshots --tag gorde --json` plus manifests. No local index."""

from __future__ import annotations

import re
from dataclasses import dataclass

from gorde.core.errors import RepositoryError
from gorde.core.manifest import MANIFEST_PATH, Manifest, read_manifest
from gorde.core.naming import TAG_ROOT
from gorde.restic.client import Restic, Snapshot


@dataclass
class SnapshotInfo:
    snapshot: Snapshot
    manifest: Manifest | None = None

    @property
    def job(self) -> str | None:
        return self.snapshot.tag_value("job")

    @property
    def engine(self) -> str | None:
        return self.snapshot.tag_value("engine")


def snapshot_root(snapshot: Snapshot) -> str:
    """The snapshot's top path as restic addresses it inside the tree.

    On Windows restic records `C:\\dir\\job` but addresses it as `/C/dir/job`.
    """
    if not snapshot.paths:
        raise RepositoryError(
            f"snapshot {snapshot.short_id} has no paths", reason="snapshot_no_paths"
        )
    return restic_tree_path(snapshot.paths[0])


def restic_tree_path(path: str) -> str:
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", path)
    if m:
        return "/" + m.group(1) + "/" + m.group(2).replace("\\", "/").rstrip("/")
    return path.rstrip("/")


def manifest_path_in(snapshot: Snapshot) -> str:
    return snapshot_root(snapshot) + "/" + MANIFEST_PATH


def read_snapshot_manifest(restic: Restic, snapshot: Snapshot) -> Manifest:
    data = restic.dump(snapshot.id, manifest_path_in(snapshot))
    return read_manifest(data)


def list_snapshots(
    restic: Restic, *, job: str | None = None, with_manifest: bool = False
) -> list[SnapshotInfo]:
    tags = [TAG_ROOT] + ([f"job:{job}"] if job else [])
    snaps = restic.snapshots(tags=tags)
    snaps.sort(key=lambda s: s.time)
    infos = [SnapshotInfo(snapshot=s) for s in snaps]
    if with_manifest:
        for info in infos:
            info.manifest = read_snapshot_manifest(restic, info.snapshot)
    return infos


def list_source_snapshots(
    restic: Restic, source: str, *, with_manifest: bool = True
) -> list[SnapshotInfo]:
    """Every gorde snapshot of one source across all jobs (bases and log segments together)."""
    snaps = restic.snapshots(tags=[TAG_ROOT, f"source:{source}"])
    snaps.sort(key=lambda s: s.time)
    infos = [SnapshotInfo(snapshot=s) for s in snaps]
    if with_manifest:
        for info in infos:
            info.manifest = read_snapshot_manifest(restic, info.snapshot)
    return infos


def resolve_snapshot(
    restic: Restic, job: str, selector: str, *, with_manifest: bool = True
) -> SnapshotInfo:
    """`latest`, or a snapshot id / short id. Returns the manifest unless told not to."""
    if selector == "latest":
        infos = list_snapshots(restic, job=job)
        if not infos:
            raise RepositoryError(
                f"no snapshots for job {job!r}", reason="snapshot_missing", job=job
            )
        info = infos[-1]
    else:
        snap = restic.snapshot(selector)
        if snap.tag_value("job") != job or TAG_ROOT not in snap.tags:
            raise RepositoryError(
                f"snapshot {snap.short_id} does not belong to job {job!r}",
                reason="snapshot_wrong_job",
                snapshot=snap.short_id,
                job=job,
            )
        info = SnapshotInfo(snapshot=snap)
    if with_manifest:
        info.manifest = read_snapshot_manifest(restic, info.snapshot)
    return info
