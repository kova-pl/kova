# KOV-2114 · Task slot ownership

[Ordinary package](../../tests/fixtures/kov2114/jobs/jobs.kova) ·
[Runtime verifier](../../tests/cli/test_kov2114_manager.py) ·
[Close witness](kov1908-dual-manager.md)

The single producer allocates a generation only when the previous slot is
free. It refuses wraparound. Three distinct one-unit pools back admission,
occupancy and the external access window. The unique Entry owns the latter
two claims and the captured Payload. No manager rules, custom compiler
annotations, public bind operation or raw user storage access are needed.
A wake validates a token against the current occupied epoch. It never owns
an Entry or schedules a second invocation.

## Explicit reservation

| Transition | Business permit | Task slot | Capture | External lease |
|---|---|---|---|---|
| Before try_spawn_permit | submitter | debited once | caller Entry | Entry |
| Closed queue rejects | held through rollback | returned last by caller | still readable, caller drops | released after payload |
| Reserved | held | same debit | caller until spawn_with_permit | same Entry |
| Commit on local queue | returned at submit exit | queued Entry | runtime owns run or discard | queued Entry |
| Scope canceled before dispatch | held through synchronous scope join in this fixture | released after discard | zero starts, typed owner drops | released after payload |
| Run | already returned | retained through exit | one invocation then destruction | retained through last access |

Reservation rejection and synchronous scoped cancellation both return the
slot before releasing the business permit. After reentrant close, scoped
submission fails before allocating an epoch or acquiring any claims.

A successful reservation alone moves no capture. Dropping an unresolved
SpawnPermit aborts scheduler capacity. Resolve before joining. The previous
spawn_with_permit stub trapped even for tests/fixtures/m7/permit_drop.kova.
The hook now stores an erased send @no_suspend once callable. Payload labels
the reservation and does not validate capture layout. The native ABI requires
a non-suspending callback. Only LimitMgr's native discard uses the NativeTask
header. The explicit permit uses ordinary typed destruction.

## Direct spawn

| Transition | Business permit | Task slot | Capture | External lease |
|---|---|---|---|---|
| Call | submitter | debited once | moved at call | follows Entry |
| Error | released on return from publish | released by cleanup | staging cleanup destroys once before caller sees Err | after payload, before slot |
| Accepted | returned at submit exit | held until Entry drop | scheduler owns environment | held |
| Callback requests close | already free | busy, reuse denied | access valid until callback exits | early reacquisition fails |
| Drain and late wake | free | free or newer generation | retired generation inaccessible | free |

No automatic value return follows direct failure. A rejected handoff leaves
one reclaimer. It cannot retain a borrowed slice into the departing stackless
frame. The separate running-cancel probe blocks on a channel after signaling
entry. TaskScope cancellation drops the live owner before join returns.
Close inside the callback only stops admission. Waiting for its own exit here
would recreate the KOV-1908 self-deadlock.

## Limiter notification (#338)

The test instruments a temporary std copy at actual inflight mutations and
the done callback. It cancels the marked submitter between prepare and commit
using the KOV-2112 technique. No trace is supplied as input. A full inner
queue makes limit_spawn_prepare roll back its debit with no notification,
before staging cleanup. On success, both invocation and unstarted discard
destroy the payload before done returns the slot. This is a separate queue
experiment. Charging an additional slot on publication would double debit.

Counterexamples exercised by the checker include a second debit, missing
lease return, access after destroy, stale access during reuse, canceled start,
early release and missing notification. Compiler negatives cover reuse on
Err, expiring frame capture, private handles, missing bind, raw forwarding,
outer unsafe scope, suspension and forged callable permissions.

## Reproduce from the worktree root

With the native runtime and LLVM environment used by the shared verifier,
run the following commands. The script names its output option --tmp.

```sh
../kova-verify.sh --tmp /tmp/kov2114 --build --check --std-units --guards --base d2e269fb3 --archive-index
KOVA_BIN=/tmp/kov2114/kova /usr/bin/python3 -B -m unittest -v tests.cli.test_kov2114_manager tests.cli.test_kov2113_callable_erasure tests.cli.test_kova_dual_manager_witness
ctest --test-dir build --output-on-failure -R '^kova_kov2114_manager_'
```

## Human review

- [ ] Confirm native permit storage alignment, exclusive run/discard selection,
      one header free and notification lifetime on the target runtime.
- [ ] Check real synchronization and scheduler progress before extending the
      single-producer local queue to concurrent submission or remote wakeups.
- [ ] Check actual external completion and allocator lifetime. The pool stands
      in for an external provider. Join precedes pool destruction.
- [ ] Audit concrete unsafe adapters and cleanup under abnormal termination.
      These finite runs cover cooperative cancellation and normal destruction.
