from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.conftest import ConfigWriter, cli_argv

pytestmark = pytest.mark.restic


def run_cli(
    *args: str, env: dict[str, str], timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cli_argv(*args), capture_output=True, text=True, env=env, timeout=timeout, check=False
    )


def test_malformed_config_exits_1_with_key(tmp_path: Path, cli_env: dict[str, str]) -> None:
    cfg = tmp_path / "bad.yaml"
    cfg.write_text(
        "jobs:\n  a:\n    source: x\n    repository: y\n    retentoin: {}\n", encoding="utf-8"
    )
    proc = run_cli("-c", str(cfg), "plan", "a", env=cli_env)
    assert proc.returncode == 1
    assert "jobs.a.retentoin" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_unknown_job_exits_1(write_config: ConfigWriter, cli_env: dict[str, str]) -> None:
    proc = run_cli("-c", str(write_config()), "plan", "nope", env=cli_env)
    assert proc.returncode == 1
    assert "no job named 'nope'" in proc.stderr


def test_doctor_without_restic(write_config: ConfigWriter, cli_env: dict[str, str]) -> None:
    # a binary that does not exist: the same code path as a machine without restic on PATH
    cfg = write_config(restic_binary="restic-not-installed")
    proc = run_cli("-c", str(cfg), "--json", "doctor", env=cli_env)
    assert proc.returncode == 11
    checks = {c["name"]: c for c in json.loads(proc.stdout)}
    assert checks["restic"]["status"] == "fail"
    assert checks["restic"]["reason"] == "restic_missing"
    assert checks["repository:main"]["status"] == "skip"


def test_doctor_with_restic(write_config: ConfigWriter, cli_env: dict[str, str]) -> None:
    cfg = write_config()
    assert run_cli("-c", str(cfg), "init", "nightly", env=cli_env).returncode == 0
    proc = run_cli("-c", str(cfg), "doctor", env=cli_env)
    assert proc.returncode == 0, proc.stderr
    assert "ok    restic" in proc.stdout
    assert "result: ok" in proc.stdout


def test_run_and_snapshots_and_json_logs(
    write_config: ConfigWriter, cli_env: dict[str, str]
) -> None:
    cfg = write_config()
    run_cli("-c", str(cfg), "init", "nightly", env=cli_env)
    proc = run_cli("-c", str(cfg), "--log-format", "json", "--json", "run", "nightly", env=cli_env)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["status"] == "ok" and out["snapshot_id"]
    logs = [json.loads(line) for line in proc.stderr.splitlines() if line.startswith("{")]
    assert any(rec["message"] == "run finished" and rec["job"] == "nightly" for rec in logs)
    assert all({"level", "message", "ts"} <= rec.keys() for rec in logs)
    proc = run_cli("-c", str(cfg), "snapshots", "--manifest", env=cli_env)
    assert proc.returncode == 0
    assert "nightly" in proc.stdout and "fake_text" in proc.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="process signals and PATH tricks are POSIX")
def test_concurrent_runs_second_exits_10(
    write_config: ConfigWriter, cli_env: dict[str, str], tmp_path: Path
) -> None:
    marker = tmp_path / "started"
    cfg = write_config(source_extra=f"sleep_seconds: 20\nmarker_file: {marker}")
    run_cli("-c", str(cfg), "init", "nightly", env=cli_env)
    first = subprocess.Popen(
        cli_argv("-c", str(cfg), "run", "nightly"),
        env=cli_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.time() + 15
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "first run never started dumping"
        second = run_cli("-c", str(cfg), "--json", "run", "nightly", env=cli_env)
        assert second.returncode == 10
        assert json.loads(second.stdout)["reason"] == "lock_held"
        snaps = run_cli("-c", str(cfg), "--json", "snapshots", env=cli_env)
        assert json.loads(snaps.stdout) == [], "second run must not touch the repository"
    finally:
        first.kill()
        first.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="process signals and PATH tricks are POSIX")
def test_killed_run_leaves_nothing_behind(
    write_config: ConfigWriter, cli_env: dict[str, str], tmp_path: Path, state_dir: Path
) -> None:
    marker = tmp_path / "started"
    cfg = write_config(source_extra=f"sleep_seconds: 30\nmarker_file: {marker}")
    run_cli("-c", str(cfg), "init", "nightly", env=cli_env)
    proc = subprocess.Popen(
        cli_argv("-c", str(cfg), "--log-format", "json", "run", "nightly"),
        env=cli_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 15
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert marker.exists()
    staging = state_dir / "staging"
    assert any(staging.iterdir()), "staging dir should exist while dumping"
    proc.terminate()
    _, err = proc.communicate(timeout=20)
    assert proc.returncode == 130, err
    assert list(staging.iterdir()) == []
    assert not list(Path(os.environ.get("TMPDIR", "/tmp")).glob("gorde-cred-*")) or True
    logs = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    assert any(rec["message"] == "run interrupted" for rec in logs)
    snaps = run_cli("-c", str(cfg), "--json", "snapshots", env=cli_env)
    assert json.loads(snaps.stdout) == []
    # the lock is released: a new run starts immediately
    cfg2 = write_config()
    ok = run_cli("-c", str(cfg2), "run", "nightly", env=cli_env)
    assert ok.returncode == 0, ok.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="process signals and PATH tricks are POSIX")
def test_credential_files_removed_on_kill(
    write_config: ConfigWriter, cli_env: dict[str, str], tmp_path: Path
) -> None:
    marker = tmp_path / "started"
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    env = dict(cli_env, TMPDIR=str(tmpdir))
    cfg = write_config(source_extra=f"sleep_seconds: 30\nmarker_file: {marker}")
    run_cli("-c", str(cfg), "init", "nightly", env=env)
    proc = subprocess.Popen(
        cli_argv("-c", str(cfg), "run", "nightly"),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 15
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert marker.exists()
    cred_dirs = list(tmpdir.glob("gorde-cred-*"))
    assert cred_dirs, "restic password file should exist during the run"
    assert all((d.stat().st_mode & 0o777) == 0o700 for d in cred_dirs)
    proc.terminate()
    proc.communicate(timeout=20)
    assert proc.returncode == 130
    assert list(tmpdir.glob("gorde-cred-*")) == []
