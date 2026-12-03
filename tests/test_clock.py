"""Unit tests for the vector clock — the observation generation.

Run: python3 -m unittest discover -s tests -v
"""

import unittest

from arbiter.clock import Relation, VectorClock


class VectorClockTest(unittest.TestCase):
    def test_empty_equal(self):
        self.assertEqual(VectorClock.empty().compare(VectorClock.empty()), Relation.EQUAL)

    def test_single_component_orders(self):
        a1 = VectorClock.of({"A": 1})
        a2 = VectorClock.of({"A": 2})
        self.assertEqual(a1.compare(a2), Relation.BEFORE)
        self.assertEqual(a2.compare(a1), Relation.AFTER)

    def test_concurrent(self):
        a1b1 = VectorClock.of({"A": 1, "B": 1})
        a2b0 = VectorClock.of({"A": 2})
        b2a0 = VectorClock.of({"B": 2})
        self.assertEqual(a2b0.compare(b2a0), Relation.CONCURRENT)
        self.assertEqual(b2a0.compare(a2b0), Relation.CONCURRENT)
        self.assertEqual(a1b1.compare(a2b0), Relation.CONCURRENT)

    def test_merge_takes_max_and_confirms_order(self):
        a = VectorClock.of({"A": 1})
        b = VectorClock.of({"B": 1})
        merged = a.merge(b)
        self.assertEqual(merged.to_dict(), {"A": 1, "B": 1})
        self.assertEqual(a.compare(merged), Relation.BEFORE)
        self.assertEqual(b.compare(merged), Relation.BEFORE)
        self.assertEqual(merged.compare(b), Relation.AFTER)

    def test_merge_with_seen_advances_the_site_counter(self):
        seen = VectorClock.of({"A": 1, "B": 1})
        next_obs = seen.with_value("A", seen.value("A") + 1)
        self.assertEqual(next_obs.to_dict(), {"A": 2, "B": 1})
        # The site's fresh measurement follows B's fault it just saw.
        self.assertEqual(VectorClock.of({"A": 1, "B": 1}).compare(next_obs), Relation.BEFORE)

    def test_tick(self):
        self.assertEqual(VectorClock.of({"A": 3}).tick("A").value("A"), 4)

    def test_zero_components_are_absent(self):
        self.assertEqual(VectorClock.of({"A": 0, "B": 1}).to_dict(), {"B": 1})

    def test_compare_to_plain_dict_returns_int_not_total_order(self):
        from arbiter.clock import VectorClock as VC
        with self.assertRaises(TypeError):
            VC.of({"A": 1}) < VC.of({"A": 2})


if __name__ == "__main__":
    unittest.main()
