from pathlib import Path

import pytest

from gorde.config import SecretRef, load_config_text
from gorde.core.errors import ConfigError


def test_unknown_key_named() -> None:
    with pytest.raises(ConfigError) as ei:
        load_config_text("jobs: {a: {source: x, repository: y, retentoin: {}}}")
    assert "jobs.a.retentoin: unknown key" in ei.value.message
    assert ei.value.reason == "config_invalid"


def test_unknown_engine() -> None:
    with pytest.raises(ConfigError) as ei:
        load_config_text("sources: {s: {engine: nosuch}}")
    assert ei.value.reason == "unknown_engine"


def test_engine_specific_source_validation() -> None:
    with pytest.raises(ConfigError) as ei:
        load_config_text("sources: {s: {engine: fake, data: {}, bogus: 1}}")
    assert "sources.s.bogus" in ei.value.message


def test_dangling_references() -> None:
    text = """
sources: {s: {engine: fake}}
repositories: {r: {url: /tmp/x, password: env:P}}
jobs: {j: {source: nope, repository: r}}
"""
    with pytest.raises(ConfigError) as ei:
        load_config_text(text)
    assert "jobs.j.source" in ei.value.message


def test_reserved_tags_rejected() -> None:
    text = """
sources: {s: {engine: fake}}
repositories: {r: {url: /tmp/x, password: env:P}}
jobs: {j: {source: s, repository: r, tags: ["job:evil"]}}
"""
    with pytest.raises(ConfigError) as ei:
        load_config_text(text)
    assert "reserved" in ei.value.message


def test_invalid_yaml() -> None:
    with pytest.raises(ConfigError) as ei:
        load_config_text("a: [")
    assert ei.value.reason == "config_yaml"


def test_secret_ref_parsing_and_repr() -> None:
    assert SecretRef.model_validate("env:FOO") == SecretRef(scheme="env", value="FOO")
    assert SecretRef.model_validate("file:/etc/x") == SecretRef(scheme="file", value="/etc/x")
    assert SecretRef.model_validate("exec:pass show x") == SecretRef(
        scheme="exec", value="pass show x"
    )
    assert SecretRef.model_validate("keyring:svc/user") == SecretRef(
        scheme="keyring", value="svc/user"
    )
    inline = SecretRef.model_validate("hunter2")
    assert inline.scheme == "inline"
    assert "hunter2" not in repr(inline)


def test_secret_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GORDE_T_SECRET", "from-env")
    assert SecretRef.model_validate("env:GORDE_T_SECRET").resolve() == "from-env"
    f = tmp_path / "s"
    f.write_text("from-file\n", encoding="utf-8")
    assert SecretRef.model_validate(f"file:{f}").resolve() == "from-file"
    assert SecretRef.model_validate("exec:echo from-exec").resolve() == "from-exec"
    with pytest.raises(ConfigError) as ei:
        SecretRef.model_validate("env:GORDE_T_MISSING").resolve()
    assert ei.value.reason == "secret_env_missing"
    with pytest.raises(ConfigError) as ei:
        SecretRef.model_validate("exec:false").resolve()
    assert ei.value.reason == "secret_exec_failed"
    with pytest.raises(ConfigError) as ei:
        SecretRef.model_validate(f"file:{tmp_path}/nope").resolve()
    assert ei.value.reason == "secret_file_unreadable"


def test_inline_secret_warns(capfd: pytest.CaptureFixture[str]) -> None:
    assert SecretRef.model_validate("plain").resolve() == "plain"
    err = capfd.readouterr().err
    assert "inline_secret" in err
    assert "plain" not in err
