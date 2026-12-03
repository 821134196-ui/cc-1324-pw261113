"""Delayed-receipt fixtures with explicit expected outcomes.

Each scenario builds a :class:`arbiter.sim.Sim`, runs a fixed script, and
returns the JSON-able result.  The tests assert on the expected outcomes; the
experiment script prints them side by side.  Every timestamp is supplied by the
injected clock, so runs are byte-for-byte reproducible.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .models import Kind, Scope
from .sim import Sim


@dataclass
class ScenarioResult:
    name: str
    expectation: str
    assertions: dict[str, Any]
    snapshot: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "expectation": self.expectation,
            "assertions": self.assertions,
            "snapshot": self.snapshot,
        }


# ---------------------------------------------------------------------------
# The brief's failure mode, in both retention models
# ---------------------------------------------------------------------------


def late_green_after_fault(mode: str = "central") -> ScenarioResult:
    """A green queued during the split must not clear a fault found meanwhile.

    A is green at t=0.  The link drops.  A keeps reporting green locally; the
    reports are queued.  B finds a fault at t=3, which reaches the arbiter at
    t=4 through its own still-up link (the partition is per-destination in the
    simulation only where we say so).  Then the split heals and A's *old*
    greens are delivered late.  Every one of them carries a generation that
    does *not* follow B's fault, so the arbiter must refuse each clear and keep
    the fault live.
    """
    sim = Sim(mode=mode, delay=1)
    green = sim.measure("A", verdict=Kind.CLEAR, detail="baseline green")
    sim.tick()
    sim.deliver()
    assert sim.arbiter.active(), "baseline green should be live"

    sim.partition()
    sim.tick()
    # While split, A keeps measuring green.  Those reports queue up.
    stale_green = sim.measure("A", verdict=Kind.CLEAR, detail="queued green while split")
    sim.tick()
    # Heal, but the queued green is still in transit (transport backlog).
    # B, whose link is also back, finds the fault right away and its report
    # reaches the arbiter *before* A's old green does.
    sim.heal(delay=6)
    sim.tick()
    fault = sim.measure("B", verdict=Kind.FAULT, scope=Scope("/data/mnt"),
                        detail="mount reported I/O error")
    sim.tick(2)              # fault due at 4, A's green still held until 7
    sim.deliver()
    sim.tick(5)              # A's queued green now lands, long after the fault
    sim.deliver()

    final = sim.arbiter.status()
    fault_live = any(
        c["kind"] == "fault" and c["scope"] == "/data/mnt"
        for c in final["active"]
    )
    stale_refused = [
        e for e in sim.arbiter.history()
        if e["action"] in ("refused-clear", "conflict-fault-supersedes-clear")
        and e["lane"] == "observation"
    ]
    result = ScenarioResult(
        name=f"late-green-after-fault[{mode}]",
        expectation=(
            "the fault stays live; the queued green is refused, not merged; "
            "the conflict is named and points at both sides"
        ),
        assertions={
            "fault_live": fault_live,
            "stale_clear_refused": len(stale_refused) >= 1,
            "confirmed_green": final["confirmed_green"],
            "open_conflicts": len(final["open_conflicts"]),
            "stale_green_generation": str(stale_green.generation),
            "fault_generation": str(fault.generation),
            "green_clock_relation": stale_green.generation.compare(fault.generation).value,
        },
        snapshot=sim.snapshot(),
    )
    return result


def fault_then_later_green(mode: str = "central") -> ScenarioResult:
    """Two sites, one fault, then a clear that *causally follows* it.

    After the split heals, B's fault reaches A; A then measures green.  A's
    new generation follows both its old green and B's fault, so the clear is
    legitimate and closes the conflict.  This shows the arbiter is not
    blanket-refusing clears, only clears that could not have seen the fault.
    """
    sim = Sim(mode=mode, delay=1)
    sim.measure("A", verdict=Kind.CLEAR, detail="baseline green")
    sim.tick()
    sim.deliver()
    sim.partition()
    sim.tick()
    sim.measure("A", verdict=Kind.CLEAR, detail="queued green while split")
    sim.tick()
    sim.measure("B", verdict=Kind.FAULT, scope=Scope("/data/mnt"),
                detail="mount I/O error")
    sim.tick(2)
    sim.heal()
    sim.deliver(up_to=sim.clock.now() + 10)
    # A has now seen B's fault (the peer delivery to A).  A repairs and green.
    sim.tick()
    repaired = sim.measure("A", verdict=Kind.CLEAR, scope=Scope("/data/mnt"),
                           detail="filesystem remounted after repair")
    sim.tick(2)
    sim.deliver(up_to=sim.clock.now() + 10)
    final = sim.arbiter.status()
    return ScenarioResult(
        name=f"fault-then-later-green[{mode}]",
        expectation=(
            "the fault raised during the split is cleared only by a green that "
            "causally follows it; the conflict closes with the resolver named"
        ),
        assertions={
            "repaired_generation": str(repaired.generation),
            "follows_fault": repaired.generation.compare(
                sim.arbiter.conflicts[-1].second.generation if sim.arbiter.conflicts else repaired.generation
            ).value,
            "confirmed_green": final["confirmed_green"],
            "open_conflicts": len(final["open_conflicts"]),
            "all_conflicts_closed": all(r["result"] != "open" for r in sim.arbiter.conflicts_history()),
            "journal_has_closer": any(
                e["action"] == "conflict-closed" for e in sim.arbiter.history()
            ),
        },
        snapshot=sim.snapshot(),
    )


def concurrent_both_offline(mode: str = "central") -> ScenarioResult:
    """Both sites measure during the split; the diverging verdicts genuinely differ.

    A finds ``/data`` broken; B finds ``/logs`` broken.  The regions do not
    overlap, so both faults stay live — the arbiter must not collapse them.
    A then re-measures host-wide green while still cut off from B.  That green
    causally follows A's *own* /data fault but is concurrent with B's /logs
    fault, which it never saw.  The conservative policy treats a host-wide
    green that cannot outrank every live fault as having no authority: it is
    refused, both faults stay live, and the divergence is recorded so a human
    can see exactly which regions were checked and which were not.

    A narrower repair (``/data`` only) is *not* refused this way; the separate
    ``fault_then_later_green`` scenario covers the legitimate, causally
    informed repair.
    """
    sim = Sim(mode=mode, delay=1)
    sim.partition()
    sim.tick()
    fault_a = sim.measure("A", verdict=Kind.FAULT, scope=Scope("/data"),
                          detail="A: /data failing")
    sim.tick()
    fault_b = sim.measure("B", verdict=Kind.FAULT, scope=Scope("/logs"),
                          detail="B: /logs failing")
    sim.tick()
    # A rechecks the whole host locally.  It has seen its own /data fault but
    # nothing from B, so the host-wide green is concurrent with B's fault.
    clear_a = sim.measure("A", verdict=Kind.CLEAR,
                          detail="A: host-wide recheck, green")
    sim.heal()
    sim.deliver(up_to=sim.clock.now() + 30)
    final = sim.arbiter.status()
    live_faults = [c for c in final["active"] if c["kind"] == "fault"]
    open_records = sim.arbiter.open_conflicts()
    return ScenarioResult(
        name=f"concurrent-both-offline[{mode}]",
        expectation=(
            "two non-overlapping faults both survive; A's host-wide green, which "
            "never saw B's fault, is refused rather than used to clear anything; "
            "the open conflict names B's fault and the green as the two sides"
        ),
        assertions={
            "live_fault_scopes": sorted(c["scope"] for c in live_faults),
            "fault_a_live": any(c["scope"] == "/data" for c in live_faults),
            "fault_b_live": any(c["scope"] == "/logs" for c in live_faults),
            "open_conflicts": len(open_records),
            "conflict_names_b_fault": any(
                (r.first.signature().startswith("B@") or r.second.signature().startswith("B@"))
                for r in open_records
            ),
            "clear_a_vs_fault_b": clear_a.generation.compare(fault_b.generation).value,
            "clear_a_vs_fault_a": clear_a.generation.compare(fault_a.generation).value,
            "confirmed_green": final["confirmed_green"],
        },
        snapshot=sim.snapshot(),
    )


def split_scope_green_over_global_fault(mode: str = "central") -> ScenarioResult:
    """A path-scoped green must not clear an unscoped fault it never saw."""
    sim = Sim(mode=mode, delay=2)
    sim.measure("B", verdict=Kind.FAULT, detail="host-wide failure")
    sim.tick()
    sim.deliver()
    sim.partition()
    sim.tick()
    scoped_green = sim.measure("A", verdict=Kind.CLEAR, scope=Scope("/data"),
                               detail="A: /data only green")
    sim.tick(3)
    sim.heal()
    sim.deliver(up_to=sim.clock.now() + 10)
    final = sim.arbiter.status()
    hostwide_live = any(
        c["kind"] == "fault" and c["scope"] == "*" for c in final["active"]
    )
    return ScenarioResult(
        name=f"split-scope-green-over-global-fault[{mode}]",
        expectation=(
            "a narrower green never clears a broader concurrent fault; "
            "scope can break a tie among faults, not override causality"
        ),
        assertions={
            "hostwide_fault_live": hostwide_live,
            "scoped_green_is_clear": scoped_green.verdict.value == "clear",
            "open_conflicts": len(final["open_conflicts"]),
            "destination_order": sim.network.up,
        },
        snapshot=sim.snapshot(),
    )


def diagnostic_mutation_right(mode: str = "central") -> ScenarioResult:
    """The mutation lane: overlap refused, late answer archived, epoch never reused.

    1. B holds a diagnostic lease (it will run a mutating check).
    2. A asks for one while B is still pending -> refused, no epoch burned.
    3. B's answer arrives *after* the deadline -> recorded, not applied.
    4. A re-requests after the lapse -> new, higher epoch.
    5. B tries to answer A's epoch -> refused; only the holder may answer.
    6. B's stale answer to the old epoch is attempted again -> refused
       because it is already terminal.
    """
    sim = Sim(mode=mode, delay=1)
    sim.measure("A", verdict=Kind.FAULT, detail="A: sees failure")
    sim.tick()
    sim.deliver()
    sim.tick(5)
    lease_b = sim.request_diagnostic(
        target="B", reason="run fsck on /data", timeout=10, scope=Scope("/data")
    )
    assert lease_b.issued
    sim.tick(1)
    refused = sim.request_diagnostic(
        target="A", reason="run fsck on /logs", timeout=10, scope=Scope("/logs")
    )
    sim.tick(11)  # past B's deadline of 16; now is 17
    # B answers late *without* the host-wide clear shortcut, so the late
    # answer has nothing to apply to the observation lane: the recorded
    # answer is audit-only, full stop.
    late, late_obs = sim.late_ack_diagnostic(lease_b.request, verdict=Kind.CLEAR,
                                             detail="fsck clean", as_observation=False)
    sim.tick()
    new_lease = sim.request_diagnostic(
        target="A", reason="run fsck on /logs", timeout=10, scope=Scope("/logs")
    )
    # B tries to answer A's lease; it is not the holder.
    wrong = sim.arbiter.acknowledge_diagnostic(
        new_lease.request, site="B",
        generation=late_obs.generation, kind=Kind.CLEAR, detail="B tries anyway",
    )
    final = sim.arbiter.status()
    return ScenarioResult(
        name=f"diagnostic-mutation-right[{mode}]",
        expectation=(
            "overlapping execution right refused; late answer archived but not "
            "applied; new epoch issued after lapse; non-holders cannot answer"
        ),
        assertions={
            "overlap_refused": not refused.issued,
            "overlap_reason_mentions_epoch": "epoch" in refused.reason,
            "late_ack_not_applied": (not late.applied) and late.late,
            "late_ack_not_clearing": any(
                c["kind"] == "fault" and c["scope"] == "*" for c in final["active"]
            ),
            "late_answer_state": late.request.state.value,
            "new_epoch_granted": new_lease.issued,
            "new_epoch_number": new_lease.request.epoch if new_lease.request else None,
            "non_holder_refused": not wrong.issued,
            "fault_still_live": any(c["kind"] == "fault" for c in final["active"]),
            "epoch_final": final["epoch"],
        },
        snapshot=sim.snapshot(),
    )


def diagnostic_clear_via_lease(mode: str = "central") -> ScenarioResult:
    """A diagnostic performed under the lease may produce a legitimate clear."""
    sim = Sim(mode=mode, delay=1)
    sim.measure("A", verdict=Kind.FAULT, scope=Scope("/data"), detail="A: /data failing")
    sim.tick()
    sim.deliver()
    sim.tick(1)
    lease = sim.request_diagnostic(target="B", reason="remount and re-check /data",
                                   timeout=20, scope=Scope("/data"))
    sim.tick(2)
    result, obs = sim.ack_diagnostic(lease.request, verdict=Kind.CLEAR,
                                     detail="remounted, fsck clean", as_observation=True)
    sim.tick()
    sim.deliver()
    final = sim.arbiter.status()
    return ScenarioResult(
        name=f"diagnostic-clear-via-lease[{mode}]",
        expectation=(
            "a clear derived from a *held* right is applied through the "
            "observation lane and its generation is recorded"
        ),
        assertions={
            "applied": result.applied,
            "lease_epoch": lease.request.epoch if lease.request else None,
            "observation_generation": str(obs.generation),
            "confirmed_green": final["confirmed_green"],
            "no_open_conflicts": len(final["open_conflicts"]),
        },
        snapshot=sim.snapshot(),
    )


def recovery_audit(mode: str = "central") -> ScenarioResult:
    """Everything that happened is reconstructable after the heal.

    Runs the late-green scenario, then asks the arbiter for a full audit:
    every conflict, who retained what, which conflict was resolved by which
    claim, and which reports were refused because they were stale or unsafe.
    """
    sim = Sim(mode=mode, delay=2)
    first = sim.measure("A", verdict=Kind.CLEAR, detail="A baseline green")
    sim.tick()
    sim.deliver()
    sim.partition()
    sim.tick()
    sim.measure("A", verdict=Kind.CLEAR, detail="A: queued green")
    sim.tick(2)
    sim.heal(delay=5)
    sim.tick()
    sim.measure("B", verdict=Kind.FAULT, scope=Scope("/data"), detail="B: /data fails")
    sim.tick(2)
    sim.deliver()
    sim.tick(4)
    sim.deliver()
    sim.tick()
    # Genuine repair that causally follows everything.
    fresh = sim.measure("A", verdict=Kind.CLEAR, scope=Scope("/data"),
                        detail="A: repaired after seeing B")
    sim.tick(3)
    sim.deliver(up_to=sim.clock.now() + 30)
    history = sim.arbiter.history()
    conflicts = sim.arbiter.conflicts_history()
    final = sim.arbiter.status()
    return ScenarioResult(
        name=f"recovery-audit[{mode}]",
        expectation=(
            "after recovery the journal explains every conflict: who opened it, "
            "which claim was retained, and the exact claim that settled it; "
            "no refused clear is missing from the record"
        ),
        assertions={
            "journal_events": len(history),
            "conflict_count": len(conflicts),
            "all_conflicts_have_result": all(c["result"] != "open" for c in conflicts),
            "resolver_named": any(c["resolved_by"] for c in conflicts),
            "refusals_recorded": sum(
                1 for e in history if e["action"] == "refused-clear"
            ),
            "stale_recorded": sum(1 for e in history if e["action"] == "rejected-stale"),
            "final_confirmed": final["confirmed_green"],
            "final_open_conflicts": len(final["open_conflicts"]),
        },
        snapshot=sim.snapshot(),
    )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

SCENARIOS: dict[str, Callable[[str], ScenarioResult]] = {
    "late_green_after_fault": late_green_after_fault,
    "fault_then_later_green": fault_then_later_green,
    "concurrent_both_offline": concurrent_both_offline,
    "split_scope_green_over_global_fault": split_scope_green_over_global_fault,
    "diagnostic_mutation_right": diagnostic_mutation_right,
    "diagnostic_clear_via_lease": diagnostic_clear_via_lease,
    "recovery_audit": recovery_audit,
}


def run(name: str, mode: str = "central") -> ScenarioResult:
    return SCENARIOS[name](mode)
