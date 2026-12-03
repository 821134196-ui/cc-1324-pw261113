"""``python3 -m arbiter`` — print the scenario verdicts and the mid-split view.

This is a thin convenience wrapper around :mod:`experiments.compare`; the
measured record itself is written by that module.
"""

from __future__ import annotations

import json
import sys

from .scenarios import SCENARIOS, run
from .sim import Sim
from .models import Kind, Scope


def _mid_split(mode: str) -> dict:
    sim = Sim(mode=mode, delay=2)
    sim.partition()
    sim.tick()
    sim.measure("A", verdict=Kind.CLEAR, detail="A: local green")
    sim.tick()
    sim.measure("B", verdict=Kind.FAULT, scope=Scope("/data"), detail="B: fault")
    return sim.snapshot()


def main() -> int:
    print("== scenarios ==")
    for name in SCENARIOS:
        r = run(name, "central")
        print(f"{name}:")
        print(f"  expectation: {r.expectation}")
        for key, value in r.assertions.items():
            print(f"  {key}: {value}")
    print()
    print("== mid-split local views ==")
    for mode in ("central", "independent"):
        snap = _mid_split(mode)
        print(f"[{mode}]")
        for sid, state in snap["sites"].items():
            print(f"  {sid}: {json.dumps(state, sort_keys=True)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
