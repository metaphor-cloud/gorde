"""Version parsing and constraints for client tools, servers and restic."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering

_VERSION_RE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")


@total_ordering
@dataclass(frozen=True)
class Version:
    parts: tuple[int, ...]

    @classmethod
    def parse(cls, text: str) -> Version:
        m = _VERSION_RE.search(text)
        if not m:
            raise ValueError(f"no version found in {text!r}")
        return cls(tuple(int(p) for p in m.groups() if p is not None))

    @property
    def major(self) -> int:
        return self.parts[0]

    def _padded(self, n: int) -> tuple[int, ...]:
        return self.parts + (0,) * (n - len(self.parts))

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        n = max(len(self.parts), len(other.parts))
        return self._padded(n) < other._padded(n)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        n = max(len(self.parts), len(other.parts))
        return self._padded(n) == other._padded(n)

    def __hash__(self) -> int:
        return hash(tuple(p for p in self.parts if p) or (0,))

    def __str__(self) -> str:
        return ".".join(str(p) for p in self.parts)


_OPS = {
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}
_CONSTRAINT_RE = re.compile(r"^\s*(>=|<=|==|!=|>|<)?\s*([0-9][0-9.]*)\s*$")


@dataclass(frozen=True)
class Constraint:
    """A comma-separated set of comparisons, e.g. `>=14`, `>=0.14,<2`."""

    text: str

    def satisfied_by(self, version: Version) -> bool:
        for clause in self.text.split(","):
            if not clause.strip():
                continue
            m = _CONSTRAINT_RE.match(clause)
            if not m:
                raise ValueError(f"bad version constraint {clause!r}")
            op = m.group(1) or ">="
            if not _OPS[op](version, Version.parse(m.group(2))):
                return False
        return True

    def __str__(self) -> str:
        return self.text
