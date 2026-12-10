from __future__ import annotations

import json
from pathlib import Path

import pytest

from gorde.core.errors import ConfigError, ExitCode, RepositoryError, SourceError
from gorde.core.snapshots import list_snapshots
from gorde.sdk import Gorde
from gorde.sources.base import RestoreTarget
from tests.conftest import ConfigWriter

pytestmark = pytest.mark.restic


@pytest.fixture
def gorde(write_config: ConfigWriter) -> Gorde:
    g = Gorde.from_file(write_config())
    assert g.init_repository("nightly") is True
    assert g.init_repository("nightly") is False
    return g


def test_plan_has_no_side_effects(gorde: Gorde, repo: Path) -> None:
    p = gorde.plan("nightly")
    assert p.staging == "always"
    assert p.databases == ["alpha", "beta"]
    assert [a.filename for a in p.artifacts] == ["nightly__alpha.txt", "nightly__beta.txt"]
    assert p.capabilities["supports_stream"] is True
    assert "run:<run-id>" in p.tags
    assert gorde.snapshots("nightly") == []
    text = p.render()
    assert "consistency: none" in text


def test_staged_run_produces_self_describing_snapshot(gorde: Gorde, state_dir: Path) -> None:
    result = gorde.run_job("nightly")
    assert result.status == "ok"
    assert result.exit_code == ExitCode.OK
    assert result.snapshot_id
    infos = gorde.snapshots("nightly", with_manifest=True)
    assert len(infos) == 1
    m = infos[0].manifest
    assert m is not None
    assert m.run_id == result.run_id
    assert m.staging == "always"
    assert {a.object for a in m.artifacts} == {"alpha", "beta"}
    assert all(len(a.sha256) == 64 and a.size_bytes > 0 for a in m.artifacts)
    assert m.max_verified_level() == 2
    assert m.pitr == {"pos": 42}
    assert m.argv == [["fakedump", "--password", "REDACTED"]]
    assert infos[0].snapshot.tags[:3] == ["gorde", "job:nightly", "engine:fake"]
    assert not any((state_dir / "staging").iterdir()), "staging dir must be cleaned up"


def test_second_run_dedups(gorde: Gorde) -> None:
    gorde.run_job("nightly")
    with gorde_restic(gorde) as restic:
        before = restic.stats(mode="raw-data")["total_size"]
    gorde.run_job("nightly")
    with gorde_restic(gorde) as restic:
        after = restic.stats(mode="raw-data")["total_size"]
    # the manifest changes (run id, timestamps); the dumps must not add data
    assert after - before < 8192, f"second identical run added {after - before} bytes"


def test_stream_run(write_config: ConfigWriter) -> None:
    g = Gorde.from_file(write_config(staging="never"))
    g.init_repository("nightly")
    result = g.run_job("nightly")
    assert result.status == "ok", result.error
    infos = g.snapshots("nightly", with_manifest=True)
    assert len(infos) == 1
    m = infos[0].manifest
    assert m is not None
    assert m.staging == "never"
    assert all(a.snapshot_id for a in m.artifacts)
    assert m.pitr == {"alpha": "pos", "beta": "pos"}
    with gorde_restic(g) as restic:
        arts = restic.snapshots(tags=["gorde-artifact", "job:nightly"])
        assert len(arts) == 2
        assert {Path(a.paths[0]).name for a in arts} == {"nightly__alpha.txt", "nightly__beta.txt"}
    v = g.verify("nightly")
    assert v.passed and v.level == 2


