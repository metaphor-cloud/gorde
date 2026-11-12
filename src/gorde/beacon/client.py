"""HTTP client for oceanridge beacon ingest. It never raises: a failed ping is logged and dropped."""

from __future__ import annotations

import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from gorde.beacon.config import BeaconConfig
from gorde.beacon.signing import (
    PATH_PREFIX,
    canonical_string,
    load_private_key,
    sign_ecdsa,
    sign_hmac,
)
from gorde.core.errors import GordeError
from gorde.core.logging import Logger, log

MAX_BODY_BYTES = 64 * 1024
RETRY_BACKOFF_SECONDS = 0.5


@dataclass
class BeaconResponse:
    ok: bool
    status_code: int | None
    text: str
    attempts: int
    error: str | None = None
    reason: str | None = None


def truncate_body(body: str) -> str:
    """Fit the body in 64 KiB of UTF-8 without splitting a character."""
    data = body.encode()
    if len(data) <= MAX_BODY_BYTES:
        return body
    marker = "\n...[truncated]"
    cut = data[: MAX_BODY_BYTES - len(marker.encode())]
    return cut.decode(errors="ignore") + marker


class BeaconClient:
    def __init__(self, config: BeaconConfig, *, logger: Logger | None = None) -> None:
        self.config = config
        self.log = (logger or log).bind(beacon=config.uuid[:8])
        self._secret: str | None = None
        self.clock: Callable[[], int] = lambda: int(time.time())

    def _material(self) -> str:
        if self._secret is None:
            self._secret = self.config.secret.resolve()
        return self._secret

    def sign(self, message: str) -> str:
        if self.config.key == "hmac":
            return sign_hmac(self._material(), message)
        return sign_ecdsa(load_private_key(self._material()), message)

    def build_request(
        self, status: int, body: str, *, now: int | None = None
    ) -> urllib.request.Request:
        body = truncate_body(body)
        url = f"{self.config.api_url}{PATH_PREFIX}{self.config.uuid}?status={status}"
        headers = {"Content-Type": "text/plain; charset=utf-8", "User-Agent": "gorde"}
        if self.config.scheme == "v1":
            ts = self.clock() if now is None else now
            headers["X-Beacon-Timestamp"] = str(ts)
            headers["Signature"] = "v1=" + self.sign(
                canonical_string(ts, self.config.uuid, status, body)
            )
        else:
            headers["Signature"] = self.sign(self.config.uuid)
        return urllib.request.Request(url, data=body.encode(), headers=headers, method="POST")  # noqa: S310

    def ping(self, status: int, body: str = "") -> BeaconResponse:
        """POST once, retrying on network errors and 5xx. 4xx is final. Never raises."""
        if not self.config.enabled:
            return BeaconResponse(
                ok=False, status_code=None, text="", attempts=0, reason="beacon_disabled"
            )
        attempts = 0
        last_error: str | None = None
        last_reason = "beacon_failed"
        while attempts <= self.config.retries:
            attempts += 1
            try:
                req = self.build_request(status, body)
            except GordeError as e:
                self.log.error(
                    "beacon ping failed", reason=e.reason, error=e.message, status=status
                )
                return BeaconResponse(
                    ok=False,
                    status_code=None,
                    text="",
                    attempts=attempts,
                    error=e.message,
                    reason=e.reason,
                )
            except Exception as e:
                self.log.error(
                    "beacon ping failed", reason="beacon_sign_failed", error=str(e), status=status
                )
                return BeaconResponse(
                    ok=False,
                    status_code=None,
                    text="",
                    attempts=attempts,
                    error=str(e),
                    reason="beacon_sign_failed",
                )
            try:
                with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:  # noqa: S310
                    text = resp.read(64 * 1024).decode(errors="replace")
                    self.log.info(
                        "beacon ping sent",
                        status=status,
                        http_status=resp.status,
                        attempts=attempts,
                    )
                    return BeaconResponse(
                        ok=True, status_code=resp.status, text=text, attempts=attempts
                    )
            except urllib.error.HTTPError as e:
                text = e.read(64 * 1024).decode(errors="replace") if e.fp else ""
                if 400 <= e.code < 500:
                    self.log.error(
                        "beacon ping failed",
                        reason="beacon_rejected",
                        status=status,
                        http_status=e.code,
                        response=text[:300],
                        attempts=attempts,
                    )
                    return BeaconResponse(
                        ok=False,
                        status_code=e.code,
                        text=text,
                        attempts=attempts,
                        error=f"HTTP {e.code}",
                        reason="beacon_rejected",
                    )
                last_error, last_reason = f"HTTP {e.code}: {text[:200]}", "beacon_server_error"
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                reason = getattr(e, "reason", e)
                last_error = str(reason)
                last_reason = (
                    "beacon_timeout"
                    if isinstance(reason, TimeoutError | socket.timeout)
                    or "timed out" in str(reason)
                    else "beacon_unreachable"
                )
            self.log.warn(
                "beacon ping retry",
                reason=last_reason,
                status=status,
                attempt=attempts,
                error=last_error,
            )
            if attempts <= self.config.retries:
                time.sleep(RETRY_BACKOFF_SECONDS * attempts)
        self.log.error(
            "beacon ping failed",
            reason=last_reason,
            status=status,
            attempts=attempts,
            error=last_error,
        )
        return BeaconResponse(
            ok=False,
            status_code=None,
            text="",
            attempts=attempts,
            error=last_error,
            reason=last_reason,
        )
