"""Lifecycle pings: status 0 at start, then the terminal status."""

from __future__ import annotations

import json
import socket
from typing import TYPE_CHECKING, Any

from gorde._version import __version__
from gorde.beacon.client import BeaconClient
from gorde.core.errors import ExitCode

if TYPE_CHECKING:
    from gorde.core.job import RunResult

STATUS_STARTED = 0
STATUS_OK = 1
STATUS_FAILED = 2
STATUS_PARTIAL = 3
STATUS_VERIFY_FAILED = 4


def terminal_status(result: RunResult) -> int:
    if result.status == "ok":
        return STATUS_OK
    if result.status == "partial":
        return STATUS_PARTIAL
    if result.exit_code == ExitCode.VERIFICATION:
        return STATUS_VERIFY_FAILED
    return STATUS_FAILED


def payload(result: RunResult) -> dict[str, Any]:
    body: dict[str, Any] = {
        "event": "finished",
        "job": result.job,
        "run_id": result.run_id,
        "status": result.status,
        "exit_code": int(result.exit_code),
        "duration_seconds": round(result.duration_seconds, 3),
        "bytes": result.bytes_processed,
        "snapshot_id": result.snapshot_id,
        "gorde_version": __version__,
        "host": socket.gethostname(),
        "databases": [
            {"name": d.name, "status": d.status, **({"reason": d.reason} if d.reason else {})}
            for d in result.databases
        ],
    }
    if result.status != "ok":
        body["error"] = {"class": result.reason or "unknown", "message": result.error or ""}
    return body


class BeaconNotifier:
    def __init__(self, client: BeaconClient) -> None:
        self.client = client

    def started(self, job: str, run_id: str) -> None:
        self.client.ping(
            STATUS_STARTED,
            json.dumps(
                {
                    "event": "started",
                    "job": job,
                    "run_id": run_id,
                    "gorde_version": __version__,
                    "host": socket.gethostname(),
                }
            ),
        )

    def finished(self, result: RunResult) -> None:
        self.client.ping(terminal_status(result), json.dumps(payload(result)))
