"""The release guard must refuse any tag that disagrees with the declared version."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    path = ROOT / "scripts" / "check_release_version.py"
    spec = importlib.util.spec_from_file_location("check_release_version", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


crv = _load()


def _project(tmp_path: Path, pyproject: str, module: str) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "gorde"\nversion = "{pyproject}"\n', encoding="utf-8"
    )
    version_py = tmp_path / "src" / "gorde" / "_version.py"
    version_py.parent.mkdir(parents=True)
    version_py.write_text(f'__version__ = "{module}"\n', encoding="utf-8")
    return tmp_path


def test_the_repo_itself_is_consistent() -> None:
    assert crv.pyproject_version() == crv.module_version()


def test_agreeing_sources_return_the_version(tmp_path: Path) -> None:
    root = _project(tmp_path, "1.2.3", "1.2.3")
    assert crv.check("v1.2.3", root) == "1.2.3"


def test_pyproject_disagreeing_is_refused(tmp_path: Path) -> None:
    root = _project(tmp_path, "1.2.2", "1.2.3")
    with pytest.raises(crv.VersionMismatch, match=r"pyproject.toml says 1\.2\.2"):
        crv.check("v1.2.3", root)


def test_module_disagreeing_is_refused(tmp_path: Path) -> None:
    root = _project(tmp_path, "1.2.3", "1.2.2")
    with pytest.raises(crv.VersionMismatch, match=r"_version\.py says 1\.2\.2"):
        crv.check("v1.2.3", root)


@pytest.mark.parametrize("tag", ["1.2.3", "v1.2", "vX.Y.Z", "v1.2.3-rc1", "release-1.2.3"])
def test_malformed_tags_are_refused(tmp_path: Path, tag: str) -> None:
    root = _project(tmp_path, "1.2.3", "1.2.3")
    with pytest.raises(crv.VersionMismatch, match=r"is not vX\.Y\.Z"):
        crv.check(tag, root)


@pytest.mark.parametrize(
    ("version", "prerelease"),
    [("1.2.3", False), ("1.2.3rc1", True), ("1.2.3b2", True), ("1.2.3.post1", False)],
)
def test_prerelease_detection(version: str, prerelease: bool) -> None:
    assert crv.is_prerelease(version) is prerelease


def test_main_writes_github_output(tmp_path: Path) -> None:
    output = tmp_path / "github_output"
    version = crv.pyproject_version()
    assert crv.main([f"v{version}", "--github-output", str(output)]) == 0
    written = output.read_text(encoding="utf-8")
    assert f"version={version}\n" in written
    assert "prerelease=false\n" in written


def test_main_reports_a_bad_tag(capsys: pytest.CaptureFixture[str]) -> None:
    assert crv.main(["v0.0.0-nope"]) == 1
    assert "error:" in capsys.readouterr().err
