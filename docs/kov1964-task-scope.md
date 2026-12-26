# TaskScope admission and completion (KOV-1964)

`Scope` is the public task scope (TaskScope). Use `close_and_poll()` when you intend to stop admitting children. The legacy `poll()` has exactly the same effect, even when it returns `false`.

| Operation | `TaskMgr` | `Scope` (TaskScope) |
| --- | --- | --- |
| Inspect without closing | `active()` and `completed()` describe the manager as a whole. | No read-only activity query is exposed. Manager counts cannot isolate one scope. |
| Close admission | `close()` closes the manager. | `close_and_poll()` or `poll()` closes this group and checks its active count under the same lock. Further spawns are rejected. |
| Pending permit | Manager counters are not a scope join result. | An outstanding spawn permit holds activity open. Resolve or drop it before joining; otherwise join can report `SpawnErr.UnresolvedPermit`. |
| Wait | `join_until` can return `TaskErr.Timeout` to the waiter while work remains active. `join` can drive local work. | `join()` closes admission and reports the group outcome. A scope deadline can trigger cancellation and draining, unlike a manager waiter timeout. |

**`true` means zero active entries at the check, not a successful join or proof that a child completed.** An empty canceled scope returns `true` but joins with `SpawnErr.Canceled`. For a local manager, drive queued work with the manager before waiting on the scope.

## Handoff to 185 (KOV-2021)

`std/task/task.kova` routes both spellings through the existing poll binding. In `runtime/sync/task_groups.kova`, `scope_poll` sets `GROUP_CLOSING` before reading `GROUP_ACTIVE`. A pure query needs a separate synchronized runtime operation; neither calling poll nor reading manager totals implements it. No C++ change was made.

Use `tests/conformance/kov1964_task_scope.kova` as the executable baseline: distinguish admission, outstanding reservations, completed work, join outcome and waiter timeout. For a future read-only query, require a successful spawn after inspection on an open scope, then rejection after explicit close.
