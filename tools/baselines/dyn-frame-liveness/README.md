# KOV-1901: dyn payload / suspend-frame liveness baseline

Base: `0a3345a8fbda9fc8c197a89c826fc125b3ae75f8`. This is an isolated
observation set, not a completion of the ticket. Per KOV-1901 nothing here
changes production compiler, stdlib or runtime code.

## Known gaps (recorded honestly)

The baseline pins the **observed** behavior and separately asserts that every
gap is declared. It never asserts that the target guarantee holds.

| Case | Expected target | Observed current | Status |
| --- | --- | --- | --- |
| Real cancel, dyn `Action` | `1 drop` (`drop 41`) | `0 drops` (`0 != 1`) | `known_gap` |
| Closure stored in `dyn`, inline vs boxed | env released once | `0 drops` of captured `Ticket` | `known_gap` |
| Partial construction of a `dyn` payload | payload released | `0 drops` on error path | `known_gap` |
| Replacement of an old `dyn` owner | old payload released | `drop ticket 40` never printed | `known_gap` |
| Suspend-frame slot | frame clears its slot | no `kova-frame` event; `keel_sl_stats_spawned() == 0` | `known_gap` |
| `dyn` payload destructor | runs on last use | no destructor output | `known_gap` |
| Boxed environment storage | released once | no release witness | `known_gap` |
| Unknown `dyn`/fnptr `no_alloc` | not promised | not promised | `as_expected` |
| Valid lease retention | reclaim waits for the last lease | waits; old value drops after release | `as_expected` |

Removing the frame-count assert lets the real cancel variant drain (`rc 42`),
yet `drop 41` still never prints and no `kova-frame` event appears. The missing
drop is therefore independent of the `keel_sl_stats_spawned()` trap.

## Fixtures

- `tests/cli/dyn-frame-liveness/dispatch.kova` — static vs `dyn` vs fn-pointer
  inferred effects (KOV-1861). Unknown dispatch infers `may_alloc`; no
  `no_alloc` guarantee is made.
- `tests/cli/dyn-frame-liveness/closure_env_drop.kova` — the same captured
  closure at inline-eligible and boxed-eligible environment sizes, erased into
  `dyn Job`; plus a replacement witness. It separates environment storage from
  callback-body allocation. Neither body allocates; storage bytes are not
  observable because no domain-scoped allocator is in play.
- `tests/cli/dyn-frame-liveness/partial_dyn_construction.kova` — a `dyn`
  payload acquired before a later failing step (`R21` handoff for 281/284).
- `tests/cli/dyn-frame-liveness/rfc0010_lease.kova` — RFC 0010 R3
  responsibility split and a valid-lease retention scenario over
  `std.mem.EpochDomain` (RFC 0060 handoff for 181). It is a lease-credibility
  witness, not a suspend-frame lease.
- `tests/cli/dyn-frame-liveness/provider.kova` — the `@unique Action` provider
  reused by the real cancellation carrier.

The real cancel case reuses the native carrier in
`tests/v051_carriers/cancel.kova` and the dynamic provider pattern from
`tests/cli/test_dyn_once.py`; it exercises a `dyn` object, not a captured
closure. The pending child holds the `dyn` `Action`; on cancellation a `defer`
invokes it. With the requested Windows compiler, local-carrier O0 and O2 print
`cancel requested`, `canceled`, `run 41`, then the frame-count assert traps
(`0 != 1`) with no `drop 41` and no frame-trace witness. The four-worker path
prints the same lines.

## Running

On Windows, set `KOVA_BIN` to the requested win-rel compiler and prepend the
LLVM SDK `bin` directory to `PATH`, then run:

```
python -B -m unittest tests/cli/test_kov1901_dyn_frame_liveness.py
```

Tests run at O0 and O2 with local and four-worker carriers. Results are
compiler/platform specific.
