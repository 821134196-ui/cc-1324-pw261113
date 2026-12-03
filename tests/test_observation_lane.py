"""Unit tests for the observation lane of the arbiter.

The safety property under test: a green that does not causally follow a live
fault can never clear it, regardless of arrival order or scope.
"""

import unittest

from arbiter.clock import Relation, VectorClock
from arbiter.core import Arbiter
from arbiter.models import Kind, Observation, Outcome, Scope
from arbiter.site import ClockSource


class FakeClock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        self.now += 1
        return self.now


def obs(site, gen, verdict, scope=None, detail="", seq=1):
    return Observation(
        site=site,
        generation=VectorClock.of(gen),
        verdict=verdict,
        scope=scope or Scope("*"),
        measured_at=seq,
        seq=seq,
        detail=detail,
    )


class ObservationLaneTest(unittest.TestCase):
    def setUp(self):
        self.clock = ClockSource(0)

    def _arb(self):
        return Arbiter("host-01", self.clock.now)

    def test_first_claim_is_active(self):
        a = self._arb()
        d = a.ingest(obs("A", {"A": 1}, Kind.CLEAR))
        self.assertEqual(d.outcome, Outcome.ACTIVE)
        self.assertTrue(a.status()["confirmed_green"])

    def test_causally_later_green_clears_fault(self):
        a = self._arb()
        a.ingest(obs("A", {"B": 1}, Kind.FAULT, Scope("/data")))
        # A has seen B's fault (generation includes B) and repairs.
        d = a.ingest(obs("A", {"A": 1, "B": 1}, Kind.CLEAR, Scope("/data")))
        self.assertEqual(d.outcome, Outcome.ACTIVE)
        self.assertEqual(a.faults(), [])
        self.assertTrue(a.status()["confirmed_green"])

    def test_late_green_cannot_clear_concurrent_fault(self):
        a = self._arb()
        # B's fault is live.
        a.ingest(obs("B", {"B": 1}, Kind.FAULT, Scope("/data")))
        # A's green never saw it: generation only A.
        d = a.ingest(obs("A", {"A": 2}, Kind.CLEAR, Scope("/data")))
        self.assertEqual(d.outcome, Outcome.UNSAFE)
        self.assertIn("cannot causally outrank", d.reason)
        self.assertEqual(len(a.faults()), 1)
        self.assertFalse(a.status()["confirmed_green"])

    def test_late_green_hostwide_cannot_clear_path_fault(self):
        a = self._arb()
        a.ingest(obs("B", {"B": 1}, Kind.FAULT, Scope("/data/mnt")))
        d = a.ingest(obs("A", {"A": 2}, Kind.CLEAR, Scope("*")))
        self.assertEqual(d.outcome, Outcome.UNSAFE)
        self.assertTrue(any(c.scope.path == "/data/mnt" for c in a.faults()))

    def test_late_fault_does_not_clear_either_but_becomes_live(self):
        # A fault concurrent with a clear is live; the clear is removed only
        # over the region the fault names.
        a = self._arb()
        a.ingest(obs("A", {"A": 1}, Kind.CLEAR, Scope("*")))
        d = a.ingest(obs("B", {"B": 1}, Kind.FAULT, Scope("/data")))
        self.assertEqual(d.outcome, Outcome.CONFLICT)
        faults = a.faults()
        self.assertEqual(len(faults), 1)
        self.assertEqual(faults[0].scope.path, "/data")
        self.assertEqual(a.uncertain_scopes(), ["/data"])
        self.assertFalse(a.status()["confirmed_green"])

    def test_stale_report_is_recorded_not_applied(self):
        a = self._arb()
        a.ingest(obs("A", {"A": 2}, Kind.CLEAR, Scope("/data")))
        d = a.ingest(obs("A", {"A": 1}, Kind.FAULT, Scope("/data")))  # older
        self.assertEqual(d.outcome, Outcome.STALE)
        self.assertEqual(a.faults(), [])
        # But the stale observation IS retained in the audit trail.
        self.assertEqual(len(a.observations), 2)
        self.assertTrue(any(e["action"] == "rejected-stale" for e in a.history()))

    def test_duplicate_is_same(self):
        a = self._arb()
        o = obs("A", {"A": 1}, Kind.CLEAR)
        a.ingest(o)
        d = a.ingest(o)
        self.assertEqual(d.outcome, Outcome.SAME)

    def test_narrow_repair_leaves_unseen_fault_live(self):
        a = self._arb()
        a.ingest(obs("A", {"A": 1}, Kind.FAULT, Scope("/data")))
        a.ingest(obs("B", {"B": 1}, Kind.FAULT, Scope("/logs")))
        # A re-measures /data only; follows its own fault, not B's.
        # It overlaps only /data; B's /logs fault is not a rival at all.
        d = a.ingest(obs("A", {"A": 2}, Kind.CLEAR, Scope("/data")))
        self.assertEqual(d.outcome, Outcome.ACTIVE)
        self.assertEqual([f.scope.path for f in a.faults()], ["/logs"])

    def test_same_generation_opposite_verdict_is_conflict(self):
        a = self._arb()
        g = VectorClock.of({"A": 1, "B": 1})
        a.ingest(Observation("A", g, Kind.FAULT, Scope("/data"), 1, 1))
        a.ingest(Observation("B", g, Kind.CLEAR, Scope("/data"), 1, 1))
        self.assertEqual(len(a.open_conflicts()), 1)
        self.assertEqual(a.status()["unconfirmed_scopes"], ["/data"])

    def test_conflict_closes_only_when_later_claim_follows_both(self):
        a = self._arb()
        a.ingest(obs("A", {"A": 1}, Kind.CLEAR, Scope("/data")))
        a.ingest(obs("B", {"B": 1}, Kind.FAULT, Scope("/data")))
        # A has now seen B's generation and rechecks.
        repair = obs("A", {"A": 2, "B": 1}, Kind.CLEAR, Scope("/data"))
        d = a.ingest(repair)
        self.assertEqual(d.outcome, Outcome.ACTIVE)
        self.assertEqual(a.open_conflicts(), [])
        self.assertEqual(len(a.conflicts), 1)
        self.assertEqual(a.conflicts[0].resolved_by.signature(), repair.signature())

    def test_journal_explains_every_disposition(self):
        a = self._arb()
        a.ingest(obs("A", {"A": 1}, Kind.CLEAR))
        a.ingest(obs("B", {"B": 1}, Kind.FAULT, Scope("/data")))
        a.ingest(obs("A", {"A": 2}, Kind.CLEAR, Scope("/data")))
        actions = {e["action"] for e in a.history()}
        self.assertIn("received", actions)
        self.assertIn("conflict-opened", actions)
        self.assertIn("refused-clear", actions)
        for entry in a.history():
            if entry["action"] in ("refused-clear", "conflict-opened", "rejected-stale"):
                self.assertTrue(entry["reason"])


if __name__ == "__main__":
    unittest.main()
