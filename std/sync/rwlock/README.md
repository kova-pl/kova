# Fair upgradable RwLock

`std.sync.rwlock` provides a FIFO reader/writer lock with one optional
upgradable-read reservation. It is intended for Kovar services that need
writer progress without giving up concurrent readers.

```keel
import std.sync.rwlock.{RwLock}

let lock = RwLock[i64].create(0)
let writer = try lock.write()
using let guard = move writer
guard.set(42)
```

## Admission and fairness

`read`, `write`, and `upgradable_read` enqueue when the lock is unavailable.
The queue is FIFO. Once a writer is queued, later readers do not barge ahead of
it; a writer may only wait for readers that were admitted before it. Releasing
a writer wakes consecutive queued readers until the next queued writer, so a
continuous reader stream cannot starve writers.

`try_read`, `try_write`, and `try_upgradable_read` never park. They fail when
the requested mode conflicts with an active holder or a queued exclusive
writer.

## Upgradable reads

At most one `UpgradableReadGuard` exists at a time. It may coexist with
ordinary readers. `upgrade` waits for those existing readers to drain, blocks
new readers while the upgrade is pending, and then returns an exclusive
`WriteGuard`. This ordering also prevents a queued writer and an active
upgrader from deadlocking each other.

`try_upgrade` makes one nonblocking attempt and consumes the upgradable guard.
If the state gate is busy, it returns `None` and the gate owner releases the
reservation before handing off the gate. A failed attempt that acquires the gate
releases the reservation directly. `downgrade` atomically turns the reservation
into an ordinary reader, and `WriteGuard.downgrade` atomically turns exclusive
access into shared access.

## Linear guards

`ReadGuard`, `WriteGuard`, and `UpgradableReadGuard` are `@unique`. They cannot
be copied; transfer them with `move`. Release each guard exactly once with
`destroy`/`release`, or bind it with `using` for lexical cleanup:

```keel
{
    using let guard = try lock.read()
    assert_eq(guard.get(), 42)
}
```

## Cancellation, timeout, and poisoning

Blocking acquisition methods return `Result[Guard, RwLockErr]`.
`*_until(deadline_ns)` takes an absolute monotonic deadline. Zero adds no explicit
deadline. All blocking acquisitions, including immediate grants and upgrades,
honor the task's effective cancellation and deadline. Cancellation, timeout,
and poisoning detach a parked waiter and leave no admission or queue entry
behind. A waiter interrupted before it can accept a grant releases that grant
before returning the error. A completion wait setup failure returns
`RwLockErr.Other` and leaves the lock usable.

`poison` marks the lock sticky-poisoned, wakes every parked acquisition and
pending upgrade with `RwLockErr.Poisoned`, and leaves existing guards to release
themselves normally. `WriteGuard.poison` combines poisoning with release.

`RwLock` values copy the shared handle. Call `destroy` once, after all guards,
waiters, and other copies are gone. The protected value is copied on `get`, as
with `std.sync.Mutex`; values that own external resources should expose their
own explicit release path.
