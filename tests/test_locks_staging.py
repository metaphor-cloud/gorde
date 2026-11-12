from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from gorde.core.credentials import CredentialDir, assert_private
from gorde.core.errors import LockHeldError, PreflightError
from gorde.core.locks import job_lock
from gorde.core.staging import StagingDir


def test_lock_is_reentrant_across_runs(tmp_path: Path) -> None:
    with job_lock(tmp_path, "j") as p:
        assert p.read_text(encoding="utf-8") == str(os.getpid())
    with job_lock(tmp_path, "j"):
        pass


def test_second_holder_gets_lock_held(tmp_path: Path) -> None:
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                f"""
                import sys, time
                from pathlib import Path
                from gorde.core.locks import job_lock
                with job_lock(Path({str(tmp_path)!r}), "j"):
                    print("held", flush=True)
                    time.sleep(30)
                """
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(LockHeldError) as ei, job_lock(tmp_path, "j"):
            pass
        assert ei.value.reason == "lock_held"
        # the venv launcher on Windows re-executes python, so the holder pid is a grandchild there
        assert ei.value.data["holder"].isdigit()
        if sys.platform != "win32":
            assert ei.value.data["holder"] == str(holder.pid)
    finally:
        if sys.platform == "win32":
            # the venv launcher re-executes python: kill the whole tree, not just the launcher
            subprocess.run(
                ["taskkill", "/PID", str(holder.pid), "/T", "/F"], capture_output=True, check=False
            )
        holder.kill()
        holder.wait()
    deadline = time.time() + 10
    while True:
        try:
            with job_lock(tmp_path, "j"):
                break
        except LockHeldError:
            if time.time() > deadline:
                raise
            time.sleep(0.2)


def test_staging_dir_cleanup_on_exception(tmp_path: Path) -> None:
    root = tmp_path / "staging"
    created: Path | None = None
    with pytest.raises(RuntimeError), StagingDir(root, "job x") as p:
        created = p
        (p / "dump").write_text("data", encoding="utf-8")
        if sys.platform != "win32":
            assert (p.stat().st_mode & 0o777) == 0o700
        raise RuntimeError("boom")
    assert created is not None
    assert not created.exists()
    if sys.platform != "win32":
        assert (root.stat().st_mode & 0o777) == 0o700


def test_staging_free_space_check(tmp_path: Path) -> None:
    with (
        pytest.raises(PreflightError) as ei,
        StagingDir(tmp_path, "j", required_free_bytes=1 << 60),
    ):
        pass
    assert ei.value.reason == "staging_no_space"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_credential_dir_modes_and_cleanup() -> None:
    with CredentialDir() as creds:
        f = creds.write("pgpass", "host:5432:*:user:secret\n")
        assert (f.stat().st_mode & 0o777) == 0o600
        assert creds.path is not None
        assert (creds.path.stat().st_mode & 0o777) == 0o700
        assert_private(f)
        assert_private(creds.path)
        path = creds.path
    assert not path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM delivery is POSIX")
def test_sigterm_runs_finally_blocks(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    script = textwrap.dedent(
        f"""
        import sys, time
        from pathlib import Path
        from gorde.core.credentials import CredentialDir
        from gorde.core.errors import Interrupted
        from gorde.core.signals import handle_signals
        from gorde.core.staging import StagingDir
        try:
            with handle_signals(), CredentialDir() as c, StagingDir(Path({str(tmp_path / "st")!r}), "j") as s:
                c.write("secret", "x")
                Path({str(marker)!r}).write_text(str(c.path) + "\\n" + str(s), encoding="utf-8")
                time.sleep(30)
        except Interrupted as e:
            sys.exit(int(e.exit_code))
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", script])
    deadline = time.time() + 10
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert marker.exists()
    cred_dir, staging = (Path(p) for p in marker.read_text(encoding="utf-8").splitlines())
    assert cred_dir.exists() and staging.exists()
    proc.terminate()
    rc = proc.wait(timeout=10)
    assert rc == 130
    assert not cred_dir.exists()
    assert not staging.exists()
