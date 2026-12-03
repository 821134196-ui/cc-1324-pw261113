"""Core data types for the inspection arbiter.

The vocabulary is chosen so the three concerns stay visibly separate:

* ``Observation``  - what a site *measured*.  Read-only, recorded forever.
* ``Incident``     - what a site *diagnosed* on the host.  Its ``kind`` is one
  of ``FAULT`` / ``CLEAR`` and it carries its own observation generation.
* ``Lease``        - who holds the right to *perform* a mutating diagnostic
  right now.  It has an ``epoch`` which is ordered separately from any
  vector clock, because forcing a diagnostic changes host state and may
  reorder lanes that observation alone cannot reorder.

Timestamps come from a caller supplied ``clock()`` callable returning integer
nanoseconds (or any monotonic integer).  Nothing in the library reads the wall
clock, which keeps the delayed-receipt fixtures deterministic and replayable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .clock import VectorClock


class Kind(str, Enum):
    FAULT = "fault"
    CLEAR = "clear"

    def __str__(self) -> str:  # pragma: no cover
        return self.value


@dataclass(frozen=True)
class Scope:
    """Where an incident applies.

    ``None`` means "anywhere on the host", which is how a site expresses the
    coarse claim "the host is reachable and green".  A path scope applies only
    to that path.  A path-scoped fault is *more specific* and therefore wins a
    tie, but scope never overrides causality: an older green still loses to a
    concurrent newer fault regardless of how broad its scope is.
    """

    path: str | None = None

    def __post_init__(self) -> None:
        value = (self.path or "").strip()
        # ``"*"`` is the public spelling of the host-wide scope; normalise it
        # to ``None`` so containment has a single representation to test.
        object.__setattr__(self, "path", None if value in ("", "*") else value)

    def __str__(self) -> str:
        return self.path or "*"

    def is_more_specific(self, other: "Scope") -> bool:
        return other.path is None and self.path is not None

    def contains(self, other: "Scope") -> bool:
        """True when this scope's region includes ``other``'s region.

        ``*`` contains everything.  A path contains itself and its
        slash-delimited descendants (``/data`` contains ``/data/mnt`` but not
        ``/database``).  This is what lets a host-wide green claim contradict
        a path-scoped fault; without it the arbiter would treat a green
        "everything is fine" and a fault "this mount is broken" as unrelated
        statements.
        """
        if self.path is None:
            return True
        if other.path is None:
            return False
        if self.path == other.path:
            return True
        return other.path.startswith(self.path.rstrip("/") + "/")

    def overlaps(self, other: "Scope") -> bool:
        return self.contains(other) or other.contains(self)


@dataclass(frozen=True)
class Observation:
    """A measured state from one site at one observation generation."""

    site: str
    generation: VectorClock
    verdict: Kind
    scope: Scope = field(default_factory=Scope)
    measured_at: int = 0
    #: Sequence number local to ``site``; lets the fixture show "which report".
    seq: int = 0
    #: Set when the report could not be confirmed within its validity window.
    uncertain: bool = False
    detail: str = ""

    def key(self) -> tuple:
        return (
            self.site,
            self.scope.path,
            self.verdict.value,
            self.generation.to_dict(),
            self.measured_at,
            self.seq,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "site": self.site,
            "generation": str(self.generation),
            "verdict": self.verdict.value,
            "scope": str(self.scope),
            "measured_at": self.measured_at,
            "seq": self.seq,
            "uncertain": self.uncertain,
            "detail": self.detail,
        }

    def signature(self) -> str:
        return (
            f"{self.site}@{self.generation}:{self.verdict.value}"
            f"[{self.scope}]"
        )


@dataclass(frozen=True)
class Incident:
    """What a site diagnosed after an observation.

    Deriving it from the observation keeps the lineage explicit: the
    ``generation`` is the observation generation, the ``origin`` is the site
    id, the ``measured_at`` is when the measurement happened.
    """

    origin: str
    generation: VectorClock
    kind: Kind
    scope: Scope = field(default_factory=Scope)
    measured_at: int = 0
    detail: str = ""
    seq: int = 0

    @classmethod
    def from_observation(cls, obs: Observation, kind: Kind | None = None) -> "Incident":
        return cls(
            origin=obs.site,
            generation=obs.generation,
            kind=kind or obs.verdict,
            scope=obs.scope,
            measured_at=obs.measured_at,
            detail=obs.detail,
            seq=obs.seq,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "generation": str(self.generation),
            "kind": self.kind.value,
            "scope": str(self.scope),
            "measured_at": self.measured_at,
            "seq": self.seq,
            "detail": self.detail,
        }

    def signature(self) -> str:
        return f"{self.origin}@{self.generation}:{self.kind.value}[{self.scope}]"


class Outcome(str, Enum):
    """How a claim was disposed of by :class:`arbiter.core.Arbiter`."""

    ACTIVE = "active"            #: claim is the current assertion
    SUPERSEDED = "superseded"    #: a strictly newer claim replaced it
    UNSAFE = "unsafe"            #: a concurrent claim outranks it (safety veto)
    CONFLICT = "conflict"        #: unresolved concurrent conflict, recorded
    SAME = "same"                #: duplicate, no effect
    STALE = "stale"              #: older than an already-live claim

    def __str__(self) -> str:  # pragma: no cover
        return self.value


@dataclass
class Disposition:
    """The result of one ingest, and what it did to the active set."""

    claim: Incident
    outcome: Outcome
    reason: str
    active: list[Incident] = field(default_factory=list)
    forked_scope: list[Incident] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim.to_dict(),
            "outcome": self.outcome.value,
            "reason": self.reason,
            "active": [c.signature() for c in self.active],
        }


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


class Reply(str, Enum):
    """Diagnostic request state machine.

    ``ISSUED`` -> pending.  ``ACKED`` -> applied by a holder (answer arrived).
    ``EXPIRED`` -> the lease lapsed before any answer.  ``REVOKED`` -> another
    authority superseded the request while it was still running.
    """

    ISSUED = "issued"
    ACKED = "acked"
    EXPIRED = "expired"
    REVOKED = "revoked"

    def __str__(self) -> str:  # pragma: no cover
        return self.value




@dataclass
class Diagnostic:
    """A request to *perform a mutating diagnostic* on the host.

    Important: a diagnostic is not an observation.  Holding the lease is the
    only right to change the host; the epoch orders every grant.  A late
    ``ACKED`` from a superseded epoch is reported to the caller and *never*
    clears an incident, because changing the host back is itself a mutation
    and must be re-issued by the current holder.
    """

    id: int
    target_site: str
    epoch: int
    deadline: int
    scope: Scope
    reason_detail: str = ""
    issued_at: int = 0
    #: Requested by whom; used for the audit trail only.
    requested_by: str = "arbiter"
    state: Reply = Reply.ISSUED
    acked_at: int | None = None
    acked_generation: VectorClock | None = None
    acked_detail: str = ""

    @classmethod
    def new(
        cls,
        *,
        id: int,
        target_site: str,
        epoch: int,
        deadline: int,
        scope: Scope,
        issued_at: int,
        reason_detail: str = "",
        requested_by: str = "arbiter",
    ) -> "Diagnostic":
        return cls(
            id=id,
            target_site=target_site,
            epoch=epoch,
            deadline=deadline,
            scope=scope,
            issued_at=issued_at,
            reason_detail=reason_detail,
            requested_by=requested_by,
        )

    def pending(self) -> bool:
        return self.state == Reply.ISSUED

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target_site": self.target_site,
            "epoch": self.epoch,
            "deadline": self.deadline,
            "scope": str(self.scope),
            "state": self.state.value,
            "issued_at": self.issued_at,
            "acked_at": self.acked_at,
            "acked_generation": str(self.acked_generation) if self.acked_generation else None,
            "detail": self.acked_detail,
            "requested_by": self.requested_by,
            "reason": self.reason_detail,
        }
