"""Signers matching oceanridge `beacon-keys.ts` and `buildBeaconV1SigningString`.

HMAC-SHA256 over the hex-decoded secret. ECDSA P-256 / SHA-256 emitting IEEE P1363 `r||s`
(64 bytes), which is what WebCrypto verifies; DER would fail server-side.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from gorde.core.errors import ConfigError

PATH_PREFIX = "/api/v1/beacon-ingest/"


def canonical_string(timestamp: int, uuid: str, status: int, body: str) -> str:
    return f"v1\n{timestamp}\n{PATH_PREFIX}{uuid}\n{status}\n{body}"


def sign_hmac(secret_hex: str, message: str) -> str:
    try:
        key = binascii.unhexlify(secret_hex.strip())
    except (binascii.Error, ValueError) as e:
        raise ConfigError("beacon hmac secret must be hex", reason="beacon_secret_invalid") from e
    if len(key) != 32:
        raise ConfigError(
            f"beacon hmac secret must decode to 32 bytes, got {len(key)}",
            reason="beacon_secret_invalid",
        )
    return base64.b64encode(hmac.new(key, message.encode(), hashlib.sha256).digest()).decode()


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def load_private_key(material: str) -> ec.EllipticCurvePrivateKey:
    """Accept a PEM (PKCS#8 or SEC1) or a JWK JSON object with `d`, `x`, `y`."""
    text = material.strip()
    if text.startswith("{"):
        try:
            jwk: dict[str, Any] = json.loads(text)
        except json.JSONDecodeError as e:
            raise ConfigError(
                "beacon ecdsa key: invalid JWK JSON", reason="beacon_key_invalid"
            ) from e
        if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256" or "d" not in jwk:
            raise ConfigError(
                "beacon ecdsa key must be an EC P-256 private JWK", reason="beacon_key_invalid"
            )
        d = int.from_bytes(_b64url_decode(jwk["d"]), "big")
        x = int.from_bytes(_b64url_decode(jwk["x"]), "big")
        y = int.from_bytes(_b64url_decode(jwk["y"]), "big")
        numbers = ec.EllipticCurvePrivateNumbers(
            d, ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1())
        )
        return numbers.private_key()
    try:
        key = serialization.load_pem_private_key(text.encode(), password=None)
    except (ValueError, TypeError) as e:
        raise ConfigError(f"beacon ecdsa key: {e}", reason="beacon_key_invalid") from e
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ConfigError("beacon ecdsa key must be P-256", reason="beacon_key_invalid")
    return key


def sign_ecdsa(key: ec.EllipticCurvePrivateKey, message: str) -> str:
    der = key.sign(message.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()


def public_jwk(key: ec.EllipticCurvePrivateKey) -> dict[str, str]:
    nums = key.public_key().public_numbers()

    def enc(n: int) -> str:
        return base64.urlsafe_b64encode(n.to_bytes(32, "big")).decode().rstrip("=")

    return {"kty": "EC", "crv": "P-256", "x": enc(nums.x), "y": enc(nums.y)}
