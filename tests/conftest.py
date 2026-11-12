from __future__ import annotations

import os
import shutil
import sys
import tempfile
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from gorde.core import logging as glog
from gorde.sources import registry
from tests.fake_driver import FakeDriver

registry.register(FakeDriver)

REPO_ROOT = Path(__file__).resolve().parent.parent
HAVE_RESTIC = shutil.which("restic") is not None


def scratch_dir() -> str | None:
    """Short paths for server sockets on POSIX; the platform default on Windows."""
    return None if sys.platform == "win32" else "/tmp"


def pytest_configure(config: pytest.Config) -> None:
    glog.configure(log_format="json", level="debug")


@pytest.fixture
def restic_required() -> None:
    if not HAVE_RESTIC:
        pytest.skip("restic not on PATH")


@pytest.fixture
def repo(tmp_path: Path, restic_required: None, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A local restic repository path and its password in the environment."""
    monkeypatch.setenv("GORDE_TEST_RESTIC_PASSWORD", "test-password")
    cache = tmp_path / "restic-cache"
    cache.mkdir()
    monkeypatch.setenv("RESTIC_CACHE_DIR", str(cache))
    return tmp_path / "repo"


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    d = tmp_path / "state"
    d.mkdir()
    return d


ConfigWriter = Callable[..., Path]


@pytest.fixture
def write_config(tmp_path: Path, repo: Path, state_dir: Path) -> ConfigWriter:
    def _write(
        *,
        data: dict[str, str] | None = None,
        staging: str = "always",
        job_extra: str = "",
        source_extra: str = "",
        retention: str = "keep_last: 2",
        name: str = "gorde.yaml",
        restic_binary: str = "restic",
    ) -> Path:
        data = (
            data
            if data is not None
            else {"alpha": "hello alpha\n" * 100, "beta": "beta data\n" * 50}
        )
        data_yaml = "\n".join(f"      {k}: {v!r}" for k, v in data.items())
        text = textwrap.dedent(
            f"""
            lock_dir: {state_dir / "locks"}
            staging_path: {state_dir / "staging"}
            sources:
              fake:
                engine: fake
                data:
            {{data}}
            {{source_extra}}
            repositories:
              main:
                url: {repo}
                password: env:GORDE_TEST_RESTIC_PASSWORD
                restic_binary: {restic_binary}
            jobs:
              nightly:
                source: fake
                repository: main
                staging: {staging}
                retention:
                  {retention}
            {{job_extra}}
            """
        )
        text = text.replace("{data}", data_yaml)
        text = text.replace(
            "{source_extra}",
            textwrap.indent(textwrap.dedent(source_extra), "    ") if source_extra else "",
        )
        text = text.replace(
            "{job_extra}", textwrap.indent(textwrap.dedent(job_extra), "    ") if job_extra else ""
        )
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    return _write


@pytest.fixture
def cli_env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["GORDE_TEST_RESTIC_PASSWORD"] = "test-password"
    cache = tmp_path / "restic-cache-cli"
    cache.mkdir(exist_ok=True)
    env["RESTIC_CACHE_DIR"] = str(cache)
    return env


def cli_argv(*args: str) -> list[str]:
    """Run the CLI in a subprocess with the fake driver registered."""
    return [sys.executable, str(REPO_ROOT / "tests" / "_cli.py"), *args]


# -- real engines -----------------------------------------------------------------------

from collections.abc import Iterator  # noqa: E402

from tests import pg_server  # noqa: E402


@pytest.fixture(scope="session")
def pg(tmp_path_factory: pytest.TempPathFactory) -> Iterator[pg_server.PgServer]:
    if pg_server.find_pg_bin() is None:
        pytest.skip("no PostgreSQL server binaries (set GORDE_TEST_PG_BIN)")
    if not HAVE_RESTIC:
        pytest.skip("restic not on PATH")
    server = pg_server.start_pg(tmp_path_factory.mktemp("pg"))
    try:
        pg_server.seed(server)
        yield server
    finally:
        server.stop()


@pytest.fixture
def pg_fresh(tmp_path: Path, pg: pg_server.PgServer) -> Iterator[pg_server.PgServer]:
    """A second, empty server to restore into."""
    server = pg_server.start_pg(tmp_path / "pg2")
    try:
        yield server
    finally:
        server.stop()


from tests import mysql_server  # noqa: E402


def _my_fixture(variant: str) -> Iterator[mysql_server.MyServer]:
    if mysql_server.find_bin(variant) is None:
        pytest.skip(f"no {variant} server binaries")
    if not HAVE_RESTIC:
        pytest.skip("restic not on PATH")
    root = Path(tempfile.mkdtemp(prefix=f"gorde-{variant}-", dir=scratch_dir()))
    server = mysql_server.start(variant, root)
    try:
        mysql_server.seed(server)
        yield server
    finally:
        server.stop()
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="session")
def mysql() -> Iterator[mysql_server.MyServer]:
    yield from _my_fixture("mysql")


@pytest.fixture(scope="session")
def mariadb() -> Iterator[mysql_server.MyServer]:
    yield from _my_fixture("mariadb")


from tests import mssql_server  # noqa: E402


@pytest.fixture(scope="session")
def mssql_staging() -> Iterator[Path]:
    # on Windows LocalDB, a backup device inside the user profile is refused (access denied);
    # GitHub runners expose a non-profile scratch volume as RUNNER_TEMP
    base = os.environ.get("RUNNER_TEMP") if sys.platform == "win32" else scratch_dir()
    root = Path(tempfile.mkdtemp(prefix="gorde-mssql-staging-", dir=base))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.fixture(scope="session")
def _mssql_session(mssql_staging: Path) -> Iterator[list[mssql_server.MsServer]]:
    if not mssql_server.available():
        pytest.skip("no SQL Server runtime (need sqlcmd plus docker/container or LocalDB)")
    if not HAVE_RESTIC:
        pytest.skip("restic not on PATH")
    server = mssql_server.start(mssql_staging)
    holder = [server]
    try:
        mssql_server.seed(server)
        yield holder
    finally:
        holder[0].stop()


@pytest.fixture
def mssql(_mssql_session: list[mssql_server.MsServer]) -> mssql_server.MsServer:
    """The session's server, replaced when it no longer answers.

    The 2022 image under Apple `container` (amd64 on Rosetta) stops about 5.5 minutes after
    starting, idle or not, with nothing in its error log; 2019 does not. Each test needs far less.
    """
    server = _mssql_session[0]
    if not server.alive():
        server.stop()
        server = mssql_server.start(server.staging_root)
        mssql_server.seed(server)
        _mssql_session[0] = server
    return server
