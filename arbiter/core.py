"""The arbitration service — two independent lanes.

Lane A: observation generation (:mod:`arbiter.clock`)
    Every :class:`~arbiter.models.Observation` a site reports is recorded, and
    the live claim set is folded by *causal dominance*, never by packet arrival
    order.  A clear can only remove a live fault when its vector clock strictly
    follows that fault.  Scope establishes *which* claims contradict each other
    (a host-wide green covers every path); it never lets a stale green clear a
    fresher fault.

Lane B: diagnostic execution right (:mod:`arbiter.lease`)
    A monotonic lease epoch orders grants of "you may mutate the host".  Only
    one holder may hold the right at a time, grants expire at a deadline, and
    answers are accepted only from the epoch that currently holds the lease.
    A late or revoked answer remains in the audit trail but never changes host
    state — a mutation that "completes" after losing the right must be
    re-issued by the current holder.

Why this exists
---------------
Two sites watch one host.  After a short partition, a late all-green report
from site A must not clear the fault site B just found.  Precedence is causal,
so A's late report is simply *older than the fault it never saw*; the clock
relation is ``CONCURRENT`` and the safety rule refuses the clear.  Where two
reports genuinely diverge, the arbiter does not guess a winner: it opens an
explicit :class:`ConflictRecord`, keeps the fault live, and closes the record
only when a later report causally follows *both* sides.  The full journal,
including the refused clears and the diagnostic interlock, is what makes every
conflict answerable after recovery.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .clock import Relation, VectorClock
from .models import (
    Diagnostic,
    Disposition,
    Incident,
    Kind,
    Observation,
    Outcome,
    Reply,
    Scope,
)


class InterlockError(RuntimeError):
    """Raised when a mutating operation is attempted without the lease."""


# ---------------------------------------------------------------------------
# Lane A records
# ---------------------------------------------------------------------------


@dataclass
class ConflictRecord:
    """A divergence between two claims whose scopes overlap.

    ``resolution`` is filled in only when a later report causally follows both
    sides.  Nothing else silently removes a conflict record: an open record is
    itself evidence that the host's state is not confirmed.
    """

    seq: int
    scope: Scope
    first: Incident
    second: Incident
    opened_at: int
    reason: str
    retained: Incident | None = None
    resolution: str | None = None
    resolved_by: Incident | None = None
    resolved_at: int | None = None

    @property
    def open(self) -> bool:
        return self.resolution is None

    def involves(self, incident: Incident) -> bool:
        return incident is self.first or incident is self.second or incident is self.retained

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "scope": str(self.scope),
            "first": self.first.signature(),
            "second": self.second.signature(),
            "reason": self.reason,
            "kept": self.retained.signature() if self.retained else None,
            "opened_at": self.opened_at,
            "result": self.resolution or "open",
            "resolved_by": self.resolved_by.signature() if self.resolved_by else None,
            "resolved_at": self.resolved_at,
        }


@dataclass
class DiagnosticResult:
    """One mutating-diagnostic attempt and why it went the way it did."""

    request: Diagnostic | None
    issued: bool
    reason: str
    conflicts_with: list[int] = field(default_factory=list)
    state_before: list[Incident] = field(default_factory=list)
    state_after: list[Incident] = field(default_factory=list)
    applied: bool = False
    late: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "issued": self.issued,
            "reason": self.reason,
            "applied": self.applied,
            "late": self.late,
            "request": self.request.to_dict() if self.request else None,
            "conflicts_with": list(self.conflicts_with),
            "state_before": [c.signature() for c in self.state_before],
            "state_after": [c.signature() for c in self.state_after],
        }


@dataclass
class JournalEntry:
    """Append-only audit line for the reconstruction-after-recovery story."""

    at: int
    lane: str
    action: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"at": self.at, "lane": self.lane, "action": self.action, **self.detail}


# ---------------------------------------------------------------------------
# The arbiter
# ---------------------------------------------------------------------------


def _prefer_fault(candidates):
    """Pick the candidate most protective of safety: a fault first."""
    faults = [c for c in candidates if c.kind == Kind.FAULT]
    return faults[0] if faults else candidates[0]


class Arbiter:
    """Shared arbitration point for inspection sites on one host.

    Deliberately passive where it matters: it never infers "OK" from the
    absence of news, it never lets arrival order beat causality, and it never
    lets observation evidence authorize a mutation.
    """

    def __init__(
        self,
        host: str,
        clock: Callable[[], int],
        *,
        name: str = "central",
    ) -> None:
        self.host = host
        self.name = name
        self._clock = clock
        # Lane A.
        self.observations: list[Observation] = []
        self.incidents: list[Incident] = []
        self.conflicts: list[ConflictRecord] = []
        self._active: list[Incident] = []
        # Lane B.
        self.diagnostics: list[Diagnostic] = []
        self.epoch = 0
        self._current: Diagnostic | None = None
        # Audit.
        self.journal: list[JournalEntry] = []
        self._conflict_seq = 0
        self._request_seq = 0

    # ------------------------------------------------------------------
    # Observation lane
    # ------------------------------------------------------------------
    def ingest(self, obs: Observation, *, arrival_at: int | None = None) -> Disposition:
        """Record an observation and fold it into the live claim set.

        Arrival order is *not* used for precedence; only the vector clock is,
        and scope decides which live claims the new one contradicts.
        """
        at = self._clock() if arrival_at is None else arrival_at
        self.observations.append(obs)
        self.journal.append(
            JournalEntry(
                at=at,
                lane="observation",
                action="received",
                detail={
                    "observation": obs.to_dict(),
                    "signature": obs.signature(),
                    "uncertain": obs.uncertain,
                },
            )
        )
        return self._apply(Incident.from_observation(obs), at=at)

    # -- the decision procedure ------------------------------------------
    def _apply(self, claim: Incident, at: int) -> Disposition:
        self.incidents.append(claim)

        # 0. Exact duplicate of a live claim from the same origin.
        for other in self._active:
            if (
                other.origin == claim.origin
                and other.kind == claim.kind
                and other.scope == claim.scope
                and other.generation.compare(claim.generation) == Relation.EQUAL
            ):
                return self._dispose(claim, Outcome.SAME, "duplicate claim", at)

        rivals = [c for c in self._active if c.scope.overlaps(claim.scope)]

        # 1. Nothing live in this region: this is the new live claim.
        if not rivals:
            self._active.append(claim)
            return self._dispose(claim, Outcome.ACTIVE,
                                 "first claim for this region", at)

        rels = {r: r.generation.compare(claim.generation) for r in rivals}

        followed = [r for r, rel in rels.items() if rel == Relation.BEFORE]
        stale = [r for r, rel in rels.items() if rel == Relation.AFTER]
        ambiguous = [r for r, rel in rels.items()
                     if rel in (Relation.CONCURRENT, Relation.EQUAL)]

        # 2. Any incomparable rival is a real conflict.  Weigh it first and
        #    never mutate the existing live set: a claim that cannot be
        #    ordered against a live fault gets no authority at all, even over
        #    the regions it could have superseded.  Conservative on purpose.
        if ambiguous:
            other = _prefer_fault(ambiguous)
            why = ("equal generation" if rels[other] == Relation.EQUAL
                   else "concurrent generations")
            if other.scope == claim.scope:
                why += " in the same scope"
            else:
                why += f" (overlapping scopes {claim.scope} vs {other.scope})"
            conflict = self._open_conflict(claim, other, at, why)
            return self._weigh(claim, other, conflict, at, why)

        # 3. Claim is causally older than an overlapping live claim: stale.
        #    Nothing is applied; the live set is untouched.
        if stale:
            self._log("observation", "rejected-stale", claim, Outcome.STALE,
                      "causally older than an overlapping live claim", at)
            return self._dispose(
                claim, Outcome.STALE,
                "arrived late; causally older than the live claim it overlaps", at,
            )

        # 4. Claim causally follows the overlapping live claims.  It supersedes
        #    those whose regions it covers.  A clear that follows a fault but
        #    covers less than the fault's region does *not* erase it; instead
        #    both stay live (a regional confirmation) and no conflict is made.
        covered = [r for r in followed if self._covers(claim, r)]
        uncovered = [r for r in followed if r not in covered]

        self._close_settled_conflicts(claim, at)
        if covered:
            self._active = [c for c in self._active if c not in covered]
        self._active.append(claim)

        if uncovered:
            self._log("observation", "accepted-partial", claim, Outcome.ACTIVE,
                      "follows and partially covers the live set", at)
            return self._dispose(
                claim, Outcome.ACTIVE,
                "causally follows the live set and covers part of it; the "
                "fault outside the covered region is kept", at,
            )
        self._log("observation", "accepted-supersedes", claim, Outcome.ACTIVE,
                  "causally follows and covers the live claims", at)
        return self._dispose(
            claim, Outcome.ACTIVE,
            "causally supersedes the live claim(s) it overlaps", at,
        )

    def _weigh(
        self, claim: Incident, other: Incident, conflict: ConflictRecord,
        at: int, why: str,
    ) -> Disposition:
        """Adjudicate a claim that cannot be causally ordered against a rival.

        The live set is never mutated destructively here except to remove a
        claim that the new claim *contradicts* over the region it names.

        1. Same verdict on both sides -> agreement; record closed immediately.
        2. New claim is a clear, rival is a fault -> the clear is refused.  A
           clear that could not have seen the fault cannot outrank it.  This
           is the rule that protects against the late all-green report.
        3. New claim is a fault, rival is a clear -> the fault contradicts the
           clear over its region, so the fault becomes live and the clear is
           removed.  Both sides are preserved in the conflict record.
        """
        if claim.kind == other.kind:
            conflict.retained = other
            conflict.resolution = (
                f"both sides are {claim.kind.value}; treated as agreement, "
                "incumbent retained"
            )
            conflict.resolved_at = at
            self._log("observation", "conflict-agreement", claim, Outcome.SAME, why, at)
            return self._dispose(claim, Outcome.SAME, f"{why}; both sides agree", at)

        if claim.kind == Kind.CLEAR:
            conflict.retained = other
            # The record stays open: only a later claim that causally follows
            # both sides may close it.  A refused clear does not resolve it.
            self._log("observation", "refused-clear", claim, Outcome.UNSAFE, why, at)
            return self._dispose(
                claim, Outcome.UNSAFE,
                f"{why}; the clear cannot causally outrank the live fault, so it "
                f"is refused and the fault retained (conflict #{conflict.seq} open)", at,
            )

        # New claim is a fault, rival a clear.
        conflict.retained = claim
        self._active = [c for c in self._active if c is not other]
        self._active.append(claim)
        self._log("observation", "conflict-fault-supersedes-clear", claim,
                  Outcome.CONFLICT, why, at)
        return self._dispose(
            claim, Outcome.CONFLICT,
            f"{why}; the fault and the clear contradict each other over "
            f"{claim.scope}, so the fault stays live and conflict "
            f"#{conflict.seq} stays open", at,
        )

    def _covers(self, claim: Incident, rival: Incident) -> bool:
        """Does the newer claim replace the older one it causally follows?

        Within one region, always.  A newer fault always replaces an older
        claim (the newer measurement is simply more recent knowledge).  A
        newer clear replaces an older clear anywhere, and replaces a fault
        only when its region contains the fault's region — otherwise the
        fault is still current *somewhere*, so it stays live alongside the
        narrower confirmation.
        """
        if claim.scope == rival.scope:
            return True
        if claim.kind == Kind.FAULT:
            return True
        if rival.kind == Kind.CLEAR:
            return True
        return claim.scope.contains(rival.scope)

    # -- helpers ---------------------------------------------------------
    def _open_conflict(self, claim: Incident, other: Incident, at: int,
                      reason: str) -> ConflictRecord:
        """Open (or reuse) a conflict record for these two sides.

        Several stale greens from the same site can land after one fault; each
        is a separate refused clear, but they all describe the *same* unresolved
        divergence (that site's greens never saw this fault).  Reusing the
        record keeps the audit readable without hiding any refused claim — each
        refusal still gets its own journal entry.  A record is reused only while
        it is still open and its two sides are still the same pair of facts.
        """
        for record in self.conflicts:
            if (
                record.open
                and record.scope == (claim.scope if claim.scope.path is not None else other.scope)
                and record.first.signature() == other.signature()
                and record.retained is other
            ):
                return record
        self._conflict_seq += 1
        scope = claim.scope if claim.scope.path is not None else other.scope
        record = ConflictRecord(
            seq=self._conflict_seq,
            scope=scope,
            first=other,
            second=claim,
            opened_at=at,
            reason=reason,
        )
        self.conflicts.append(record)
        self._log("observation", "conflict-opened", claim, Outcome.CONFLICT,
                  f"#{record.seq}: {reason}", at)
        return record

    def _close_settled_conflicts(self, claim: Incident, at: int) -> None:
        """Close conflicts this claim genuinely settles.

        The claim must causally follow *both* recorded sides, and it must
        supersede the side the conflict left live (``retained``) over that
        side's region.  Following both sides is not enough on its own: a
        narrow green that follows a host-wide fault still leaves the fault
        current everywhere else, so the conflict stays open.
        """
        for record in self.conflicts:
            if not record.open:
                continue
            if not self._settles(claim, record):
                continue
            record.resolution = f"settled by causally later claim {claim.signature()}"
            record.resolved_by = claim
            record.resolved_at = at
            self._log("observation", "conflict-closed", claim, Outcome.ACTIVE,
                      f"#{record.seq}", at)

    def _settles(self, claim: Incident, record: ConflictRecord) -> bool:
        if not claim.scope.overlaps(record.scope):
            return False
        follows_first = claim.generation.compare(record.first.generation) == Relation.AFTER
        follows_second = claim.generation.compare(record.second.generation) == Relation.AFTER
        if not (follows_first and follows_second):
            return False
        retained = record.retained
        if retained is None or retained is claim:
            return True
        # Must actually supersede the retained side over its region.
        return self._covers(claim, retained)

    def _dispose(self, claim: Incident, outcome: Outcome, reason: str, at: int) -> Disposition:
        return Disposition(
            claim=claim,
            outcome=outcome,
            reason=reason,
            active=list(self._active),
        )

    def _log(self, lane: str, action: str, claim: Incident, outcome: Outcome,
             reason: str, at: int) -> None:
        self.journal.append(
            JournalEntry(
                at=at,
                lane=lane,
                action=action,
                detail={
                    "claim": claim.signature(),
                    "outcome": outcome.value,
                    "reason": reason,
                    "active": [c.signature() for c in self._active],
                },
            )
        )

    # ------------------------------------------------------------------
    # Diagnostic lane: execution right
    # ------------------------------------------------------------------
    def request_diagnostic(
        self,
        *,
        target_site: str,
        reason_detail: str,
        timeout: int,
        scope: Scope | None = None,
        requested_by: str = "arbiter",
    ) -> DiagnosticResult:
        """Issue a mutating diagnostic to exactly one holder.

        Authority is sequential: while a previous lease is outstanding the
        request is refused unless that lease has lapsed.  A lapsed lease is
        expired first so epoch numbers stay strictly increasing and are never
        reused.
        """
        at = self._clock()
        scope = scope or Scope()
        state_before = list(self._active)

        if self._current is not None and self._current.pending():
            current = self._current
            if at >= current.deadline:
                self._close_lease(current, Reply.EXPIRED, at,
                                 f"lapsed at {current.deadline} before the new request")
            else:
                self._log("diagnostic", "refused-overlap", self._lease_claim(current),
                          Outcome.CONFLICT, f"epoch {current.epoch} still held", at)
                return DiagnosticResult(
                    request=None,
                    issued=False,
                    reason=(
                        f"lease epoch {current.epoch} is still held by "
                        f"{current.target_site} until {current.deadline}; the execution "
                        "right is sequential, refusing overlap"
                    ),
                    conflicts_with=[current.id],
                    state_before=state_before,
                    state_after=list(self._active),
                )

        self.epoch += 1
        self._request_seq += 1
        request = Diagnostic.new(
            id=self._request_seq,
            target_site=target_site,
            epoch=self.epoch,
            deadline=at + timeout,
            scope=scope,
            issued_at=at,
            reason_detail=reason_detail,
            requested_by=requested_by,
        )
        self.diagnostics.append(request)
        self._current = request
        self._log("diagnostic", "issued", self._lease_claim(request), Outcome.ACTIVE,
                  f"epoch {request.epoch} granted to {target_site} until {request.deadline}", at)
        return DiagnosticResult(
            request=request,
            issued=True,
            reason=f"epoch {request.epoch} granted to {target_site}",
            state_before=state_before,
            state_after=list(self._active),
        )

    def revoke_diagnostic(self, request: Diagnostic, *, reason: str) -> DiagnosticResult:
        """Withdraw a lease before it is answered (e.g. the holder lost the link)."""
        at = self._clock()
        state_before = list(self._active)
        if request.state != Reply.ISSUED:
            return DiagnosticResult(
                request=request, issued=False,
                reason=f"epoch {request.epoch} already {request.state.value}",
                state_before=state_before, state_after=list(self._active), applied=False,
            )
        self._close_lease(request, Reply.REVOKED, at, reason)
        return DiagnosticResult(
            request=request, issued=True,
            reason=f"epoch {request.epoch} revoked: {reason}",
            state_before=state_before, state_after=list(self._active), applied=False,
        )

    def acknowledge_diagnostic(
        self,
        request: Diagnostic,
        *,
        site: str,
        generation: VectorClock,
        kind: Kind,
        detail: str = "",
        as_observation: bool = False,
    ) -> DiagnosticResult:
        """Accept, or refuse, a holder's answer to a diagnostic.

        Answers to lapsed or superseded epochs are recorded for the audit trail
        but never applied: accepting one would let a stale execution lane
        retroactively change what the host says.
        """
        at = self._clock()
        state_before = list(self._active)

        if request.state != Reply.ISSUED:
            self._log("diagnostic", "ignored-terminal", self._lease_claim(request),
                      Outcome.STALE, request.state.value, at)
            return DiagnosticResult(
                request=request, issued=False,
                reason=f"request epoch {request.epoch} is already {request.state.value}",
                state_before=state_before, state_after=list(self._active),
                applied=False, late=True,
            )

        if site != request.target_site:
            self._log("diagnostic", "refused-not-holder", self._lease_claim(request),
                      Outcome.UNSAFE, f"{site} is not {request.target_site}", at)
            return DiagnosticResult(
                request=request, issued=False,
                reason=f"{site} is not the lease holder ({request.target_site})",
                state_before=state_before, state_after=list(self._active), applied=False,
            )

        lapsed = at > request.deadline
        superseded = self._current is None or request.epoch != self._current.epoch
        if lapsed or superseded:
            state = Reply.EXPIRED if lapsed else Reply.REVOKED
            self._close_lease(request, state, at, detail, generation=generation)
            why = "lapsed before its answer" if lapsed else "superseded by a newer epoch"
            self._log("diagnostic", "late-answer-recorded", self._lease_claim(request),
                      Outcome.STALE, why, at)
            return DiagnosticResult(
                request=request, issued=True,
                reason=(
                    f"answer for epoch {request.epoch} arrived after the lease {why}; "
                    "recorded for audit only, host state unchanged and no clear applied"
                ),
                state_before=state_before, state_after=list(self._active),
                applied=False, late=True,
            )

        request.state = Reply.ACKED
        request.acked_at = at
        request.acked_generation = generation
        request.acked_detail = detail
        self._current = None
        self._log("diagnostic", "acknowledged", self._lease_claim(request), Outcome.ACTIVE,
                  f"epoch {request.epoch} acknowledged by {site}", at)
        if as_observation:
            # A fresh measurement obtained while holding the right still goes
            # through the observation lane so its clock is checked.
            self.ingest(
                Observation(
                    site=site,
                    generation=generation,
                    verdict=kind,
                    scope=request.scope,
                    measured_at=at,
                    detail=detail,
                ),
                arrival_at=at,
            )
        return DiagnosticResult(
            request=request, issued=True,
            reason=f"epoch {request.epoch} acknowledged by {site}; execution right released",
            state_before=state_before, state_after=list(self._active), applied=True,
        )

    def _close_lease(
        self, request: Diagnostic, state: Reply, at: int, detail: str = "",
        *, generation: VectorClock | None = None,
    ) -> None:
        request.state = state
        request.acked_at = at
        if generation is not None:
            request.acked_generation = generation
        if detail:
            request.acked_detail = detail
        if self._current is request:
            self._current = None
        self._log("diagnostic", state.value, self._lease_claim(request), Outcome.STALE,
                  detail or f"epoch {request.epoch} {state.value}", at)

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    def active(self) -> list[Incident]:
        return list(self._active)

    def faults(self) -> list[Incident]:
        return [c for c in self._active if c.kind == Kind.FAULT]

    def open_conflicts(self) -> list[ConflictRecord]:
        return [c for c in self.conflicts if c.open]

    def uncertain_scopes(self) -> list[str]:
        """Regions whose live state is not settled because a conflict is open."""
        return sorted({str(c.scope) for c in self.conflicts if c.open})

    def status(self) -> dict[str, Any]:
        faults = self.faults()
        return {
            "host": self.host,
            "name": self.name,
            "confirmed_green": not faults and not self.open_conflicts() and bool(self._active),
            "active": [c.to_dict() for c in self._active],
            "open_conflicts": [c.to_dict() for c in self.open_conflicts()],
            "unconfirmed_scopes": self.uncertain_scopes(),
            "epoch": self.epoch,
            "lease": self._current.to_dict() if self._current else None,
        }

    def history(self) -> list[dict[str, Any]]:
        return [entry.to_dict() for entry in self.journal]

    def conflicts_history(self) -> list[dict[str, Any]]:
        return [c.to_dict() for c in self.conflicts]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _lease_claim(self, request: Diagnostic) -> Incident:
        """Pseudo-claim so lane-B journal entries share the observation shape.

        The empty clock is deliberate: this record exists to make the audit
        readable, and it is never a claim on the observation lane.
        """
        return Incident(
            origin=f"lease:{request.target_site}",
            generation=VectorClock.empty(),
            kind=Kind.FAULT,
            scope=request.scope,
            measured_at=request.issued_at,
            detail=request.reason_detail,
            seq=request.id,
        )
