# Deterministic native tests

Call `with_deterministic(seed, body)` to start each run with an empty
`MemFs` and a `ManualClock` at zero. The callback owns the filesystem
and borrows the clock from a fresh `TestDomain`. Close the filesystem
and fire or cancel pending timers before returning. The helper runs the
callback inside a `with (mem: scratch)` scope with a 1 MiB arena and
checks the domain audit on return.

```kova
import std.fs.mem.{MemFs}
import std.testing.{ManualClock, with_deterministic}
import std.time.{Duration}

fn tick(move files: MemFs, clock: ManualClock) -> void {
    defer files.close()
    assert(clock.now_ns() == 0)
    assert(clock.schedule_timer(Duration.from_ns(5)).is_some())
    assert(clock.advance(Duration.from_ns(5)) == 1)
}

@test("start with fresh time")
fn fresh() -> void { with_deterministic(17, tick) }

@test("arithmetic stays on the stack")
@budget(max_heap_allocs: 0)
fn arithmetic() -> void { assert(2 + 2 == 4) }
```

On macOS and Linux the test harness compares the test thread's native
`malloc`, `calloc`, and `realloc` call counts before and after a budgeted
test. Freeing memory still leaves the call in the count. Allocations on
other threads fall outside this budget. Keep setup that allocates, such
as creating the domain, outside a zero-allocation test.

## Replay a failure

When `check_property` or `ScheduleShrinker.shrink` returns a counterexample,
it prints a trace hash and a replay token to stderr. The test still decides
whether to fail on that result. Copy the entire `--replay` argument into the
test command, including any trailing dot.

```sh
kova test example_test.kova --replay prop-v1:99:0:99.100,0.
kova test example_test.kova --replay sim-v1:71:902:12,7,0,165
```

- Give each property a distinct seed within the suite. The matching check
  replays the minimized `PropReplay` once and verifies every choice bound
  and the tape length. Each case can record up to 16,384 choices. For tapes
  larger than the host's command-line limit, use `PropReplay.parse` with
  the serialized tape and call `replay_property` directly.
- Give each schedule a distinct invariant and failure-site pair. The
  shrinker rebuilds the recorded decisions, including payload bytes, and
  verifies that the callback reproduces both failure IDs. The trace hash
  comes from the minimized decision log.

Other tests still run. Look for `[replay]` to confirm the token matched.
An unmatched token fails the command. With `--json`, read `data.stderr`.

## Inspect static proofs

Pass `--prove-stats` to `check`, `build`, `run`, or `test` to see a line
such as `prove-stats: traps_eliminated=2 bounds=1 overflow=1` on stderr.
Counts come from the entry package's PIR, including on cache hits.
Each proven check counts once regardless of loop iterations.

## Predicate-preserving shrinking and replay envelopes (`std.testing.sim`)

Use `std.testing.sim.contract_bridge` and `std.testing.sim.replay` together with
`std.testing.sim.scoped.SimWorld` to minimize failing schedules or input
sequences while preserving exact failing-predicate identity and honestly
reporting replay boundaries.

### Predicate-preserving shrinking

- `PredicateIdentity` identifies a contract, assertion, or invariant failure by
  `(kind, invariant_id, fail_site, label, fingerprint)`.
- `shrink_verified_schedule` (for `DecisionLog` / `ScheduleShrinker`) and
  `shrink_input_sequence` (for `[]ReplayInput`) perform three mandatory checks:
  1. **Pre-shrink baseline verification**: rejects logs/inputs that pass
     (`BaselinePassed`), abort illegally (`BaselineIllegal`), or fail a
     different predicate (`BaselinePredicateMismatch`).
  2. **First-failure latching during shrinking**: every candidate that passes or
     hits a different predicate/kind/label first is rejected and counted
     (`rejected_different_predicate`, `rejected_passing_candidates`). A later
     matching failure cannot overwrite an earlier spurious failure.
  3. **Post-shrink verification**: independently replays the minimized result
     and confirms pre-shrink vs post-shrink predicate identity equality.

