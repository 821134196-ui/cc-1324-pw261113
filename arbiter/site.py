"""Inspection sites: local clocks, retained evidence, and the offline boundary.

A site is deliberately dumb.  It measures, ticks its own observation counter,
and hands reports to the transport.  It does **not** decide who is right.

Two configurations of the same :class:`Site` are exercised by the scenarios:

``central``
    A report is forwarded to the shared arbiter on arrival; the site keeps no
    local truth.  While disconnected it can only say "everything I measured
    is in-flight / unconfirmed".  It cannot name a conflict, because it has
    never seen the other side; it can only name the *boundary* of what it does
    not know.

``independent``
    The site keeps its own append-only ledger.  Entries written while linked
    are marked ``confirmed`` only once the arbiter has actually seen them; the
    rest are explicitly ``unconfirmed`` and are never presented as a merged
    truth.  ``local_state`` returns a *provisional* maximal local observation
    only if one dominates all others, and labels it as provisional.

The same scenario scripts run in both modes: the difference the comparison
shows is not "who wins" but what each model is able to say about its own
ignorance during the split, and how much of the later arbitration it can
reconstruct on its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .clock import Relation, VectorClock
from .models import Kind, Observation, Scope


@dataclass
class LedgerEntry:
    """One line in a site's retained ledger."""

    observation: Observation
    written_at: int
    #: When the arbiter (or the peer) confirmed receipt; ``None`` = unconfirmed.
    confirmed_at: int | None = None
    confirmed_by: str = ""

    @property
    def confirmed(self) -> bool:
        return self.confirmed_at is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation": self.observation.to_dict(),
            "written_at": self.written_at,
            "confirmed_at": self.confirmed_at,
            "confirmed_by": self.confirmed_by,
            "status": "confirmed" if self.confirmed else "unconfirmed",
        }


class Site:
    """One inspector of one host."""

    def __init__(
        self,
        site_id: str,
        host: str,
        clock: "ClockSource",
        *,
        mode: str = "central",
        validity_window: int | None = None,
    ) -> None:
        if mode not in ("central", "independent"):
            raise ValueError(f"unknown mode {mode!r}")
        self.id = site_id
        self.host = host
        self.clock = clock
        self.mode = mode
        self.validity_window = validity_window
        # One component of every vector clock this site emits.
        self.counter = 0
        # What this site has merged from other sites' generations.
        self.seen: VectorClock = VectorClock.empty()
        # Every measurement this site has taken.
        self.measurements: list[Observation] = []
        # Independent mode only; empty in central mode.
        self.ledger: list[LedgerEntry] = []
        self.offline = False

    # -- measuring -------------------------------------------------------
    def observe(
        self,
        *,
        verdict: Kind,
        scope: Scope | None = None,
        detail: str = "",
    ) -> Observation:
        """Take a measurement, tick the local counter, and retain it."""
        self.counter += 1
        generation = self.seen.with_value(self.id, self.counter)
        at = self.clock.now()
        obs = Observation(
            site=self.id,
            generation=generation,
            verdict=verdict,
            scope=scope or Scope(),
            measured_at=at,
            seq=len(self.measurements) + 1,
            detail=detail,
        )
        self.measurements.append(obs)
        if self.mode == "independent":
            self.ledger.append(LedgerEntry(observation=obs, written_at=at))
        return obs

    # -- hearing from others --------------------------------------------
    def receive(self, obs: Observation, *, at: int, via: str) -> None:
        """Merge another site's generation into this site's ``seen`` clock."""
        self.seen = self.seen.merge(obs.generation)
        if self.mode == "independent":
            self.ledger.append(
                LedgerEntry(observation=obs, written_at=at,
                            confirmed_at=at, confirmed_by=via)
            )

    def confirm(self, obs: Observation, *, at: int, by: str = "arbiter") -> None:
        """Mark a locally-written report as actually received by ``by``."""
        for entry in self.ledger:
            if entry.observation.signature() == obs.signature() and not entry.confirmed:
                entry.confirmed_at = at
                entry.confirmed_by = by

    # -- honest local view ----------------------------------------------
    def local_state(self, at: int) -> dict[str, Any]:
        """What this site can honestly say while disconnected.

        Never invents a merged truth and never lets a local provisional
        reading masquerade as confirmation.  The ``unconfirmed_boundary``
        names exactly the span of time/receipt that is unknown, which is
        what the brief asks the independent model to make explicit.
        """
        unconfirmed = [e for e in self.ledger if not e.confirmed] if self.mode == "independent" else []
        if self.mode == "central":
            pending = [
                {
                    "observation": m.to_dict(),
                    "boundary": "not yet delivered to the arbiter",
                    "written_at": m.measured_at,
                }
                for m in self.measurements
                if not self._any_confirmation(m)
            ]
            return {
                "site": self.id,
                "mode": self.mode,
                "provisional": None,
                "unconfirmed": pending,
                "unconfirmed_boundary": self._boundary(pending),
                "note": (
                    "central mode keeps no local truth; every measurement must "
                    "reach the arbiter before it means anything"
                ),
            }

        provisional = self._provisional()
        boundary = self._boundary([e.to_dict() for e in unconfirmed])
        return {
            "site": self.id,
            "mode": self.mode,
            "provisional": provisional.to_dict() if provisional else None,
            "provisional_is_authoritative": False,
            "unconfirmed": [e.to_dict() for e in unconfirmed],
            "confirmed": [e.to_dict() for e in self.ledger if e.confirmed],
            "unconfirmed_boundary": boundary,
            "note": (
                "independent mode retains its own evidence; the provisional state "
                "is not a merge and cannot clear anything the other side reported. "
                "Only the arbiter can do that."
            ),
        }

    def _provisional(self) -> Observation | None:
        """A maximal local observation, if one causally dominates all others."""
        if not self.measurements:
            return None
        newest = max(self.measurements, key=lambda o: (o.generation.value(self.id),
                                                       o.measured_at))
        for obs in self.measurements:
            rel = newest.generation.compare(obs.generation)
            if rel in (Relation.BEFORE, Relation.CONCURRENT):
                return None  # genuinely divergent; no single honest answer
        return newest

    def _any_confirmation(self, obs: Observation) -> bool:
        return any(
            e.observation.signature() == obs.signature() and e.confirmed
            for e in self.ledger
        )

    @staticmethod
    def _boundary(unconfirmed: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not unconfirmed:
            return None
        stamps = [u["written_at"] for u in unconfirmed]
        return {
            "earliest_unconfirmed": min(stamps),
            "latest_unconfirmed": max(stamps),
            "count": len(unconfirmed),
            "meaning": (
                "between these times this site has no outside confirmation; "
                "anything the other site decided then is invisible here"
            ),
        }


class ClockSource:
    """Injectable monotonic clock so fixtures are deterministic."""

    def __init__(self, start: int = 0) -> None:
        self._now = int(start)

    def now(self) -> int:
        return self._now

    def advance(self, delta: int = 1) -> int:
        self._now += int(delta)
        return self._now

    def set(self, value: int) -> int:
        self._now = int(value)
        return self._now
