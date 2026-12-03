"""Unit tests for the diagnostic execution lane.

The properties under test:
  * at most one outstanding lease; overlap is refused without burning an epoch
  * an answer is only applied to the epoch that currently holds the right
  * a late or superseded answer is recorded but changes nothing
  * only the lease holder may answer
"""

import unittest

from arbiter.clock import VectorClock
from arbiter.core import Arbiter
from arbiter.models import Kind, Observation, Scope
from arbiter.site import ClockSource


class DiagnosticLaneTest(unittest.TestCase):
    def setUp(self):
        self.clock = ClockSource(0)
        self.arb = Arbiter("host-01", self.clock.now)

    def _fault(self, site="A", gen=None, scope=None):
        self.arb.ingest(
            Observation(
                site=site,
                generation=VectorClock.of(gen or {site: 1}),
                verdict=Kind.FAULT,
                scope=scope or Scope("/data"),
                measured_at=0,
            ),
            arrival_at=0,
        )

    def test_lease_grants_one_holder_and_refuses_overlap(self):
        self.clock.set(0)
        first = self.arb.request_diagnostic(
            target_site="A", reason_detail="fsck /data", timeout=10, scope=Scope("/data")
        )
        self.assertTrue(first.issued)
        self.assertEqual(first.request.epoch, 1)
        self.clock.set(1)
        second = self.arb.request_diagnostic(
            target_site="B", reason_detail="fsck /data too", timeout=10
        )
        self.assertFalse(second.issued)
        self.assertEqual(self.arb.epoch, 1, "a refused request must not burn an epoch")
        self.assertIn("epoch 1", second.reason)

    def test_lapsed_lease_is_expired_then_new_epoch_issued(self):
        self.clock.set(0)
        first = self.arb.request_diagnostic(
            target_site="A", reason_detail="fsck", timeout=10
        )
        self.clock.set(15)
        second = self.arb.request_diagnostic(
            target_site="B", reason_detail="fsck", timeout=10
        )
        self.assertTrue(second.issued)
        self.assertEqual(first.request.state.value, "expired")
        self.assertEqual(second.request.epoch, 2)

    def test_late_answer_recorded_but_not_applied(self):
        self.clock.set(0)
        self._fault()
        lease = self.arb.request_diagnostic(
            target_site="A", reason_detail="fsck", timeout=10, scope=Scope("/data")
        )
        self.clock.set(20)  # past deadline
        result = self.arb.acknowledge_diagnostic(
            lease.request, site="A",
            generation=VectorClock.of({"A": 1}), kind=Kind.CLEAR,
            as_observation=False,
        )
        self.assertFalse(result.applied)
        self.assertTrue(result.late)
        self.assertEqual(lease.request.state.value, "expired")
        # A late answer must not clear the live fault.
        self.assertTrue(self.arb.faults())
        self.assertTrue(any(
            e["action"] == "late-answer-recorded" for e in self.arb.history()
        ))

    def test_late_answer_as_observation_goes_through_the_clock_check(self):
        # Even when the holder asks to route the answer through the
        # observation lane, it is concurrent with the fault it would clear,
        # so the observation lane refuses it.  Two independent interlocks.
        self.clock.set(0)
        self._fault(gen={"B": 1})
        lease = self.arb.request_diagnostic(
            target_site="A", reason_detail="fsck", timeout=10, scope=Scope("/data")
        )
        self.clock.set(20)
        result = self.arb.acknowledge_diagnostic(
            lease.request, site="A",
            generation=VectorClock.of({"A": 1}), kind=Kind.CLEAR,
            as_observation=True,
        )
        self.assertFalse(result.applied)
        self.assertTrue(self.arb.faults())

    def test_only_holder_may_answer(self):
        self.clock.set(0)
        lease = self.arb.request_diagnostic(
            target_site="A", reason_detail="fsck", timeout=10
        )
        self.clock.set(1)
        result = self.arb.acknowledge_diagnostic(
            lease.request, site="B",
            generation=VectorClock.of({"B": 1}), kind=Kind.CLEAR,
        )
        self.assertFalse(result.issued)
        self.assertIn("not the lease holder", result.reason)
        # The lease is untouched: still pending, still A's.
        self.assertEqual(lease.request.state.value, "issued")

    def test_revoked_lease_prior_holder_cannot_answer(self):
        self.clock.set(0)
        lease = self.arb.request_diagnostic(
            target_site="A", reason_detail="fsck", timeout=10
        )
        self.arb.revoke_diagnostic(lease.request, reason="A lost the link")
        self.clock.set(1)
        result = self.arb.acknowledge_diagnostic(
            lease.request, site="A",
            generation=VectorClock.of({"A": 1}), kind=Kind.CLEAR,
        )
        self.assertFalse(result.applied)
        self.assertTrue(result.late)  # terminal, so flagged
        self.assertEqual(lease.request.state.value, "revoked")

    def test_ack_while_holding_applies_and_releases(self):
        self.clock.set(0)
        self._fault(gen={"B": 1})
        lease = self.arb.request_diagnostic(
            target_site="A", reason_detail="repair", timeout=10, scope=Scope("/data")
        )
        self.clock.set(2)
        # The holder has seen the fault, so the new generation follows it.
        gen = VectorClock.of({"A": 1, "B": 1})
        result = self.arb.acknowledge_diagnostic(
            lease.request, site="A", generation=gen, kind=Kind.CLEAR,
            as_observation=True,
        )
        self.assertTrue(result.applied)
        self.assertEqual(lease.request.state.value, "acked")
        self.assertIsNone(self.arb._current)
        self.assertEqual(self.arb.faults(), [])
        self.assertTrue(self.arb.status()["confirmed_green"])

    def test_epochs_strictly_increase(self):
        epochs = []
        for i in range(3):
            self.clock.set(i * 20)
            res = self.arb.request_diagnostic(
                target_site="A" if i % 2 else "B",
                reason_detail=f"d{i}", timeout=10,
            )
            epochs.append(res.request.epoch)
            self.clock.set(res.request.deadline + 1)  # lapse each one
        self.assertEqual(epochs, [1, 2, 3])

    def test_status_reports_no_lease_once_released(self):
        self.clock.set(0)
        lease = self.arb.request_diagnostic(
            target_site="A", reason_detail="fsck", timeout=10
        )
        self.assertEqual(self.arb.status()["lease"]["epoch"], 1)
        self.clock.set(1)
        self.arb.acknowledge_diagnostic(
            lease.request, site="A",
            generation=VectorClock.of({"A": 1}), kind=Kind.FAULT,
        )
        self.assertIsNone(self.arb.status()["lease"])


if __name__ == "__main__":
    unittest.main()
