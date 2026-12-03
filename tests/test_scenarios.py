"""Scenario-level tests: the delayed-receipt fixtures in both retention models.

These are the acceptance tests for the brief:
  * a late all-green report never clears a fault the other end just found
  * a genuinely informed repair does clear it
  * conflicts are named during the split and answerable after recovery
  * the two retention models both produce the same *arbitration* verdict but
    differ in what a disconnected site can honestly say
"""

import unittest

from arbiter.models import Kind, Scope
from arbiter.scenarios import SCENARIOS, run
from arbiter.sim import Sim


MODES = ("central", "independent")


class ScenarioAcceptanceTest(unittest.TestCase):
    def test_late_green_never_clears_concurrent_fault(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                r = run("late_green_after_fault", mode)
                a = r.assertions
                self.assertTrue(a["fault_live"])
                self.assertTrue(a["stale_clear_refused"])
                self.assertFalse(a["confirmed_green"])
                self.assertGreaterEqual(a["open_conflicts"], 1)
                # The queued green really is causally incomparable with the fault.
                self.assertEqual(a["green_clock_relation"], "concurrent")

    def test_informed_repair_does_clear_fault(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                r = run("fault_then_later_green", mode)
                a = r.assertions
                self.assertEqual(a["follows_fault"], "after")
                self.assertTrue(a["confirmed_green"])
                self.assertEqual(a["open_conflicts"], 0)
                self.assertTrue(a["all_conflicts_closed"])
                self.assertTrue(a["journal_has_closer"])

    def test_both_faults_survive_and_green_is_refused(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                r = run("concurrent_both_offline", mode)
                a = r.assertions
                self.assertTrue(a["fault_a_live"])
                self.assertTrue(a["fault_b_live"])
                self.assertEqual(a["clear_a_vs_fault_b"], "concurrent")
                self.assertEqual(a["clear_a_vs_fault_a"], "after")
                self.assertEqual(a["open_conflicts"], 1)
                self.assertTrue(a["conflict_names_b_fault"])
                self.assertFalse(a["confirmed_green"])

    def test_narrow_green_never_clears_broad_fault(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                r = run("split_scope_green_over_global_fault", mode)
                self.assertTrue(r.assertions["hostwide_fault_live"])
                self.assertEqual(r.assertions["open_conflicts"], 1)

    def test_mutation_right_is_sequential_and_late_answers_are_archived(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                r = run("diagnostic_mutation_right", mode)
                a = r.assertions
                self.assertTrue(a["overlap_refused"])
                self.assertTrue(a["late_ack_not_applied"])
                self.assertTrue(a["late_ack_not_clearing"])
                self.assertEqual(a["late_answer_state"], "expired")
                self.assertTrue(a["new_epoch_granted"])
                self.assertEqual(a["new_epoch_number"], 2)
                self.assertTrue(a["non_holder_refused"])
                self.assertTrue(a["fault_still_live"])

    def test_held_lease_can_produce_a_legitimate_clear(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                r = run("diagnostic_clear_via_lease", mode)
                a = r.assertions
                self.assertTrue(a["applied"])
                self.assertTrue(a["confirmed_green"])
                self.assertEqual(a["no_open_conflicts"], 0)

    def test_recovery_audit_explains_every_conflict(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                r = run("recovery_audit", mode)
                a = r.assertions
                self.assertEqual(a["final_open_conflicts"], 0)
                self.assertTrue(a["all_conflicts_have_result"])
                self.assertTrue(a["resolver_named"])
                self.assertGreaterEqual(a["refusals_recorded"], 1)
                # The final state is green only because a causally-later repair
                # followed everything; it is not a default.
                self.assertTrue(a["final_confirmed"])

    def test_every_scenario_is_deterministic(self):
        for mode in MODES:
            for name in SCENARIOS:
                with self.subTest(mode=mode, scenario=name):
                    first = run(name, mode).to_dict()
                    second = run(name, mode).to_dict()
                    self.assertEqual(first, second)


class RetentionModelComparisonTest(unittest.TestCase):
    """What each site model can say on its own while the link is down."""

    def _split(self, mode: str):
        sim = Sim(mode=mode, delay=2)
        sim.partition()
        sim.tick()
        sim.measure("A", verdict=Kind.CLEAR, detail="A: local green")
        sim.tick()
        sim.measure("B", verdict=Kind.FAULT, scope=Scope("/data"), detail="B: fault")
        return sim

    def test_central_site_has_no_local_truth(self):
        sim = self._split("central")
        for site in sim.sites.values():
            state = site.local_state(sim.clock.now())
            self.assertIsNone(state["provisional"])
            self.assertIn("keeps no local truth", state["note"])
            # Every observation it took is listed as unconfirmed.
            self.assertEqual(len(state["unconfirmed"]), len(site.measurements))

    def test_independent_site_retains_evidence_with_explicit_boundary(self):
        sim = self._split("independent")
        for site in sim.sites.values():
            state = site.local_state(sim.clock.now())
            self.assertIsNotNone(state["provisional"])
            self.assertFalse(state["provisional_is_authoritative"])
            self.assertIsNotNone(state["unconfirmed_boundary"])
            self.assertGreaterEqual(state["unconfirmed_boundary"]["count"], 1)
            # Nothing is both written by this site and confirmed while cut off.
            self.assertFalse(any(e["status"] == "confirmed" for e in state["unconfirmed"]))
            self.assertEqual(state["confirmed"], [])

    def test_no_site_can_name_the_conflict_alone(self):
        # Both models must admit they cannot resolve the split alone.  In
        # practice that means the site state carries no arbitration result
        # and no reference to the other side's claim.
        for mode in MODES:
            with self.subTest(mode=mode):
                sim = self._split(mode)
                for site in sim.sites.values():
                    state = site.local_state(sim.clock.now())
                    self.assertNotIn("arbiter", state)
                    self.assertNotIn("conflict", state)
                    if mode == "central":
                        self.assertIsNone(state["provisional"])
                    else:
                        self.assertFalse(state["provisional_is_authoritative"])

    def test_independent_provisional_is_not_authoritative_even_when_green(self):
        sim = self._split("independent")
        a = sim.A.local_state(sim.clock.now())
        self.assertEqual(a["provisional"]["verdict"], "clear")
        self.assertFalse(a["provisional_is_authoritative"])
        # ... and the arbiter, which did not see it, still has no truth.
        self.assertEqual(sim.arbiter.active(), [])

    def test_arbitration_verdicts_agree_across_models(self):
        # The arbiter is the decider in both; only its inputs' local bookkeeping
        # differs.  With identical reports, the final state must be identical.
        for name in ("late_green_after_fault", "fault_then_later_green",
                     "concurrent_both_offline", "split_scope_green_over_global_fault"):
            c = run(name, "central")
            i = run(name, "independent")
            with self.subTest(scenario=name):
                self.assertEqual(
                    [x["signature"] if "signature" in x else (x["origin"], x["generation"], x["kind"], x["scope"])
                     for x in c.snapshot["arbiter"]["active"]],
                    [x["signature"] if "signature" in x else (x["origin"], x["generation"], x["kind"], x["scope"])
                     for x in i.snapshot["arbiter"]["active"]],
                )
                self.assertEqual(c.assertions, i.assertions)


if __name__ == "__main__":
    unittest.main()
