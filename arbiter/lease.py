"""Deadline-leased execution right for mutating diagnostics.

The lease exists so a diagnostic that *changes host state* can never be
silently authorized by an observation.  It is a separate epoch lane
(:class:`LeaseEpoch`) that must be carried explicitly; the code in
:mod:`arbiter.core` is the only writer.  This module provides the small,
testable authority that core drives, plus a validator used by site
adapters to reject stale permission tokens at the edge.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import Diagnostic, Reply


@dataclass(frozen=True)
class LeaseEpoch:
    """The ordering key for all execution rights.

    Epochs only ever increase and are never reused.  A token carries both
    the epoch and the deadline; the deadline binds the right to wall/monotonic
    time so a revoked or late grant cannot be replayed later.
    """

    number: int
    deadline: int

    def expired(self, at: int) -> bool:
        return at > self.deadline

    def is_superseded_by(self, other: "LeaseEpoch") -> bool:
        return other.number != self.number

    def __str__(self) -> str:  # pragma: no cover
        return f"epoch={self.number}@{self.deadline}"


@dataclass
class DiagnosticAuthority:
    """Monotonic grant bookkeeping.

    Not a replacement for :class:`arbiter.core.Arbiter`'s single ``_current``
    slot; it is a small, independently exercisable view of the same rule:
    at most one un-expired epoch may have the right to mutate.  Site
    adapters can validate their own token against this view.
    """

    issues: list[LeaseEpoch] = field(default_factory=list)

    def grant(self, request: Diagnostic) -> LeaseEpoch:
        epoch = LeaseEpoch(request.epoch, request.deadline)
        self.issues.append(epoch)
        return epoch

    def latest(self) -> LeaseEpoch | None:
        return self.issues[-1] if self.issues else None

    def is_current(self, token: LeaseEpoch, at: int) -> bool:
        latest = self.latest()
        if latest is None:
            return False
        return token.number == latest.number and not token.expired(at)

    def open_grants(self, at: int) -> list[LeaseEpoch]:
        return [e for e in self.issues if not e.expired(at)]


def rejects_late(request: Diagnostic, at: int) -> tuple[bool, str]:
    """Edge check: a site must not apply an answer to a lease that lapsed."""
    if request.state != Reply.ISSUED:
        return True, f"request already {request.state.value}"
    if at > request.deadline:
        return True, f"lease epoch {request.epoch} lapsed at {request.deadline}"
    return False, ""
