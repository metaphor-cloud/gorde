"""Point-in-time recovery: bases, segments, chains, and `--at` resolution.

A *base* is a snapshot a recovery can start from (physical base backup, native full backup,
or a logical dump with binlog coordinates). A *segment snapshot* holds log segments shipped
since the previous run (WAL files, binlogs, or a native log backup). A chain is a base plus
the contiguous segments that follow it. Gaps are named, never papered over.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any

from gorde.core.errors import RepositoryError, VerificationError
from gorde.core.manifest import Manifest
from gorde.core.snapshots import SnapshotInfo

BASE_FORMATS: dict[str, tuple[str, ...]] = {
    "postgres": ("pg_basebackup",),
    "mysql": ("mysql_logical",),
    "mssql": ("mssql_native_full",),
}
SEGMENT_FORMATS: dict[str, str] = {
    "postgres": "pg_wal",
    "mysql": "mysql_binlog",
    "mssql": "mssql_native_log",
}


STANDALONE_BASES = frozenset({"mysql_logical", "mssql_native_full"})
"""Bases that also restore on their own; only a physical base needs its WAL to be usable."""


def is_base(manifest: Manifest) -> bool:
    return manifest.dump_format in BASE_FORMATS.get(manifest.engine, ())


def requires_chain(manifest: Manifest) -> bool:
    """Snapshots that cannot be restored without `--at`: log segments and physical bases."""
    return is_segment(manifest) or (
        is_base(manifest) and manifest.dump_format not in STANDALONE_BASES
    )


def is_segment(manifest: Manifest) -> bool:
    return manifest.dump_format == SEGMENT_FORMATS.get(manifest.engine)


def parse_at(text: str) -> datetime:
    """`latest`, ISO-8601 (with or without offset; naive means local time), or unix seconds."""
    if text == "latest":
        return datetime.max.replace(tzinfo=UTC)
    if re.fullmatch(r"\d{9,}", text):
        return datetime.fromtimestamp(int(text), tz=UTC)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as e:
        raise VerificationError(
            f"--at must be ISO-8601, unix seconds or `latest`: {text!r}", reason="at_invalid"
        ) from e
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


@dataclass
class Segment:
    """One log file inside a segment snapshot."""

    name: str
    path: str
    snapshot: SnapshotInfo
    sha256: str
    size_bytes: int
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Chain:
    base: SnapshotInfo
    segments: list[Segment]
    target: datetime
    notes: list[str] = field(default_factory=list)

    @property
    def base_manifest(self) -> Manifest:
        assert self.base.manifest is not None
        return self.base.manifest


@dataclass
class ChainReport:
    """Result of walking a source's segment snapshots for contiguity."""

    engine: str
    segments: list[Segment]
    gaps: list[str]
    bases: list[SnapshotInfo]

    @property
    def ok(self) -> bool:
        return not self.gaps


SEGMENTS_PER_LOG = 256  # 16 MiB segments, the default wal_segment_size


def _wal_key(name: str) -> tuple[int, int] | None:
    """WAL segment `TTTTTTTTXXXXXXXXYYYYYYYY` -> (timeline, absolute segment number).

    Assumes the default 16 MiB wal_segment_size (256 segments per log id); a cluster built with
    another size would make contiguity checks report false gaps.
    """
    if not re.fullmatch(r"[0-9A-F]{24}", name):
        return None
    tl = int(name[:8], 16)
    log = int(name[8:16], 16)
    seg = int(name[16:], 16)
    return tl, log * SEGMENTS_PER_LOG + seg


def _binlog_key(name: str) -> int | None:
    m = re.fullmatch(r".+\.(\d{6,})", name)
    return int(m.group(1)) if m else None


def segments_of(infos: list[SnapshotInfo]) -> list[Segment]:
    out: list[Segment] = []
    for info in infos:
        m = info.manifest
        if m is None or not is_segment(m):
            continue
        for a in m.artifacts:
            meta = m.pitr.get(a.object, {}) if isinstance(m.pitr.get(a.object), dict) else {}
            out.append(
                Segment(
                    name=a.object,
                    path=a.path,
                    snapshot=info,
                    sha256=a.sha256,
                    size_bytes=a.size_bytes,
                    meta=meta,
                )
            )
    return out


def check_contiguity(engine: str, segments: list[Segment]) -> list[str]:
    """Names of missing segments (or LSN gaps for SQL Server) between consecutive segments."""
    if engine == "postgres":
        return _wal_gaps(segments)
    if engine == "mysql":
        return _binlog_gaps(segments)
    if engine == "mssql":
        return _lsn_gaps(segments)
    return []


def _wal_gaps(segments: list[Segment]) -> list[str]:
    gaps: list[str] = []
    keyed: list[tuple[tuple[int, int], Segment]] = []
    for seg in segments:
        wal = _wal_key(seg.name)
        if wal is not None:
            keyed.append((wal, seg))
    keyed.sort(key=lambda t: t[0])
    for (prev_key, _), (key, _) in pairwise(keyed):
        if key[0] != prev_key[0]:
            continue  # timeline switch: history files describe it, contiguity restarts
        expected = prev_key[1] + 1
        while expected < key[1]:
            gaps.append(
                f"{key[0]:08X}{(expected // SEGMENTS_PER_LOG):08X}{(expected % SEGMENTS_PER_LOG):08X}"
            )
            expected += 1
            if len(gaps) > 50:
                gaps.append("...")
                return gaps
    return gaps


