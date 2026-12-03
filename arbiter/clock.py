"""Vector clocks used as *observation generations*.

Each site owns one counter.  A report measured after a site has seen another
site's report carries a clock that causally follows it.  Two reports that
disagree are only resolved by causality: a report that is ``BEFORE`` or
``CONCURRENT`` with an active fault can never clear it.

Observation generations live here.  They are deliberately unrelated to the
diagnostic lease epochs in :mod:`arbiter.lease` (see that module's docstring).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Mapping


class Relation(str, Enum):
    EQUAL = "equal"
    BEFORE = "before"
    AFTER = "after"
    CONCURRENT = "concurrent"

    def __str__(self) -> str:  # pragma: no cover - cosmetic
        return self.value


@dataclass(frozen=True)
class VectorClock:
    """Immutable sparse vector clock over site ids."""

    entries: tuple[tuple[str, int], ...] = ()

    # -- construction -----------------------------------------------------
    @classmethod
    def empty(cls) -> "VectorClock":
        return cls(())

    @classmethod
    def of(cls, mapping: Mapping[str, int] | None = None) -> "VectorClock":
        if not mapping:
            return cls(())
        # Drop non-positive components; absent == zero.
        pairs = tuple(
            sorted((str(k), int(v)) for k, v in mapping.items() if int(v) > 0)
        )
        return cls(pairs)

    def to_dict(self) -> dict[str, int]:
        return {k: v for k, v in self.entries}

    # -- values -----------------------------------------------------------
    def value(self, site: str) -> int:
        for key, val in self.entries:
            if key == site:
                return val
        return 0

    def sites(self) -> tuple[str, ...]:
        return tuple(k for k, _ in self.entries)

    # -- mutation as value construction -----------------------------------
    def with_value(self, site: str, value: int) -> "VectorClock":
        current = {k: v for k, v in self.entries}
        if value <= 0:
            current.pop(site, None)
        else:
            current[site] = int(value)
        return VectorClock.of(current)

    def tick(self, site: str) -> "VectorClock":
        return self.with_value(site, self.value(site) + 1)

    def merge(self, other: "VectorClock") -> "VectorClock":
        merged = {k: v for k, v in self.entries}
        for key, val in other.entries:
            if val > merged.get(key, 0):
                merged[key] = val
        return VectorClock.of(merged)

    def merge_all(self, clocks: Iterable["VectorClock"]) -> "VectorClock":
        result: VectorClock = self
        for clock in clocks:
            result = result.merge(clock)
        return result

    def __lt__(self, other: "VectorClock") -> bool:  # not used for precedence
        raise TypeError("VectorClock has no total order; use compare()")

    # -- ordering ---------------------------------------------------------
    def compare(self, other: "VectorClock") -> Relation:
        """Return the causal relation ``self`` has to ``other``."""
        less = False
        greater = False
        keys = set(self.sites()) | set(other.sites())
        for key in keys:
            mine = self.value(key)
            theirs = other.value(key)
            if mine < theirs:
                less = True
            elif mine > theirs:
                greater = True
        if less and greater:
            return Relation.CONCURRENT
        if greater:
            return Relation.AFTER
        if less:
            return Relation.BEFORE
        return Relation.EQUAL

    # -- dunders ----------------------------------------------------------
    def __str__(self) -> str:
        if not self.entries:
            return "{}"
        return ",".join(f"{k}:{v}" for k, v in self.entries)

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"VectorClock({self})"
