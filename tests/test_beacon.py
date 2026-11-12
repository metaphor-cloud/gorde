from __future__ import annotations

import base64
import json
import shutil
import subprocess
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from gorde.beacon.client import MAX_BODY_BYTES, BeaconClient, truncate_body
from gorde.beacon.signing import (
    canonical_string,
    load_private_key,
    public_jwk,
    sign_ecdsa,
    sign_hmac,
)
from gorde.config.models import BeaconConfig
from gorde.core.errors import ConfigError
from gorde.sdk import Gorde
from tests.beacon_server import FakeBeaconServer, RunningServer
from tests.conftest import ConfigWriter, cli_argv

VECTORS = json.loads(
    (Path(__file__).parent / "vectors" / "beacon_v1.json").read_text(encoding="utf-8")
)


# -- signing against server-derived vectors ------------------------------------------------


def test_canonical_string_matches_server() -> None:
    for case in VECTORS["v1"]:
        assert (
            canonical_string(case["ts"], VECTORS["uuid"], case["status"], case["body"])
            == case["message"]
        )


def test_hmac_v1_and_legacy_vectors() -> None:
    for case in VECTORS["v1"]:
        assert sign_hmac(VECTORS["secret_hex"], case["message"]) == case["hmac_b64"]
    assert sign_hmac(VECTORS["secret_hex"], VECTORS["uuid"]) == VECTORS["legacy"]["hmac_b64"]


def test_hmac_secret_validation() -> None:
    with pytest.raises(ConfigError) as ei:
        sign_hmac("zz", "m")
    assert ei.value.reason == "beacon_secret_invalid"
    with pytest.raises(ConfigError):
        sign_hmac("ab" * 16, "m")  # 16 bytes, not 32


