"""A check result, shared by `doctor` and driver preflight."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

CheckStatus = Literal["ok", "warn", "fail", "skip"]


@dataclass
class Check:
    name: str
    status: CheckStatus
    detail: str = ""
    reason: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.status == "fail"


def failures(checks: list[Check]) -> list[Check]:
    return [c for c in checks if c.failed]
