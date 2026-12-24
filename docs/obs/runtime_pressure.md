# Native scheduler pressure and drain

> This page uses Kova names. Headers predating the rename use `keel_ws_sched_pressure` for `kova_ws_sched_pressure` and the same prefix change for other functions and constants.

The native APIs are declared in [rt_coro.h](../../runtime/abi/include/kova/runtime/rt_coro.h).
Keep the scheduler alive throughout sampling. Serialize destruction with external
API calls, including readers and waiters.

## Admission and dispatch

For work-stealing, local and OS-thread schedulers, a positive `max_tasks` limits
normal tasks. Zero now selects `KOVA_SCHED_DEFAULT_MAX_TASKS` (65,536). Parked
tasks and outstanding spawn permits retain their slots. A full normal lane
returns `KOVA_SPAWN_OVERLOADED`. Each scheduler has one additional slot per
cleanup class for cancellation propagation, I/O drain and resource release.

Work-stealing workers check the shared cleanup FIFO before the handoff slot,
home queue, local deque and injection queue. A ready cleanup continuation
returns to the same priority FIFO. A busy reserve class or closed scheduler
uses the existing synchronous cleanup fallback. Priority applies at dispatch
boundaries. A running task must return, suspend or yield to release its worker.

Native work-stealing and local tasks get a fresh budget on dispatch. The
128th charged operation yields before acquiring the operation's locks.
MPMC channel operations, select, normal spawn attempts (including permits),
socket transfers, reactor waits, file submission and await, and offload share
the budget. Pure computation has no added suspension points.

## Sampling for autoscaling

Pass a 64-byte-aligned `RuntimePressureVector` to `kova_ws_sched_pressure`.
A stack variable of this type has the required alignment. Sampling reads each
worker shard once. Tasks can change phase between shard reads.

| Field | Interpretation |
| --- | --- |
| `active_tasks` | Outstanding tasks including prepared permits and cleanup tasks |
| `runqueue_depth` | Ready tasks awaiting dispatch, including direct handoffs and cleanup |
| `runnable_ppm` | (Ready + executing) / active in parts per million, zero when idle |
| `steals`, `parks` | Cumulative successful steals and worker idle waits |
| `io_waiters` | Tasks parked on descriptor readiness, file completion or offload |
| `channel_waiters` | Parked MPMC operations and selects with a channel arm, counted once per task |
| `cleanup_in_use` | Occupied reserve slots, including inline work holding a slot |
| `overload_rejections` | Cumulative normal submissions rejected with overload |

Compare counter deltas over the same scheduler lifetime. A sustained ready
backlog with a high runnable fraction indicates CPU demand. A large active
count with an empty queue and many I/O waiters points to downstream delay.
Timer-only sleeps, locks and unpublished permits can also lower the runnable
fraction. Use the vector alongside CPU utilization when configuring an HPA.

## Draining

1. Call `kova_ws_sched_begin_drain` to close admission permanently. Repeated
   calls are safe. New spawns return `KOVA_SPAWN_SHUTTING_DOWN`. Resolve every
   previously prepared permit by committing or aborting it.
2. Call `kova_ws_sched_why_not_quiescent` with a caller-owned ID buffer. It
   copies up to the supplied capacity in active task IDs. The returned
   `active_tasks` is the full count even if the buffer was too small. Pass
   `NULL, 0` for just the state and counts.
3. Wait with `kova_ws_sched_wait_idle`. A timeout leaves the scheduler draining.
   The state becomes `KOVA_SCHED_QUIESCENT` once active tasks and in-flight
   wake publications both reach zero. An open idle scheduler remains
   `KOVA_SCHED_RUNNING`.
4. Stop external readers before calling `kova_ws_sched_destroy`.

The local equivalents use the `kova_local_sched_` prefix. The owner must
drive the local queue with `wait_idle` or `destroy`.
