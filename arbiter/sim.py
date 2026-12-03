"""Deterministic scenario driver used by the experiments and the tests.

``Sim`` owns the clock, the two sites, the network, and the arbitration
service.  Steps are explicit integers so a report can be replayed and compared
run-for-run, which is what the "measured record" requirement needs.

The driver only uses the arbiter's public calls, so the scenarios double as
acceptance tests for the API.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .core import Arbiter
from .models import Diagnostic, Kind, Observation, Scope
from .network import Network
from .site import ClockSource, Site


@dataclass
class TimelineEvent:
    at: int
    label: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"at": self.at, "label": self.label, **self.detail}


class Sim:
    """One host, two sites, one arbiter, one partitionable link."""

    def __init__(
        self,
        *,
        mode: str = "central",
        delay: int = 1,
        validity_window: int = 100,
        start: int = 0,
    ) -> None:
        self.host = "host-01"
        self.clock = ClockSource(start)
        self.network = Network()
        for dest in ("central", "A", "B"):
            self.network.set_link(dest, True)
        self.mode = mode
        self.delay = delay
        self.arbiter = Arbiter(self.host, self.clock.now, name="central")
        self.A = Site("A", self.host, self.clock, mode=mode, validity_window=validity_window)
        self.B = Site("B", self.host, self.clock, mode=mode, validity_window=validity_window)
        self.sites = {"A": self.A, "B": self.B}
        self.timeline: list[TimelineEvent] = []

    # -- primitive actions ----------------------------------------------
    def tick(self, delta: int = 1) -> int:
        return self.clock.advance(delta)

    def note(self, label: str, **detail: Any) -> None:
        self.timeline.append(TimelineEvent(at=self.clock.now(), label=label, detail=detail))

    def _other(self, site_id: str) -> str:
        return "B" if site_id == "A" else "A"

    def measure(
        self,
        site_id: str,
        *,
        verdict: Kind,
        scope: Scope | None = None,
        detail: str = "",
        to_peer: bool = True,
        to_central: bool = True,
    ) -> Observation:
        """A site measures; the report goes out over the (possibly split) link."""
        site = self.sites[site_id]
        obs = site.observe(verdict=verdict, scope=scope, detail=detail)
        self.note(
            f"site:{site_id}:observes",
            verdict=verdict.value,
            generation=str(obs.generation),
            scope=str(obs.scope),
            detail=detail,
        )
        if to_central:
            self.network.send(destination="central", observation=obs,
                              sent_at=self.clock.now(), delay=self.delay)
        if to_peer:
            self.network.send(destination=self._other(site_id), observation=obs,
                              sent_at=self.clock.now(), delay=self.delay)
        return obs

    def deliver(self, *, up_to: int | None = None) -> list[tuple[str, Observation]]:
        """Deliver everything due now (or up to ``up_to``) to its destination."""
        now = self.clock.now() if up_to is None else up_to
        delivered: list[tuple[str, Observation]] = []
        for dest, obs, _arrived in self.network.due(now):
            delivered.append((dest, obs))
            if dest == "central":
                self._deliver_to_arbiter(obs)
            elif dest in self.sites:
                self._deliver_to_peer(dest, obs)
            else:  # pragma: no cover - defensive
                continue
        self.note("delivery-round", destinations=[d for d, _ in delivered],
                  reports=[o.signature() for _, o in delivered])
        return delivered

    def _deliver_to_arbiter(self, obs: Observation) -> None:
        disp = self.arbiter.ingest(obs, arrival_at=self.clock.now())
        origin = self.sites.get(obs.site)
        if origin is not None:
            origin.confirm(obs, at=self.clock.now(), by="arbiter")
        self.note(
            "arbiter:disposition",
            outcome=disp.outcome.value,
            reason=disp.reason,
            claim=disp.claim.signature(),
            active=[c.signature() for c in disp.active],
        )

    def _deliver_to_peer(self, dest: str, obs: Observation) -> None:
        site = self.sites[dest]
        site.receive(obs, at=self.clock.now(), via=f"peer:{obs.site}")
        self.note(f"site:{dest}:receives", report=obs.signature())

    def partition(self, *, destination: str = "central") -> None:
        """Cut the reporting link.  Default: sites can no longer reach the
        arbiter; peer traffic (site<->site) stays up unless cut as well."""
        self.network.partition(self.clock.now(), destination=destination)
        for site in self.sites.values():
            site.offline = True
        self.note("partition", destination=destination)

    def heal(self, *, delay: int | None = None) -> None:
        self.network.heal(self.clock.now(), delay=self.delay if delay is None else delay)
        for site in self.sites.values():
            site.offline = False
        self.note("heal", delay=self.delay if delay is None else delay)

    # -- diagnostics -----------------------------------------------------
    def request_diagnostic(self, *, target: str, reason: str, timeout: int,
                           scope: Scope | None = None):
        result = self.arbiter.request_diagnostic(
            target_site=target, reason_detail=reason, timeout=timeout, scope=scope
        )
        self.note(
            "arbiter:request-diagnostic",
            target=target,
            issued=result.issued,
            reason=result.reason,
            request=result.request.to_dict() if result.request else None,
            conflicts_with=result.conflicts_with,
        )
        return result

    def ack_diagnostic(self, request: Diagnostic, *, verdict: Kind,
                       scope: Scope | None = None, detail: str = "",
                       as_observation: bool = False):
        site = self.sites[request.target_site]
        obs = site.observe(verdict=verdict, scope=scope or request.scope, detail=detail)
        result = self.arbiter.acknowledge_diagnostic(
            request,
            site=request.target_site,
            generation=obs.generation,
            kind=verdict,
            detail=detail,
            as_observation=as_observation,
        )
        self.note(
            "arbiter:diagnostic-answer",
            site=request.target_site,
            verdict=verdict.value,
            request_epoch=request.epoch,
            applied=result.applied,
            late=result.late,
            reason=result.reason,
        )
        return result, obs

    def late_ack_diagnostic(self, request: Diagnostic, *, verdict: Kind,
                            detail: str = "", as_observation: bool = False):
        """Answer from a holder whose transport queued it past the deadline.

        The observation is produced *now* (locally), but the answer reaches
        the arbiter later; this helper only exercises the arbiter side of that
        ordering, which is what matters for the audit trail.
        """
        site = self.sites[request.target_site]
        obs = site.observe(verdict=verdict, scope=request.scope, detail=detail)
        result = self.arbiter.acknowledge_diagnostic(
            request, site=request.target_site, generation=obs.generation,
            kind=verdict, detail=detail, as_observation=as_observation,
        )
        self.note("arbiter:diagnostic-answer-late",
                  site=request.target_site, verdict=verdict.value,
                  request_epoch=request.epoch, applied=result.applied,
                  late=result.late, reason=result.reason)
        return result, obs

    # -- summaries -------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        return {
            "at": self.clock.now(),
            "mode": self.mode,
            "host": self.host,
            "arbiter": self.arbiter.status(),
            "conflicts": self.arbiter.conflicts_history(),
            "network": {
                "in_flight": self.network.in_flight(),
                "held": self.network.held(),
                "links": dict(self.network.up),
            },
            "sites": {sid: s.local_state(self.clock.now()) for sid, s in self.sites.items()},
            "timeline": [e.to_dict() for e in self.timeline],
            "journal": self.arbiter.history(),
        }
