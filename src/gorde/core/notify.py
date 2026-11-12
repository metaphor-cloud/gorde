"""Lifecycle notifications. The beacon (P2) implements this; the default does nothing.

A notifier must never raise into the job engine: a monitoring system that can take down
the thing it monitors is worse than no monitoring.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from gorde.core.job import RunResult


class Notifier(Protocol):
    def started(self, job: str, run_id: str) -> None: ...

    def finished(self, result: RunResult) -> None: ...


class NullNotifier:
    def started(self, job: str, run_id: str) -> None:
        return None

    def finished(self, result: RunResult) -> None:
        return None
