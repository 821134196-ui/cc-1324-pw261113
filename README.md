# arbiter — two-site inspection arbitration

Two inspection sites watch the same host. The failure this package addresses:

> A short partition breaks the link. One site finds a real fault. The other
> site has been generating "all green" the whole time; those reports finally
> arrive *after* the fault — and a naive last-write-wins merge clears it.

`arbiter` treats that as an ordering problem, not a consensus problem. It
separates two things that are routinely conflated:

| Lane | What it tracks | Ordering key | Who may change it |
|------|----------------|--------------|-------------------|
| **A. observation generation** | What a site *measured* | vector clock (`arbiter.clock`) | any site, via reports |
| **B. diagnostic execution right** | Who may *mutate* the host | monotonic lease epoch (`arbiter.lease`) | only the arbiter |

The separation exists because a diagnostic run (fsck, remount, restart) changes
host state. Evidence must never authorize that on its own, and a late
diagnostic answer must never retroactively rewrite what the host says.

## The rules

**Observation lane.** Precedence is causal, never arrival-based.

- A clear can only remove a live fault if its vector clock **strictly follows**
  that fault. A green that never saw the fault is `CONCURRENT` and is **refused**
  (`Outcome.UNSAFE`), even if it arrived later.
- Scope decides *which* claims contradict each other. `*` (host-wide) covers
  every path; `/data` covers `/data/mnt` but not `/database`. A path-scoped
  fault contradicts a host-wide green — the fault stays live.
- A causally later, region-covering repair *does* clear the fault. The engine
  is not blanket-refusing clears, only clears that could not have seen the fault.
- Genuine divergence opens an explicit `ConflictRecord` with both sides, the
  region, and the side kept live. It closes only when a later claim causally
  follows **both** sides and supersedes the retained one. Each refused clear is
  journalled, so "who tried to clear what, and why it failed" survives recovery.

**Diagnostic lane.** Execution authority is sequential.

- One outstanding lease at a time; a second request is refused without burning
  an epoch.
- Epochs strictly increase and are never reused. A lapsed lease is expired
  before a new one is granted.
- Answers are applied only from the epoch that currently holds the lease, and
  only from the designated holder. Late/superseded answers are recorded as
  audit-only (`late=True`) and change nothing.
- An answer produced under a held lease can be routed through the *observation*
  lane (`as_observation=True`), where it is still subject to the causal check.

## Layout

```
arbiter/
  clock.py     vector clocks + causal relation
  models.py    Observation, Incident, Scope (containment), Diagnostic
  core.py      Arbiter: observation decisions + lease issue/ack/revoke + journal
  lease.py     standalone epoch/deadline helpers (edge-side validation)
  site.py      Site (central vs independent retention), ClockSource
  network.py   deterministic partition / delayed-delivery transport
  sim.py       Sim driver: clock, sites, network, arbiter
  scenarios.py delayed-receipt fixtures with explicit expected outcomes
experiments/
  compare.py   runs everything, writes results.json, prints the comparison
tests/         unittest suite (no third-party dependencies)
```

## Run it

```bash
python3 -m unittest discover -s tests -v      # 54 tests
PYTHONPATH=. python3 -m experiments.compare   # writes experiments/results.json
```

`experiments/results.json` is the measured record: mid-split local state for
each retention model, every scenario's assertions, and final arbitration state.
All time comes from an injected clock, so two runs are byte-identical.

## Retention models compared

Both models delegate the *decision* to the same `Arbiter`, so their verdicts
agree by construction. The comparison is about what a disconnected site can
honestly say about itself:

- **central** — no local truth. Every undelivered measurement is listed as
  unconfirmed with a receipt boundary; the site can never name the conflict
  because it never saw the other side.
- **independent** — an append-only ledger with per-entry confirmed/unconfirmed
  status, a provisional maximal local observation (explicitly not authoritative),
  and an `unconfirmed_boundary` naming exactly when outside confirmation stopped.

Neither model resolves the split alone; the result shows the *shape* of each
model's uncertainty rather than declaring a winner.

## Deliberate non-goals

- Not a consensus protocol. There is one arbiter; sites do not vote.
- Not a "majority green" heuristic. Absence of news is never confirmation.
- No wall clock, no sleeps, no threads: replay is the point.
- No persistence. The journal is in-memory and meant to be shipped to durable
  storage by the caller; the shape is already audit-shaped.