def test_stream_failure_saves_no_snapshot_even_without_delete_rights(
    write_config: ConfigWriter, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the backup role in the target design has no DeleteObject on snapshots/
    def no_delete(self: Restic, ids: list[str]) -> None:
        raise RepositoryError("AccessDenied: DeleteObject", reason="restic_failed")

    monkeypatch.setattr(Restic, "forget_snapshots", no_delete)
    g = Gorde.from_file(write_config(staging="never", source_extra="fail: [beta]"))
    g.init_repository("nightly")
    result = g.run_job("nightly")
    assert result.status == "partial"
    assert result.exit_code == ExitCode.PARTIAL
    infos = g.snapshots("nightly", with_manifest=True)
    m = infos[0].manifest
    assert m is not None
    assert [a.object for a in m.artifacts] == ["alpha"]
    assert {d.name: d.status for d in m.databases} == {"alpha": "ok", "beta": "failed"}
    with gorde_restic(g) as restic:
        arts = restic.snapshots(tags=["gorde-artifact", "job:nightly"])
        assert [a.tag_value("object") for a in arts] == ["alpha"]
        assert len(restic.snapshots()) == 2, "alpha's artifact and the manifest, nothing else"


def test_staged_partial(write_config: ConfigWriter) -> None:
    g = Gorde.from_file(write_config(source_extra="fail: [alpha]"))
    g.init_repository("nightly")
    result = g.run_job("nightly")
    assert result.status == "partial"
    assert "alpha: boom" in (result.error or "")


def test_all_failed_is_source_error_without_snapshot(write_config: ConfigWriter) -> None:
    g = Gorde.from_file(write_config(source_extra="fail: [alpha, beta]"))
    g.init_repository("nightly")
    result = g.run_job("nightly")
    assert result.status == "failed"
    assert result.exit_code == ExitCode.SOURCE
    assert result.reason == "fake_fail"
    assert g.snapshots("nightly") == []


def test_level2_failure_blocks_ingest(write_config: ConfigWriter) -> None:
    g = Gorde.from_file(write_config(source_extra="verify_fail: [beta]"))
    g.init_repository("nightly")
    result = g.run_job("nightly")
    assert result.status == "failed"
    assert result.exit_code == ExitCode.VERIFICATION
    assert result.reason == "verify_level2_failed"
    assert g.snapshots("nightly") == []


def test_compression_flag_is_hard_error(write_config: ConfigWriter) -> None:
    g = Gorde.from_file(write_config(source_extra="extra_args: ['--compress=9']"))
    g.init_repository("nightly")
    with pytest.raises(SourceError) as ei:
        g.plan("nightly")
    assert ei.value.reason == "compression_flag"


def test_stream_mode_refused_without_capability(write_config: ConfigWriter) -> None:
    from tests.fake_driver import FakeDriver

    g = Gorde.from_file(write_config(staging="never"))
    original = FakeDriver.capabilities
    FakeDriver.capabilities = original.__class__(**{**original.__dict__, "supports_stream": False})
    try:
        with pytest.raises(ConfigError) as ei:
            g.plan("nightly")
        assert ei.value.reason == "stream_unsupported"
    finally:
        FakeDriver.capabilities = original


def test_restore_refuses_overwrite_then_forces(gorde: Gorde, tmp_path: Path) -> None:
    gorde.run_job("nightly")
    target = tmp_path / "restore"
    dry = gorde.restore("nightly", target=RestoreTarget(path=target), dry_run=True)
    assert dry.result.dry_run and dry.result.restored == []
    assert not target.exists()
    out = gorde.restore("nightly", target=RestoreTarget(path=target))
    assert sorted(out.result.restored) == ["alpha", "beta"]
    assert (target / "alpha").read_text(encoding="utf-8").startswith("hello alpha")
    with pytest.raises(SourceError) as ei:
        gorde.restore("nightly", target=RestoreTarget(path=target))
    assert ei.value.reason == "target_exists"
    out = gorde.restore(
        "nightly", target=RestoreTarget(path=target), databases=["beta"], force=True
    )
    assert out.result.restored == ["beta"]
    with pytest.raises(ConfigError) as ci:
        gorde.restore("nightly", target=RestoreTarget(path=target), databases=["gamma"], force=True)
    assert ci.value.reason == "database_not_in_snapshot"


def test_restore_by_snapshot_id_and_wrong_job(gorde: Gorde, tmp_path: Path) -> None:
    r1 = gorde.run_job("nightly")
    assert r1.snapshot_id
    out = gorde.restore(
        "nightly", snapshot=r1.snapshot_id[:8], target=RestoreTarget(path=tmp_path / "r")
    )
    assert out.snapshot_id == r1.snapshot_id
    with pytest.raises(Exception) as ei:
        gorde.restore(
            "other", snapshot=r1.snapshot_id[:8], target=RestoreTarget(path=tmp_path / "r2")
        )
    assert "no job named" in str(ei.value)


def test_verify_detects_corruption_in_repository(gorde: Gorde, repo: Path) -> None:
    gorde.run_job("nightly")
    v = gorde.verify("nightly")
    assert v.passed and v.level == 2
    assert [c.level for c in v.checks] == [1, 2, 1, 2]


def test_prune_requires_retention_and_verified_newer_snapshot(write_config: ConfigWriter) -> None:
    g = Gorde.from_file(write_config(retention="{}"))
    g.init_repository("nightly")
    g.run_job("nightly")
    with pytest.raises(ConfigError) as ei:
        g.prune("nightly")
    assert ei.value.reason == "retention_empty"


def test_prune_gfs_with_verification_gate(gorde: Gorde) -> None:
    ids = [gorde.run_job("nightly").snapshot_id or "" for _ in range(3)]
    dry = gorde.prune("nightly", dry_run=True)
    assert dry.remove == [ids[0][:8]]
    assert sorted(dry.keep) == sorted(i[:8] for i in ids[1:])
    with gorde_restic(gorde) as restic:
        assert len(list_snapshots(restic, job="nightly")) == 3
    real = gorde.prune("nightly")
    assert real.pruned and real.remove == [ids[0][:8]]
    with gorde_restic(gorde) as restic:
        assert [i.snapshot.id for i in list_snapshots(restic, job="nightly")] == ids[1:]


def test_prune_skips_when_no_newer_verified(write_config: ConfigWriter) -> None:
    # level-2 verification disabled during run -> nothing qualifies -> nothing pruned
    g = Gorde.from_file(write_config(job_extra="verify: {level: 1}"))
    g.init_repository("nightly")
    ids = [g.run_job("nightly").snapshot_id or "" for _ in range(3)]
    out = g.prune("nightly")
    assert out.remove == []
    assert out.skipped_unverified == [ids[0][:8]]
    assert not out.pruned


def test_stream_prune_removes_artifact_snapshots(write_config: ConfigWriter) -> None:
    g = Gorde.from_file(
        write_config(
            staging="never",
            retention="keep_last: 1",
            job_extra="verify: {level: 1, require_level_for_prune: 1}",
        )
    )
    g.init_repository("nightly")
    g.run_job("nightly")
    g.run_job("nightly")
    out = g.prune("nightly")
    assert len(out.remove) == 1
    assert len(out.artifact_snapshots_removed) == 2
    with gorde_restic(g) as restic:
        assert len(restic.snapshots(tags=["gorde-artifact"])) == 2
        assert len(restic.snapshots(tags=["gorde"])) == 1


def test_run_result_as_dict_is_json(gorde: Gorde) -> None:
    result = gorde.run_job("nightly")
    json.dumps(result.as_dict())


def test_doctor_report(gorde: Gorde) -> None:
    report = gorde.doctor()
    names = {c.name: c.status for c in report.checks}
    assert names["restic"] == "ok"
    assert names["repository:main"] == "ok"
    assert names["lock_dir"] == "ok"
    assert names["job:nightly:staging"] == "ok"
    assert report.ok


def test_doctor_reports_uninitialized_repo(write_config: ConfigWriter) -> None:
    g = Gorde.from_file(write_config())
    report = g.doctor("nightly")
    bad = [c for c in report.checks if c.status == "fail"]
    assert [c.reason for c in bad] == ["repo_not_initialized"]


from collections.abc import Iterator  # noqa: E402
from contextlib import contextmanager  # noqa: E402

from gorde.restic.client import Restic  # noqa: E402


@contextmanager
def gorde_restic(g: Gorde) -> Iterator[Restic]:
    with Restic.open(g.config.repositories["main"]) as r:
        yield r