def _binlog_gaps(segments: list[Segment]) -> list[str]:
    gaps: list[str] = []
    keyed: list[tuple[int, Segment]] = []
    for seg in segments:
        num = _binlog_key(seg.name)
        if num is not None:
            keyed.append((num, seg))
    keyed.sort(key=lambda t: t[0])
    for (prev_num, prev), (num, _) in pairwise(keyed):
        stem = prev.name.rsplit(".", 1)[0]
        gaps.extend(f"{stem}.{missing:06d}" for missing in range(prev_num + 1, num))
    return gaps


def _lsn_gaps(segments: list[Segment]) -> list[str]:
    """SQL Server log chains are per database: FirstLSN must not exceed the previous LastLSN."""
    gaps: list[str] = []
    by_db: dict[str, list[Segment]] = {}
    for seg in segments:
        by_db.setdefault(seg.name, []).append(seg)
    for name, segs in sorted(by_db.items()):
        ordered = sorted(segs, key=lambda s: int(s.meta.get("first_lsn", 0)))
        for prev, cur in pairwise(ordered):
            if int(cur.meta.get("first_lsn", 0)) > int(prev.meta.get("last_lsn", 0)):
                gaps.append(
                    f"{name}: log backup covering LSN {prev.meta.get('last_lsn')} to "
                    f"{cur.meta.get('first_lsn')} (between {prev.snapshot.snapshot.short_id} and "
                    f"{cur.snapshot.snapshot.short_id})"
                )
    return gaps


def resolve_chain(engine: str, infos: list[SnapshotInfo], at: datetime) -> Chain:
    """Pick the newest base finished before `at` and the segments needed to reach `at`.

    Refuses, naming the missing piece, when the chain is incomplete or does not reach `at`.
    """
    bases = [
        i
        for i in infos
        if i.manifest is not None and is_base(i.manifest) and i.manifest.status == "ok"
    ]
    candidates = [b for b in bases if b.manifest is not None and b.manifest.finished_at <= at]
    if not candidates:
        raise RepositoryError(
            f"no base snapshot finished before {at.isoformat()}"
            + (
                f"; earliest base is {bases[0].manifest.finished_at.isoformat()}"
                if bases and bases[0].manifest
                else ""
            ),
            reason="pitr_no_base",
        )
    base = max(
        candidates,
        key=lambda b: b.manifest.finished_at if b.manifest else datetime.min.replace(tzinfo=UTC),
    )
    base_m = base.manifest
    assert base_m is not None
    after = [
        i
        for i in infos
        if i.manifest is not None and is_segment(i.manifest) and i.manifest.status == "ok"
    ]
    after.sort(key=lambda i: i.snapshot.time)
    all_segments = segments_of(after)
    needed = _segments_from_base(engine, base_m, all_segments)
    gaps = check_contiguity(engine, needed)
    if gaps:
        raise RepositoryError(
            f"log chain from base {base.snapshot.short_id} is incomplete; missing: {', '.join(gaps[:5])}",
            reason="pitr_chain_gap",
            missing=gaps,
        )
    if at != datetime.max.replace(tzinfo=UTC):
        latest_shipped = max(
            (s.snapshot.manifest.finished_at for s in needed if s.snapshot.manifest), default=None
        )
        if latest_shipped is None or latest_shipped < at:
            shipped = latest_shipped.isoformat() if latest_shipped else "never"
            raise RepositoryError(
                f"log segments reach {shipped}, which is before the requested {at.isoformat()}; "
                "the recovery point is not covered yet",
                reason="pitr_not_covered",
                covered_until=shipped,
            )
        # keep every segment snapshot up to and including the first one shipped after `at`
        cutoff_snapshots: list[str] = []
        for info in after:
            m = info.manifest
            assert m is not None
            cutoff_snapshots.append(info.snapshot.id)
            if m.finished_at >= at:
                break
        needed = [s for s in needed if s.snapshot.snapshot.id in cutoff_snapshots]
    return Chain(base=base, segments=needed, target=at)


def _segments_from_base(engine: str, base: Manifest, segments: list[Segment]) -> list[Segment]:
    """Drop segments that end before the base starts; keep everything after."""
    if engine == "postgres":
        start = str(base.pitr.get("start_wal_segment") or "")
        wal_start = _wal_key(start)
        if wal_start is None:
            return segments
        return [s for s in segments if (k := _wal_key(s.name)) is None or k >= wal_start]
    if engine == "mysql":
        coords = next(
            (v for v in base.pitr.values() if isinstance(v, dict) and v.get("binlog_file")), None
        )
        if not coords:
            return segments
        binlog_start = _binlog_key(str(coords["binlog_file"]))
        if binlog_start is None:
            return segments
        return [s for s in segments if (b := _binlog_key(s.name)) is None or b >= binlog_start]
    if engine == "mssql":
        coords = next(
            (v for v in base.pitr.values() if isinstance(v, dict) and v.get("last_lsn")), None
        )
        if not coords:
            return segments
        base_last = int(coords["last_lsn"])
        return [s for s in segments if int(s.meta.get("last_lsn", 0)) > base_last]
    return segments
