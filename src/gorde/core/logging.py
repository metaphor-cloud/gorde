"""Structured logging: one JSON object per line on stderr, or a human renderer on a TTY.

Every line has `level`, `message`, `ts`, bound context (job, source, run_id) at top level,
and the payload under `data`.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import IntEnum
from typing import IO, Any, Literal

LogFormat = Literal["auto", "json", "human"]

_LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}


class Level(IntEnum):
    DEBUG = 10
    INFO = 20
    WARN = 30
    ERROR = 40


class _State:
    def __init__(self) -> None:
        self.fmt: Literal["json", "human"] = "human" if sys.stderr.isatty() else "json"
        self.level: int = Level.INFO
        self.stream: IO[str] | None = None
        self.lock = threading.Lock()

    def out(self) -> IO[str]:
        return self.stream if self.stream is not None else sys.stderr


_state = _State()


def configure(
    *, log_format: LogFormat = "auto", level: str = "info", stream: IO[str] | None = None
) -> None:
    _state.stream = stream
    if log_format == "auto":
        _state.fmt = "human" if _state.out().isatty() else "json"
    else:
        _state.fmt = log_format
    _state.level = _LEVELS[level.lower()]


def _serialize(value: Any) -> Any:
    if isinstance(value, BaseException):
        return {
            "name": type(value).__name__,
            "message": str(value),
            "stack": "".join(traceback.format_exception(value)),
        }
    if isinstance(value, Mapping):
        return {str(k): _serialize(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_serialize(v) for v in value]
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, os.PathLike):
        return os.fspath(value)
    return str(value)


class Logger:
    """A logger with bound context. `bind()` returns a child with extra top-level fields."""

    def __init__(self, context: Mapping[str, Any] | None = None) -> None:
        self._ctx: dict[str, Any] = dict(context or {})

    def bind(self, **context: Any) -> Logger:
        return Logger({**self._ctx, **context})

    def debug(self, message: str, **data: Any) -> None:
        self._emit("debug", message, data)

    def info(self, message: str, **data: Any) -> None:
        self._emit("info", message, data)

    def warn(self, message: str, **data: Any) -> None:
        self._emit("warn", message, data)

    def error(self, message: str, **data: Any) -> None:
        self._emit("error", message, data)

    def _emit(self, level: str, message: str, data: dict[str, Any]) -> None:
        if _LEVELS[level] < _state.level:
            return
        record: dict[str, Any] = {
            "level": level,
            "message": message,
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            **_serialize(self._ctx),
        }
        if data:
            record["data"] = _serialize(data)
        line = json.dumps(record, default=str) if _state.fmt == "json" else _render_human(record)
        with _state.lock:
            try:
                out = _state.out()
                out.write(line + "\n")
                out.flush()
            except (OSError, ValueError):
                pass


def _render_human(record: dict[str, Any]) -> str:
    ts = record["ts"][11:19]
    level = record["level"].upper().ljust(5)
    ctx = " ".join(
        f"{k}={v}" for k, v in record.items() if k not in {"level", "message", "ts", "data"}
    )
    data = record.get("data") or {}
    payload = " ".join(f"{k}={_short(v)}" for k, v in data.items())
    parts = [f"{ts} {level} {record['message']}"]
    if ctx:
        parts.append(f"[{ctx}]")
    if payload:
        parts.append(payload)
    return " ".join(parts)


def _short(value: Any) -> str:
    text = json.dumps(value, default=str) if isinstance(value, dict | list) else str(value)
    return text if len(text) <= 200 else text[:197] + "..."


log = Logger()
