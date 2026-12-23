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
