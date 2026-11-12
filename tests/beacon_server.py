"""A local stand-in for oceanridge's beacon-ingest route, mirroring its verification rules."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

WINDOW = 300
MAX_BODY = 64 * 1024


@dataclass
class Received:
    status: int
    body: str
    headers: dict[str, str]


@dataclass
class FakeBeaconServer:
    uuid: str
    secret_hex: str | None = None
    public_jwk: dict[str, str] | None = None
    scheme: str = "v1"
    mode: str = "ok"  # ok | error500 | hang
    hang_seconds: float = 10.0
    received: list[Received] = field(default_factory=list)
    requests: int = 0
    rejections: list[str] = field(default_factory=list)

    def verify(self, message: str, sig_b64: str) -> bool:
        try:
            sig = base64.b64decode(sig_b64, validate=True)
        except (binascii.Error, ValueError):
            return False
        if self.secret_hex is not None:
            expected = hmac.new(
                bytes.fromhex(self.secret_hex), message.encode(), hashlib.sha256
            ).digest()
            return hmac.compare_digest(expected, sig)
        assert self.public_jwk is not None
        if len(sig) != 64:
            return False

        def dec(s: str) -> int:
            return int.from_bytes(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)), "big")

        pub = ec.EllipticCurvePublicNumbers(
            dec(self.public_jwk["x"]), dec(self.public_jwk["y"]), ec.SECP256R1()
        ).public_key()
        der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
        try:
            pub.verify(der, message.encode(), ec.ECDSA(hashes.SHA256()))
        except InvalidSignature:
            return False
        return True

    def handle(self, path: str, headers: dict[str, str], body: str) -> tuple[int, dict[str, Any]]:
        self.requests += 1
        if self.mode == "hang":
            time.sleep(self.hang_seconds)
        if self.mode == "error500":
            return 500, {"success": False, "error": "boom"}
        parsed = urlparse(path)
        uuid = parsed.path.rsplit("/", 1)[-1]
        if parsed.path != f"/api/v1/beacon-ingest/{self.uuid}" or uuid != self.uuid:
            return 404, {"error": "Beacon not found"}
        sig = headers.get("signature")
        if not sig:
            return 400, {"error": "Missing Signature header"}
        if len(body) > MAX_BODY:
            self.rejections.append("payload_too_large")
            return 400, {"error": "Payload too large"}
        status = int(parse_qs(parsed.query).get("status", ["0"])[0])
        if self.scheme == "v1":
            if not sig.startswith("v1="):
                self.rejections.append("missing_v1_prefix")
                return 400, {"error": "Signature must be 'v1=<base64>'"}
            ts_header = headers.get("x-beacon-timestamp")
            if ts_header is None:
                self.rejections.append("missing_timestamp")
                return 400, {"error": "Missing X-Beacon-Timestamp header"}
            if not ts_header.strip().isdigit():
                self.rejections.append("invalid_timestamp")
                return 400, {"error": "bad timestamp"}
            ts = int(ts_header)
            if abs(int(time.time()) - ts) > WINDOW:
                self.rejections.append("stale_timestamp")
                return 401, {"error": "Timestamp outside the allowed window"}
            message = f"v1\n{ts}\n/api/v1/beacon-ingest/{uuid}\n{status}\n{body}"
            ok = self.verify(message, sig[3:])
        else:
            ok = self.verify(uuid, sig)
        if not ok:
            self.rejections.append("invalid_signature")
            return 401, {"error": "Invalid signature"}
        self.received.append(Received(status=status, body=body, headers=headers))
        return 201, {"success": True, "data": {"ok": True}}


class _Handler(BaseHTTPRequestHandler):
    server_state: FakeBeaconServer

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode()
        headers = {k.lower(): v for k, v in self.headers.items()}
        code, payload = self.server_state.handle(self.path, headers, body)
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args: Any) -> None:
        return


class RunningServer:
    def __init__(self, state: FakeBeaconServer) -> None:
        self.state = state
        handler = type("H", (_Handler,), {"server_state": state})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
