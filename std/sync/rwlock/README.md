# Fair upgradable RwLock

`std.sync.rwlock` provides a FIFO reader/writer lock with one optional
upgradable-read reservation. It is intended for Keel services that need
writer progress without giving up concurrent readers.

```keel
import std.sync.rwlock.{RwLock}

let lock = RwLock[i64].create(0)
defer lock.destroy()
let writer = try lock.write()
defer writer.destroy()
writer.set(42)
```

## Admission and fairness

Ordinary readers can hold the lock concurrently. An active writer has exclusive
access and blocks both read modes. `read`, `write`, and `upgradable_read` join
the FIFO queue when they cannot be admitted immediately. Once a writer queues,
later readers wait behind it. Releasing a writer admits consecutive compatible
requests at the head of the queue. A continuous stream of new readers cannot
starve a queued writer.

`try_read`, `try_write`, and `try_upgradable_read` never park. They return
`None` if the lock is poisoned or the requested mode conflicts with an active
holder or pending upgrade. A queued writer also prevents either read attempt
from succeeding, and `try_write` requires an empty queue.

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
be copied. Transfer them with `move` and call `destroy` or `release` once.
Use `defer` for cleanup at scope exit.

```keel
{
    let guard = try lock.read()
    defer guard.destroy()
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
waiters, and other copies are gone. The lock owns its payload and drops it
on destruction. Use `with_read` and `with_write` for scoped access, including
to unique values. Both return acquisition errors without calling the callback.
`get` and `update` require copyable values. `set` drops the displaced value,
while `replace` transfers it to the caller.
