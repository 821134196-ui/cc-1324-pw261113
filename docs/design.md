# Arbitration design notes

## The problem, stated precisely

Two sites `A`, `B` inspect one host. Each emits claims `(kind, scope, clock)`
where `kind ∈ {fault, clear}`. A *short* partition means:

1. `A` keeps emitting `clear` while `B` discovers `fault`.
2. When the link returns, `A`'s queued clears arrive **after** `B`'s fault.

The bug in a naive system is using arrival order (or even measurement
timestamp) as precedence. Timestamps are not comparable across hosts unless
synced, and even synced wall clocks do not capture *knowledge*: `A`'s 12:00:05
green did not see `B`'s 12:00:04 fault. Wall-clock order would call the green
newer and clear the fault.

## Why vector clocks and not logical timestamps alone

A logical timestamp (Lamport clock) gives a total order but conflates "I know
this happened" with "I saw it happen". Vector clocks preserve the distinction:

- `A`'s green after seeing `B`'s fault: clock `{A:2, B:1}` — follows the fault.
- `A`'s queued green before seeing it: clock `{A:2}` — concurrent with `B:1`.

The arbiter cares only about that relation. `CONCURRENT` is not a tie to break
by scope or recency; it is a *safety* condition: the claim has no authority over
the other.

## Scope: contradiction, not precedence

Scope (`*`, `/data`, `/data/mnt`, …) answers "do these claims talk about the
same thing". It is a containment lattice:

- `*` contains everything.
- `/data` contains `/data`, `/data/mnt`; not `/database`.
- Overlap is symmetric; contradiction exists wherever scopes overlap and the
  verdicts differ.

Scope **never** overrides causality. A narrow green concurrent with a broad
fault is still refused, because the fault may be current outside the green's
region. Conversely a `*` green that causally follows a `/data` fault is a
legitimate, informed repair: the site walked the host, saw the fault, fixed it,
and re-measured. This is why the engine is not "faults always win":

```
follows fault  -> clear may supersede (subject to _covers)
concurrent     -> clear refused (UNSAFE), fault retained, conflict opened
```

`_covers(claim, rival)` encodes the one asymmetry left: a newer clear only
replaces a fault if its region **contains** the fault's region. A narrower
confirmation leaves the fault live and the conflict open.

## Conflict lifecycle

```
open:       both sides recorded; retained = the side kept live
            (a fault is always the retained side when the other is a clear)
closed:     a later claim follows BOTH sides
            AND _covers() the retained side over its region
```

The `_covers`/retained condition was added after a test showed a narrow repair
closing a host-wide conflict it had not actually resolved. A conflict closing
is a claim that the host state is settled; only a claim at least as broad as
the retained side can make that claim.

Conflicts are deduplicated per (retained side, region). Two stale greens from
the same site landing after one fault produce two *refusals* (each journalled)
but one *conflict record* — they describe the same unresolved divergence.

## Why the mutation lane is separate

Consider the tempting shortcut: "B's fsck finished clean, so apply it as a
green." Two problems:

1. **State change timing.** The fsck started under lease epoch 7. By the time
   it finishes, epoch 7 may have lapsed or been revoked because B lost the
   link. The fsck result reflects a host state that may no longer exist.
2. **Authority.** Another site may now hold the lease and be mid-mutation.
   Applying B's stale answer races the current mutation.

So the lease carry both `epoch` and `deadline`:

- Only `epoch == current.epoch && at <= deadline && site == holder` applies.
- Everything else is journalled `late` and `applied=False`.
- Epochs are per-arbiter monotonic and never reused (a refused overlapping
  request does not increment).

If a site wants its diagnostic result to influence observations, it must set
`as_observation=True`, which routes it through the causal check. Even a
*current* lease cannot force a clear: if the resulting generation does not
follow the live fault, the observation lane refuses it. Two independent
interlocks, on purpose.

## Determinism

`ClockSource` is injected everywhere. `Sim` steps by explicit integers.
`Diagnostic` ids are per-arbiter (not a module-global counter) so repeated
scenario runs are byte-identical — the test suite asserts this.

## What is *not* solved here

- **Persistence / crash recovery.** The journal is in-memory. The record shape
  is audit-shaped on purpose, but shipping it durably is the caller's job.
- **More than two sites.** Vector clocks and the lease generalize to N sites;
  the scenarios only exercise two because the brief does.
- **Byzantine sites.** A site that lies about its clock defeats this. The
  model assumes honest measurement and unreliable transport.
- **Clock skew between sites.** Not modelled; vector clocks are logical, so
  skew only affects the `measured_at` display field, never precedence.
