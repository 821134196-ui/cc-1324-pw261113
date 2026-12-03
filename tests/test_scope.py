"""Unit tests for scope containment / contradiction."""

import unittest

from arbiter.models import Scope


class ScopeTest(unittest.TestCase):
    def test_hostwide_contains_everything(self):
        star = Scope("*")
        self.assertTrue(star.contains(Scope("*")))
        self.assertTrue(star.contains(Scope("/data")))
        self.assertTrue(star.contains(Scope("/data/mnt")))

    def test_path_aggregation_is_slash_aware(self):
        data = Scope("/data")
        self.assertTrue(data.contains(Scope("/data")))
        self.assertTrue(data.contains(Scope("/data/mnt")))
        self.assertFalse(data.contains(Scope("/database")))  # not a prefix, a sibling

    def test_missing_path_is_not_ancestor_of_specific(self):
        self.assertFalse(Scope("/data").contains(Scope("*")))

    def test_overlaps_is_symmetric(self):
        a = Scope("/data")
        b = Scope("/data/mnt")
        c = Scope("/logs")
        self.assertTrue(a.overlaps(b))
        self.assertTrue(b.overlaps(a))
        self.assertFalse(a.overlaps(c))
        self.assertTrue(Scope("*").overlaps(Scope("/logs")))

    def test_more_specific(self):
        self.assertTrue(Scope("/data").is_more_specific(Scope("*")))
        self.assertFalse(Scope("*").is_more_specific(Scope("/data")))

    def test_equality_is_value_based(self):
        self.assertEqual(Scope("/data"), Scope("/data"))
        self.assertEqual(hash(Scope("/data")), hash(Scope("/data")))


if __name__ == "__main__":
    unittest.main()
