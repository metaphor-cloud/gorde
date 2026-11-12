"""Turn SIGTERM/SIGINT into an exception in the main thread so cleanup code runs.

Python only raises KeyboardInterrupt for SIGINT. A cron-driven job is stopped with SIGTERM,
which by default kills the interpreter without running `finally` blocks - leaving staging
directories and credential files behind. `handle_signals()` installs handlers for the
duration of a `with` block and restores the previous handlers on exit.
"""

from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Callable, Iterator
from typing import Any

from gorde.core.errors import Interrupted
from gorde.core.logging import log

_HANDLED = (signal.SIGTERM, signal.SIGINT) + ((signal.SIGHUP,) if hasattr(signal, "SIGHUP") else ())


class SignalState:
    def __init__(self) -> None:
        self.received: int | None = None
        self._on_signal: list[Callable[[int], None]] = []

    def on_signal(self, fn: Callable[[int], None]) -> None:
        """Register a callback run inside the handler (e.g. terminate a child process)."""
        self._on_signal.append(fn)

    def _handle(self, signum: int, _frame: Any) -> None:
        self.received = signum
        log.warn("signal received, shutting down", reason="signal", signal=signum)
        for fn in list(self._on_signal):
            with contextlib.suppress(Exception):
                fn(signum)
        raise Interrupted(signum)


@contextlib.contextmanager
def handle_signals() -> Iterator[SignalState]:
    state = SignalState()
    if threading.current_thread() is not threading.main_thread():
        yield state
        return
    previous = {s: signal.getsignal(s) for s in _HANDLED}
    for s in _HANDLED:
        signal.signal(s, state._handle)
    try:
        yield state
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
