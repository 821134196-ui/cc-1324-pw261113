"""A small deterministic network that models short partitions and delayed receipt.

Nothing here is clever on purpose: one boolean link per destination, one
priority queue of in-flight deliveries ordered by ``available_at``.  That is
enough to reproduce the brief's failure mode — a green report sitting in a
queue while the other site finds a fault — without any sleep or wall clock.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .models import Observation


@dataclass(order=True)
class _Queued:
    available_at: int
    seq: int
    destination: str = field(compare=False)
    observation: Observation = field(compare=False)
    sent_at: int = field(compare=False, default=0)


class Network:
    """In-flight reports with per-destination link state.

    ``partition()`` stops new deliveries *and* holds everything already
    queued.  ``heal(delay, deliver_at)`` re-schedules those held reports with
    ``delay`` added, which is exactly the "late receipt" the brief asks us to
    exercise.  A held report keeps its original observation generation, so
    the receiver can tell it is old no matter when it lands.
    """

    def __init__(self) -> None:
        self.up: dict[str, bool] = {}
        self._queue: list[_Queued] = []
        self._held: list[_Queued] = []
        self._seq = 0
        #: Every delivery event, for the audit report.
        self.events: list[dict[str, Any]] = []

    # -- link state -----------------------------------------------------
    def set_link(self, destination: str, up: bool) -> None:
        self.up[destination] = up

    def is_up(self, destination: str) -> bool:
        return self.up.get(destination, True)

    # -- sending / delivery ---------------------------------------------
    def send(
        self,
        *,
        destination: str,
        observation: Observation,
        sent_at: int,
        delay: int,
    ) -> None:
        self._seq += 1
        item = _Queued(
            available_at=sent_at + max(0, delay),
            seq=self._seq,
            destination=destination,
            observation=observation,
            sent_at=sent_at,
        )
        self.events.append(
            {
                "event": "send",
                "at": sent_at,
                "destination": destination,
                "observation": observation.signature(),
                "scheduled_for": item.available_at,
                "link_up": self.is_up(destination),
            }
        )
        if not self.is_up(destination):
            self._held.append(item)
        else:
            self._queue.append(item)

    def partition(self, at: int, destination: str = "central") -> None:
        """Drop one destination's link and hold everything queued for it.

        The default destination is the arbiter, which models "the sites can
        no longer report to the arbitration service".  Site-to-site traffic
        can be cut separately if a scenario wants the peers cut as well.
        """
        self.up[destination] = False
        self.events.append({"event": "partition", "at": at, "destination": destination,
                            "held": len(self._queue)})
        held: list[_Queued] = []
        remaining: list[_Queued] = []
        for item in self._queue:
            (held if item.destination == destination else remaining).append(item)
        self._held.extend(held)
        self._queue = remaining

    def heal(self, at: int, *, delay: int = 0) -> None:
        """Restore every destination and re-schedule held traffic.

        ``delay`` is added to every held report's original send time, i.e. the
        reports that were stuck are the ones that arrive *late*, not the ones
        sent after the link came back.
        """
        for dest in list(self.up):
            self.up[dest] = True
        released = self._held
        self._held = []
        for item in released:
            item.available_at = max(item.available_at, at) + delay
            self._queue.append(item)
        self.events.append(
            {"event": "heal", "at": at, "released": len(released), "release_delay": delay}
        )

    def due(self, at: int) -> list[tuple[str, Observation, int]]:
        """Pop all deliveries whose time has come, in (available_at, seq) order."""
        self._queue.sort()
        ready: list[tuple[str, Observation, int]] = []
        remaining: list[_Queued] = []
        for item in self._queue:
            if item.available_at <= at:
                ready.append((item.destination, item.observation, item.available_at))
                self.events.append(
                    {
                        "event": "deliver",
                        "at": item.available_at,
                        "now": at,
                        "destination": item.destination,
                        "observation": item.observation.signature(),
                        "sent_at": item.sent_at,
                        "late_receipt": (at - item.available_at) if at > item.available_at else False,
                    }
                )
            else:
                remaining.append(item)
        self._queue = remaining
        return ready

    # -- views -----------------------------------------------------------
    def in_flight(self) -> list[dict[str, Any]]:
        return [
            {
                "destination": item.destination,
                "available_at": item.available_at,
                "observation": item.observation.signature(),
            }
            for item in sorted(self._queue)
        ]

    def held(self) -> list[dict[str, Any]]:
        return [
            {
                "destination": item.destination,
                "sent_at": item.sent_at,
                "observation": item.observation.signature(),
            }
            for item in self._held
        ]
