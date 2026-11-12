"""docs/disaster-recovery.md, executed: restore with nothing but the repository and its key."""

from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

import pytest

from tests.conftest import cli_argv
from tests.test_sqlite import inventory, make_db

pytestmark = pytest.mark.restic


def test_restore_from_bucket_and_key_only(
    tmp_path: Path, repo: Path, state_dir: Path, cli_env: dict[str, str]
) -> None:
    # --- the machine that took the backups
    db = tmp_path / "prod" / "app.sqlite"
    db.parent.mkdir()
    keeper = make_db(db)
    key = tmp_path / "repo.key"
    key.write_text("test-password\n", encoding="utf-8")
    prod_cfg = tmp_path / "prod.yaml"
    prod_cfg.write_text(
        textwrap.dedent(
            f"""
            lock_dir: {state_dir / "prod-locks"}
            staging_path: {state_dir / "prod-staging"}
            sources: {{app: {{engine: sqlite, path: {db}}}}}
            repositories: {{main: {{url: {repo}, password: file:{key}}}}}
            jobs: {{nightly: {{source: app, repository: main, retention: {{keep_last: 3}}}}}}
            """
        ),
        encoding="utf-8",
    )
    env = dict(cli_env)
    for args in (["init", "nightly"], ["run", "nightly"]):
        subprocess.run(
            cli_argv("-c", str(prod_cfg), *args), env=env, check=True, capture_output=True
        )
    expected = inventory(db)
    keeper.close()

    # --- a new machine: only the repository url and the key survive
    fresh_home = tmp_path / "fresh"
    fresh_home.mkdir()
    recover_cfg = fresh_home / "recover.yaml"
    recover_cfg.write_text(
        textwrap.dedent(
            f"""
            lock_dir: {fresh_home / "locks"}
            staging_path: {fresh_home / "staging"}
            repositories: {{main: {{url: {repo}, password: file:{key}}}}}
            sources: {{target: {{engine: sqlite, path: {fresh_home / "restored.sqlite"}}}}}
            jobs: {{nightly: {{source: target, repository: main}}}}
            """
        ),
        encoding="utf-8",
    )
    fresh_env = dict(env, HOME=str(fresh_home), RESTIC_CACHE_DIR=str(fresh_home / "cache"))
    (fresh_home / "cache").mkdir()
    # doctor exits 11 here: the sqlite target file does not exist yet, which the runbook says to expect
    doctor = subprocess.run(
        cli_argv("-c", str(recover_cfg), "doctor"),
        env=fresh_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert doctor.returncode in (0, 11), doctor.stdout
    assert "repository:main" in doctor.stdout and "FAIL  repository" not in doctor.stdout
    steps = (
        ["snapshots", "--manifest"],
        [
            "restore",
            "nightly",
            "--snapshot",
            "latest",
            "--dry-run",
            "--target-path",
            str(fresh_home / "restored.sqlite"),
        ],
        [
            "restore",
            "nightly",
            "--snapshot",
            "latest",
            "--target-path",
            str(fresh_home / "restored.sqlite"),
        ],
        ["verify", "nightly", "--restore"],
    )
    for args in steps:
        proc = subprocess.run(
            cli_argv("-c", str(recover_cfg), *args),
            env=fresh_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
    assert inventory(fresh_home / "restored.sqlite") == expected
