from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path

import pytest

from gorde.core.credentials import CredentialDir
from gorde.core.errors import PreflightError, RepositoryError, SourceError
from gorde.core.snapshots import restic_tree_path
from gorde.restic.client import MIN_RESTIC, Restic

pytestmark = pytest.mark.restic


@pytest.fixture
def restic(repo: Path) -> Iterator[Restic]:
    with CredentialDir() as creds:
        pw = creds.write("pw", "test-password")
        r = Restic(str(repo), password_file=pw)
        r.check_version()
        r.init()
        yield r


def test_version_floor() -> None:
    assert MIN_RESTIC.parts == (0, 14)


def test_missing_binary_is_preflight(tmp_path: Path) -> None:
    r = Restic(str(tmp_path), password_file=tmp_path / "pw", binary="restic-does-not-exist")
    with pytest.raises(PreflightError) as ei:
        r.check_version()
    assert ei.value.reason == "restic_missing"


def test_uninitialized_repo(tmp_path: Path, restic_required: None) -> None:
    pw = tmp_path / "pw"
    pw.write_text("x", encoding="utf-8")
    r = Restic(str(tmp_path / "norepo"), password_file=pw)
    assert r.is_initialized() is False


def test_wrong_password_classified(restic: Restic, tmp_path: Path) -> None:
    bad = tmp_path / "bad"
    bad.write_text("wrong", encoding="utf-8")
    r = Restic(restic.url, password_file=bad)
    with pytest.raises(RepositoryError) as ei:
        r.snapshots()
    assert ei.value.reason == "repo_wrong_password"


def test_backup_snapshots_dump_forget(restic: Restic, tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hello", encoding="utf-8")
    (src / ".gorde").mkdir()
    (src / ".gorde" / "manifest.json").write_text("{}", encoding="utf-8")
    s1 = restic.backup([src], tags=["gorde", "job:x", "run:1"])
    assert s1.files_new == 2
    (src / "a.txt").write_text("hello again", encoding="utf-8")
    s2 = restic.backup([src], tags=["gorde", "job:x", "run:2"])
    assert s2.files_changed == 1
    snaps = restic.snapshots(tags=["gorde", "job:x"])
    assert [s.id for s in snaps] == [s1.snapshot_id, s2.snapshot_id]
    assert snaps[1].tag_value("run") == "2"
    assert restic.dump(s2.snapshot_id, f"{restic_tree_path(str(src))}/a.txt") == b"hello again"
    out = tmp_path / "out.txt"
    assert restic.dump_to(s1.snapshot_id, f"{restic_tree_path(str(src))}/a.txt", out) == 5
    assert out.read_text(encoding="utf-8") == "hello"
    plan = restic.forget(tags=["gorde", "job:x"], keep={"last": 1}, dry_run=True, group_by="")
    assert [s.id for s in plan.remove] == [s1.snapshot_id]
    assert [s.id for s in plan.keep] == [s2.snapshot_id]
    assert len(restic.snapshots()) == 2
    restic.forget_snapshots([s1.snapshot_id])
    assert [s.id for s in restic.snapshots()] == [s2.snapshot_id]
    assert "no errors were found" in restic.check().lower()


def test_backup_stdin_saves_no_snapshot_when_the_producer_fails(restic: Restic) -> None:
    calls: list[int] = []

    def producer_failed() -> None:
        calls.append(1)
        raise SourceError("dump client exited 1", reason="fake_fail")

    with pytest.raises(SourceError):
        restic.backup_stdin(
            io.BytesIO(b"y" * (3 << 20)),
            filename="job__db.dump",
            tags=["gorde-artifact"],
            before_eof=producer_failed,
        )
    assert calls == [1]
    # restic is killed before EOF, so nothing needs forgetting (which takes delete rights)
    assert restic.snapshots() == []
    ok = restic.backup_stdin(
        io.BytesIO(b"z"), filename="job__db.dump", tags=["gorde-artifact"], before_eof=calls.clear
    )
    assert calls == [] and [s.id for s in restic.snapshots()] == [ok.summary.snapshot_id]


def test_backup_stdin_hashes_and_is_stable(restic: Restic) -> None:
    import hashlib

    payload = b"x" * (3 << 20)
    r1 = restic.backup_stdin(io.BytesIO(payload), filename="job__db.dump", tags=["gorde-artifact"])
    assert r1.sha256 == hashlib.sha256(payload).hexdigest()
    assert r1.size_bytes == len(payload)
    r2 = restic.backup_stdin(io.BytesIO(payload), filename="job__db.dump", tags=["gorde-artifact"])
    assert r2.summary.data_added < 4096, "identical stdin content must dedup fully"
    snap = restic.snapshot(r2.summary.snapshot_id)
    assert restic.dump(r2.summary.snapshot_id, "/job__db.dump") == payload
    assert [Path(x).name for x in snap.paths] == ["job__db.dump"]
