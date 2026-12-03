"""Measured comparison between centralized arbitration and independent retention.

Run:  python3 -m experiments.compare

Produces ``experiments/results.json`` (the full, replayable measured record) and
prints a short operator-facing summary.  Nothing here reads the wall clock; two
runs are byte-identical, which is what makes the numbers auditable.
"""

from __future__ import annotations

import json
import pathlib

from arbiter.models import Kind, Scope
from arbiter.scenarios import SCENARIOS, run
from arbiter.sim import Sim


# ---------------------------------------------------------------------------
# A single mid-partition snapshot, in both models
# ---------------------------------------------------------------------------


def mid_split(models: tuple[str, ...] = ("central", "independent")) -> dict:
    """Freeze the split with one green already refused-side and a fault unseen.

    Both models take the same actions.  We capture the site's own local view
    *before* the heal, which is where the two retention models actually differ.
    """
    out: dict[str, dict] = {}
    for mode in models:
        sim = Sim(mode=mode, delay=2)
        sim.measure("A", verdict=Kind.CLEAR, detail="A: baseline green")
        sim.tick()
        sim.deliver()
        sim.partition()
        sim.tick()
        # A keeps observing green; its reports are now held.
        stale = sim.measure("A", verdict=Kind.CLEAR, detail="A: queued green")
        sim.tick(2)
        # B finds a fault while isolated; its report is held too.
        fault = sim.measure("B", verdict=Kind.FAULT, scope=Scope("/data"),
                            detail="B: /data fault")
        sim.tick(2)
        snapshot_at = sim.clock.now()
        out[mode] = {
            "at": snapshot_at,
            "sites": {sid: s.local_state(snapshot_at) for sid, s in sim.sites.items()},
            "arbiter": sim.arbiter.status(),
            "held": sim.network.held(),
            "sites_must_defer_to_arbiter": True,
            "observations": {
                "stale_green": stale.signature(),
                "fault": fault.signature(),
                "relation": stale.generation.compare(fault.generation).value,
            },
        }
    return out


# ---------------------------------------------------------------------------
# Whole-scenario comparison
# ---------------------------------------------------------------------------


def compare_scenarios() -> dict[str, dict]:
    result: dict[str, dict] = {}
    for name in SCENARIOS:
        result[name] = {}
        for mode in ("central", "independent"):
            scenario = run(name, mode)
            result[name][mode] = {
                "expectation": scenario.expectation,
                "assertions": scenario.assertions,
                "final": {
                    "confirmed_green": scenario.snapshot["arbiter"]["confirmed_green"],
                    "active": [_signature(c) for c in scenario.snapshot["arbiter"]["active"]],
                    "open_conflicts": len(scenario.snapshot["arbiter"]["open_conflicts"]),
                }, 
            }
    return result


def _signature(incident: dict) -> str:
    """Compact, stable identifier for an active claim, in the model's own terms."""
    return (
        f"{incident['origin']}@{incident['generation']}:"
        f"{incident['kind']}[{incident['scope']}]"
    )


def measure() -> dict:
    """The full measured record that gets written to disk."""
    return {
        "generated_by": "experiments.compare",
        "deterministic": True,
        "mid_split": mid_split(),
        "scenarios": compare_scenarios(),
        "notes": {
            "arbitration": (
                "Both retention models delegate the decision to the same Arbiter, "
                "so their conflict verdicts agree by construction. The comparison "
                "is therefore about what each site can say alone, not about which "
                "model wins a vote."
            ),
            "central": (
                "No local truth. During the split every undelivered measurement is "
                "listed as unconfirmed with an explicit receipt boundary, and the "
                "site can never name the conflict because it never saw the other side."
            ),
            "independent": (
                "Own append-only ledger with per-entry confirmed/unconfirmed status "
                "and a provisional (never authoritative) maximal local observation. "
                "It can prove what it measured and exactly when confirmation stopped, "
                "but it still cannot name the other side's claim while cut off."
            ),
        },
    }


def main() -> None:
    record = measure()
    here = pathlib.Path(__file__).resolve().parent
    out = here / "results.json"
    out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    print(f"wrote {out}")
    print()
    print("== mid-split, each model's honest local view ==")
    for mode, data in record["mid_split"].items():
        print(f"\n[{mode}] at t={data['at']}")
        for sid, site in data["sites"].items():
            boundary = site.get("unconfirmed_boundary")
            provisional = site.get("provisional")
            print(
                f"  site {sid}: provisional="
                f"{provisional['verdict'] + '@' + provisional['generation'] if provisional else '-'}"
                f"  unconfirmed_boundary={boundary['earliest_unconfirmed'] if boundary else '-'}"
                f"..{boundary['latest_unconfirmed'] if boundary else '-'}"
                f" ({boundary['count'] if boundary else 0} entries)"
                if mode == "independent" else
                f"  site {sid}: no local truth; "
                f"unconfirmed={len(site.get('unconfirmed', []))}"
            )
        obs = data["observations"]
        print(f"  clock relation stale-green vs fault: {obs['relation']}")
    print("\n== scenario verdicts (identical across models by design) ==")
    names = list(SCENARIOS)
    for name in names:
        c = record["scenarios"][name]["central"]["final"]
        print(f"  {name:<42} green={str(c['confirmed_green']):<5} "
              f"open_conflicts={c['open_conflicts']}")


if __name__ == "__main__":
    main()
