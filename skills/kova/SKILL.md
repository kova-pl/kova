# Kova standard library skill

This page is a compact reference for Kova v0.5.0+ agents. API entries in the
Core APIs section are checked against `std/**/*.kova` by
`scripts/check_skill_drift.py`.

## Packages and imports

Use package-qualified imports with braces when naming symbols.

```kova
import std.time.{Duration, Deadline}
import std.task.{TaskMgr, TaskScope}
import std.sync.{Channel, ByteBoundedChannel}
import std.err.{AnyError}
import std.testing.{TestDomain, ManualClock}
import std.testing.sim.{SimUniverse}
import std.mem.{ScopeArena}
import std.collections.{Vec}
import std.text.{trim}
```

`String` is the language string type and is provided by `std.text`. `Deadline`
is provided by `std.time`. `std.task.deadline()` is a separate function that
returns `Option[i64]`.

## Core APIs

Each line below is a checked positive API entry.

- `std.time.Duration.new(nanos: i64) -> Duration`
- `std.time.Duration.from_millis(millis: i64) -> Duration`
- `std.time.Duration.from_ms(millis: i64) -> Duration`
- `std.time.Duration.as_millis(self) -> i64`
- `std.time.Deadline.at_ns(ticks: i64) -> Deadline`
- `std.task.TaskMgr.new(workers: i64) -> TaskMgr`
- `std.task.TaskMgr.join_until(self, limit: Deadline) -> Result[void, TaskErr]`
- `std.task.TaskScope.new(mgr: TaskMgr, limit: Deadline) -> TaskScope`
- `std.task.TaskScope.cancel(self) -> void`
- `std.task.TaskScope.join(self) -> Result[void, SpawnErr]`
- `std.sync.Channel.new(capacity: i64) -> Channel[T]`
- `std.sync.Channel.send(self, value: T) -> Result[void, SyncErr]`
- `std.sync.Channel.recv(self) -> Result[T, SyncErr]`
- `std.sync.Channel.try_recv(self) -> Option[T]`
- `std.sync.Channel.destroy(self) -> void`
- `std.sync.ByteBoundedChannel.new(byte_limit: i64) -> ByteBoundedChannel[T]`
- `std.err.AnyError.new(message: String) -> AnyError`
- `std.err.AnyError.msg(message: String) -> AnyError`
- `std.err.AnyError.context(move self, message: String) -> AnyError`
- `std.collections.Vec.new() -> Vec[T]`
- `std.collections.Vec.with_capacity(capacity: i64) -> Vec[T]`
- `std.collections.Vec.len(self) -> i64`
- `std.collections.Vec.push(mut self, move value: T) -> void`
- `std.text.byte_len(s: String) -> i64`
- `std.text.trim(s: String) -> String`
- `std.mem.ScopeArena.new(name: String, budget: ByteSize) -> Result[ScopeArena, ArenaErr]`
- `std.testing.TestDomain.new(seed: u64) -> TestDomain`
- `std.testing.TestDomain.clock(self) -> ManualClock`
- `std.testing.ManualClock.new(start_ns: i64) -> ManualClock`
- `std.testing.ManualClock.now_ns(self) -> i64`
- `std.testing.ManualClock.advance(self, delta: Duration) -> i64`
- `std.testing.sim.SimUniverse.new(seed: u64, max_drift: Duration) -> SimUniverse`
- `std.testing.sim.SimUniverse.next_u64(self) -> u64`

## Ownership and control flow

PR-D1 marks `TaskScope`, `TestDomain`, `ManualClock`, `SimUniverse`, and
`AnyError` with `@unique` and supplies `impl Drop`. Let automatic cleanup run
for those handles. `Channel[T]` and `ByteBoundedChannel[T]` are shared handles
for `select` and tasks, so they are not `Drop` types. `Channel.close` and
`ByteBoundedChannel.close` only close the channel by performing its state
transition. Owner resource cleanup requires `destroy(move self)`, for example
`defer ch.destroy()`.

Use `with (mem: arena) { ... }` for an arena-backed memory scope. Use `select`
for channel readiness. Use `match` for enum and `Result` branches. Propagate a
`Result` with Kova's `?` operator. These are Kova forms and preserve ownership
checking.

## Write vs Not

| Write | Not |
| --- | --- |
| `Duration.from_millis(...)` for a millisecond constructor | `Duration.from_milliseconds(...)` |
| `Duration.from_ms(...)` when the short alias is intentional | `Duration.from_msec(...)` |
| `Deadline` from `std.time` | `Deadline` from `std.task` |
| `impl Drop` automatic cleanup for `@unique` RAII handles | `defer x.destroy()` as a substitute for automatic RAII cleanup |
| `Channel[T]` and `ByteBoundedChannel[T]` owner cleanup with `destroy(move self)` such as `defer ch.destroy()` | Using `close(move self)` as owner cleanup, since it only signals a state transition and does not free channel resources |
| `AnyError` automatic `Drop` cleanup | `defer err.drop()` |
| `with (mem: arena) { ... }` | Rust-style `with_capacity` as a memory scope |
| `select` for channel readiness | Go-only channel syntax copied into Kova |
| `match` and `Result` `?` propagation | Rust or Go syntax that changes Kova ownership rules |
