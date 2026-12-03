"""Tests for the standalone lease-authority helpers."""

import unittest

from arbiter.lease import DiagnosticAuthority, LeaseEpoch, rejects_late
from arbiter.models import Diagnostic, Scope


def make(epoch=1, deadline=10):
    return Diagnostic.new(
        id=epoch,
        target_site="A",
        epoch=epoch,
        deadline=deadline,
        scope=Scope("/data"),
        issued_at=0,
        reason_detail="fsck",
    )


class LeaseEpochTest(unittest.TestCase):
    def test_expiry_is_strictly_after_deadline(self):
        e = LeaseEpoch(1, deadline=10)
        self.assertFalse(e.expired(10))
        self.assertTrue(e.expired(11))

    def test_epoch_numbers_identify_supersession(self):
        self.assertTrue(LeaseEpoch(1, 10).is_superseded_by(LeaseEpoch(2, 20)))
        self.assertFalse(LeaseEpoch(2, 20).is_superseded_by(LeaseEpoch(2, 30)))


class DiagnosticAuthorityTest(unittest.TestCase):
    def test_only_latest_unexpired_token_is_current(self):
        auth = DiagnosticAuthority()
        first = auth.grant(make(epoch=1, deadline=10))
        second = auth.grant(make(epoch=2, deadline=20))
        self.assertFalse(auth.is_current(first, at=5))
        self.assertTrue(auth.is_current(second, at=5))
        self.assertFalse(auth.is_current(second, at=25))

    def test_open_grants_reports_all_unexpired(self):
        auth = DiagnosticAuthority()
        auth.grant(make(epoch=1, deadline=10))
        auth.grant(make(epoch=2, deadline=20))
        self.assertEqual(len(auth.open_grants(at=5)), 2)
        self.assertEqual(len(auth.open_grants(at=25)), 0)


class RejectsLateTest(unittest.TestCase):
    def test_accepts_live_request(self):
        ok, why = rejects_late(make(deadline=10), at=5)
        self.assertFalse(ok)

    def test_rejects_lapsed(self):
        bad, why = rejects_late(make(deadline=10), at=11)
        self.assertTrue(bad)
        self.assertIn("lapsed", why)

    def test_rejects_terminal(self):
        d = make(deadline=10)
        d.state = __import__("arbiter.models", fromlist=["Reply"]).Reply.ACKED
        bad, why = rejects_late(d, at=5)
        self.assertTrue(bad)
        self.assertIn("already", why)


if __name__ == "__main__":
    unittest.main()