def test_ecdsa_p1363_verifies_with_vector_public_key() -> None:
    key = load_private_key(json.dumps(VECTORS["private_jwk"]))
    assert public_jwk(key) == VECTORS["public_jwk"]
    for case in VECTORS["v1"]:
        sig_b64 = sign_ecdsa(key, case["message"])
        raw = base64.b64decode(sig_b64)
        assert len(raw) == 64, "WebCrypto expects IEEE P1363 r||s, not DER"
        pub = key.public_key()
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
        pub.verify(der, case["message"].encode(), ec.ECDSA(hashes.SHA256()))
        if shutil.which("node"):
            proc = subprocess.run(
                [
                    "node",
                    str(Path(__file__).parent / "vectors" / "verify_ecdsa.mjs"),
                    str(Path(__file__).parent / "vectors" / "beacon_v1.json"),
                    case["message"],
                    sig_b64,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.stdout.strip() == "OK", proc.stderr


def test_ecdsa_pem_key() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    loaded = load_private_key(pem)
    assert public_jwk(loaded) == public_jwk(key)
    with pytest.raises(ConfigError) as ei:
        load_private_key("not a key")
    assert ei.value.reason == "beacon_key_invalid"
    with pytest.raises(ConfigError):
        load_private_key(json.dumps(VECTORS["public_jwk"]))


def test_truncate_body() -> None:
    body = "é" * 40_000  # 80,000 bytes
    out = truncate_body(body)
    assert len(out.encode()) <= MAX_BODY_BYTES
    assert out.endswith("[truncated]")
    assert truncate_body("small") == "small"


# -- client against a local server implementing the ingest contract -----------------------


@pytest.fixture
def hmac_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[RunningServer]:
    monkeypatch.setenv("GORDE_TEST_BEACON_SECRET", VECTORS["secret_hex"])
    srv = RunningServer(FakeBeaconServer(uuid=VECTORS["uuid"], secret_hex=VECTORS["secret_hex"]))
    try:
        yield srv
    finally:
        srv.stop()


def make_client(url: str, **overrides: object) -> BeaconClient:
    cfg = BeaconConfig.model_validate(
        {
            "api_url": url,
            "uuid": VECTORS["uuid"],
            "secret": "env:GORDE_TEST_BEACON_SECRET",
            "timeout_seconds": 1.0,
            **overrides,
        }
    )
    return BeaconClient(cfg)


def test_v1_ping_accepted(hmac_server: RunningServer) -> None:
    resp = make_client(hmac_server.url).ping(1, "hello")
    assert resp.ok and resp.status_code == 201 and resp.attempts == 1
    assert json.loads(resp.text)["data"] == {"ok": True}
    got = hmac_server.state.received[0]
    assert got.status == 1 and got.body == "hello"
    assert got.headers["signature"].startswith("v1=")
    assert got.headers["x-beacon-timestamp"].isdigit()


def test_legacy_ping_accepted(hmac_server: RunningServer) -> None:
    hmac_server.state.scheme = "legacy"
    resp = make_client(hmac_server.url, scheme="legacy").ping(0, "")
    assert resp.ok
    assert not hmac_server.state.received[0].headers["signature"].startswith("v1=")
    assert "x-beacon-timestamp" not in hmac_server.state.received[0].headers


def test_ecdsa_ping_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GORDE_TEST_BEACON_KEY", json.dumps(VECTORS["private_jwk"]))
    srv = RunningServer(FakeBeaconServer(uuid=VECTORS["uuid"], public_jwk=VECTORS["public_jwk"]))
    try:
        cfg = BeaconConfig.model_validate(
            {
                "api_url": srv.url,
                "uuid": VECTORS["uuid"],
                "secret": "env:GORDE_TEST_BEACON_KEY",
                "key": "ecdsa",
            }
        )
        assert BeaconClient(cfg).ping(1, "x").ok
        srv.state.scheme = "legacy"
        cfg = BeaconConfig.model_validate(
            {
                "api_url": srv.url,
                "uuid": VECTORS["uuid"],
                "secret": "env:GORDE_TEST_BEACON_KEY",
                "key": "ecdsa",
                "scheme": "legacy",
            }
        )
        assert BeaconClient(cfg).ping(1, "x").ok
    finally:
        srv.stop()


def test_stale_timestamp_is_401_without_retry(hmac_server: RunningServer) -> None:
    client = make_client(hmac_server.url)
    client.clock = lambda: int(time.time()) - 1000
    resp = client.ping(1, "x")
    assert not resp.ok and resp.status_code == 401 and resp.attempts == 1
    assert resp.reason == "beacon_rejected"
    assert hmac_server.state.rejections == ["stale_timestamp"]


def test_wrong_secret_is_401(hmac_server: RunningServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GORDE_TEST_BEACON_SECRET", "00" * 32)
    resp = make_client(hmac_server.url).ping(1, "x")
    assert resp.status_code == 401 and hmac_server.state.rejections == ["invalid_signature"]


def test_server_error_retries_twice_then_gives_up(hmac_server: RunningServer) -> None:
    hmac_server.state.mode = "error500"
    resp = make_client(hmac_server.url).ping(1, "x")
    assert not resp.ok and resp.attempts == 3 and resp.reason == "beacon_server_error"
    assert hmac_server.state.requests == 3


def test_unreachable_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GORDE_TEST_BEACON_SECRET", VECTORS["secret_hex"])
    resp = make_client("http://127.0.0.1:9", retries=1).ping(1, "x")
    assert (
        not resp.ok
        and resp.attempts == 2
        and resp.reason in ("beacon_unreachable", "beacon_timeout")
    )


def test_hang_is_bounded_by_timeout(hmac_server: RunningServer) -> None:
    hmac_server.state.mode = "hang"
    hmac_server.state.hang_seconds = 5
    start = time.monotonic()
    resp = make_client(hmac_server.url, retries=1).ping(1, "x")
    elapsed = time.monotonic() - start
    assert not resp.ok and resp.reason == "beacon_timeout" and resp.attempts == 2
    assert elapsed < 4.5, f"took {elapsed:.1f}s; timeout 1s x 2 attempts plus backoff expected"


def test_oversized_payload_is_truncated_not_rejected(hmac_server: RunningServer) -> None:
    resp = make_client(hmac_server.url).ping(1, "x" * 100_000)
    assert resp.ok
    assert len(hmac_server.state.received[0].body.encode()) <= MAX_BODY_BYTES
    assert hmac_server.state.rejections == []


def test_disabled_sends_nothing(hmac_server: RunningServer) -> None:
    resp = make_client(hmac_server.url, enabled=False).ping(1, "x")
    assert resp.attempts == 0 and hmac_server.state.requests == 0


# -- lifecycle through the job engine -----------------------------------------------------


@pytest.mark.restic
class TestLifecycle:
    def beacon_yaml(self, url: str) -> str:
        return textwrap.dedent(
            f"""
            beacon:
              api_url: {url}
              uuid: {VECTORS["uuid"]}
              secret: env:GORDE_TEST_BEACON_SECRET
              timeout_seconds: 1
              retries: 1
            """
        )

    def test_ok_run_pings_0_then_1(
        self, write_config: ConfigWriter, hmac_server: RunningServer
    ) -> None:
        g = Gorde.from_file(write_config(job_extra=self.beacon_yaml(hmac_server.url)))
        g.init_repository("nightly")
        result = g.run_job("nightly")
        assert result.status == "ok"
        statuses = [r.status for r in hmac_server.state.received]
        assert statuses == [0, 1]
        start = json.loads(hmac_server.state.received[0].body)
        assert (
            start["event"] == "started"
            and start["job"] == "nightly"
            and start["run_id"] == result.run_id
        )
        done = json.loads(hmac_server.state.received[1].body)
        assert done["snapshot_id"] == result.snapshot_id
        assert done["duration_seconds"] > 0 and done["bytes"] > 0
        assert {d["name"]: d["status"] for d in done["databases"]} == {"alpha": "ok", "beta": "ok"}
        assert "error" not in done

    def test_partial_is_3(self, write_config: ConfigWriter, hmac_server: RunningServer) -> None:
        g = Gorde.from_file(
            write_config(job_extra=self.beacon_yaml(hmac_server.url), source_extra="fail: [beta]")
        )
        g.init_repository("nightly")
        assert g.run_job("nightly").status == "partial"
        assert [r.status for r in hmac_server.state.received] == [0, 3]
        done = json.loads(hmac_server.state.received[1].body)
        assert done["error"]["class"] == "partial"
        assert {d["name"]: d.get("reason") for d in done["databases"]} == {
            "alpha": None,
            "beta": "fake_fail",
        }

    def test_verification_failure_is_4(
        self, write_config: ConfigWriter, hmac_server: RunningServer
    ) -> None:
        g = Gorde.from_file(
            write_config(
                job_extra=self.beacon_yaml(hmac_server.url), source_extra="verify_fail: [alpha]"
            )
        )
        g.init_repository("nightly")
        assert g.run_job("nightly").exit_code == 4
        assert [r.status for r in hmac_server.state.received] == [0, 4]
        assert (
            json.loads(hmac_server.state.received[1].body)["error"]["class"]
            == "verify_level2_failed"
        )

    def test_failure_is_2(self, write_config: ConfigWriter, hmac_server: RunningServer) -> None:
        g = Gorde.from_file(
            write_config(
                job_extra=self.beacon_yaml(hmac_server.url), source_extra="fail: [alpha, beta]"
            )
        )
        g.init_repository("nightly")
        assert g.run_job("nightly").status == "failed"
        assert [r.status for r in hmac_server.state.received] == [0, 2]

    def test_beacon_down_does_not_fail_backup(
        self, write_config: ConfigWriter, monkeypatch: pytest.MonkeyPatch, cli_env: dict[str, str]
    ) -> None:
        monkeypatch.setenv("GORDE_TEST_BEACON_SECRET", VECTORS["secret_hex"])
        cfg = write_config(job_extra=self.beacon_yaml("http://127.0.0.1:9"))
        env = dict(cli_env, GORDE_TEST_BEACON_SECRET=VECTORS["secret_hex"])
        subprocess.run(
            cli_argv("-c", str(cfg), "init", "nightly"), env=env, check=True, capture_output=True
        )
        proc = subprocess.run(
            cli_argv("-c", str(cfg), "--log-format", "json", "run", "nightly"),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        logs = [json.loads(ln) for ln in proc.stderr.splitlines() if ln.startswith("{")]
        failed = [r for r in logs if r["message"] == "beacon ping failed"]
        assert len(failed) == 2 and all(
            r["data"]["reason"] in ("beacon_unreachable", "beacon_timeout") for r in failed
        )

    def test_hanging_beacon_does_not_fail_backup(
        self, write_config: ConfigWriter, hmac_server: RunningServer
    ) -> None:
        hmac_server.state.mode = "hang"
        hmac_server.state.hang_seconds = 3
        g = Gorde.from_file(write_config(job_extra=self.beacon_yaml(hmac_server.url)))
        g.init_repository("nightly")
        assert g.run_job("nightly").exit_code == 0

    def test_beacon_test_command(
        self, write_config: ConfigWriter, hmac_server: RunningServer, cli_env: dict[str, str]
    ) -> None:
        cfg = write_config(job_extra=self.beacon_yaml(hmac_server.url))
        env = dict(cli_env, GORDE_TEST_BEACON_SECRET=VECTORS["secret_hex"])
        proc = subprocess.run(
            cli_argv("-c", str(cfg), "beacon", "test", "nightly"),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.startswith("HTTP 201 after 1 attempt(s)")
        assert '"ok": true' in proc.stdout
        assert hmac_server.state.received[0].status == 0
        hmac_server.state.mode = "error500"
        proc = subprocess.run(
            cli_argv("-c", str(cfg), "beacon", "test", "nightly"),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2