### Replay envelope metadata & uncontrolled-input honesty

`ReplayEnvelope` (`schema = "kova.sim.replay_envelope.v1"`) records:

- `seed`, `platform` (`os`, `arch`, `target`), and capability binding flags
  (`clock_managed`, `rng_managed`, `obs_managed`),
- `virtual_clock_trace`, `schedule_trace` (steps, transcript hash, `SimWorld`
  hash, `sim-v1:...` replay token), and `input_sequence`,
- `predicate` (pre/post shrink verification and rejected spurious-shrink counts),
- `uncontrolled_inputs` (explicit inventory of unmanaged FFI, host wall-clock,
  unbound host monotonic clock, unbound OS RNG, external I/O, thread scheduling,
  or host env/signals) and `replay_limitations`.

Replay fidelity is classified honestly and **never promises full production
deterministic replay** (`full_production_replay_guaranteed` is always `false`):

- `controlled_sim_only`: all tracked capabilities (`clock`, `rng`, `obs`) are
  managed by `SimWorld` and `uncontrolled_inputs` is empty; determinism is
  explicitly scoped to controlled simulation capabilities on the matching target
  platform.
- `partial_with_limitations`: capabilities are partially unbound or non-opaque
  host reads (such as wall-clock time) occurred.
- `unreproducible_external`: unmanaged FFI, unbound host OS RNG, or external I/O
  occurred; exact replay cannot be guaranteed.

### Nested `with(...)` and task/scope cancellation

Inner `with (mem, clock, rng, obs)` scopes (including partial single-capability
overrides) restore the enclosing capability handles on normal return, early
`return`, `?` error propagation, isolated panics, and cancelled child tasks
inside `std.task.scope(...)`.

## Bounded concurrency & cancellation verification (`std.testing.sim.concurrency`)

Use `std.testing.sim.concurrency` (`KOV-1876`, RFC-0037 / RFC-0023) to run
deterministic bounded schedule exploration over two tasks, one shared lock, and
a cancellable await/suspend point across:

- `ReleaseBeforeSuspend` vs `ReleaseAfterSuspend`,
- task migration across suspend points (`YIELD_JITTER`),
- race / lock-order / re-ordering interleavings (`RacyReordered`), and
- cancellation at the await point (`CleanCleanup` vs `LeakyCancel`).

### Separated checks & preserved trace classes

- `check_shared_invariants` inspects only lock-protected shared state invariants
  (conservation, torn reads, lock-order serialization, suspend-barrier lock rule).
- `check_per_task_ownership` inspects only per-task linear ownership and cleanup
  (exclusive lock-guard ownership, exclusive linear resource ownership across
  migration, and zero lock/resource leaks on cancellation).
- `explore_bounded_concurrency` preserves reproducible `sim-v1:...` replay tokens
  and `ReplayEnvelope` JSON traces for all three canonical outcome classes:
  `reordered_race_violation`, `cancellation_resource_leak`, and `clean_completion`,
  and integrates with `shrink_concurrency_counterexample` (`shrink_verified_schedule`).

### Honest bounded-exploration metadata

`BoundedExplorationReport` (`schema = "kova.sim.bounded_concurrency.v1"`) always
reports:

- `exploration_depth` and `max_depth_reached`,
- `fairness_policy` (`round_robin_bounded`, `preemption_bounded`, or
  `depth_bounded_exhaustive`) and `fairness_bound`,
- `unexplored_schedule_count` (broken down by depth bound, fairness bound, and
  schedule budget),
- `is_bounded_exploration = true`, `is_universal_proof = false`, and
  `uses_external_certificates = false`.

Bounded schedule enumeration is **never** reported as an unbounded universal
concurrency proof (general concurrency proof is tracked separately in `KOV-1815`)
and does not consume experimental external certificates by default.
