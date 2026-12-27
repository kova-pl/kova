# KOV-2022: executor and stackless task boundaries

## Task, executor, and policy

RFC 0011 distinguishes a task from the executor that drives it and the policy
that chooses execution order. In this test, “virtual thread” means a stackless
task. A local manager is driven by its owner through `pump`; an isolated manager
runs tasks on workers. Deterministic ordering is a policy, not a third runtime
scheduler: the ordinary-package example binds its seed while selecting an
order, and its task manager is local.

`OrdExecutor.with` runs its callback synchronously, including for the pool
policy. It is therefore not evidence of a worker transition. The ordinary
package probes publish, scope cancellation, a sibling failure, later recovery,
close, and a synchronous trap recovery. The same seed is evaluated twice and
its two task IDs are supplied to the C probe in the resulting order. This is
not a claim of complete deterministic concurrency replay or ready-queue seeding.

## Admission path

Both `keel_vthread_spawn_stackless` and
`keel_vthread_spawn_stackless_frame` enter the manager admission gate. The
manager lazily enables its stackless scheduler via
`manager_enable_stackless_locked`; both scheduler entry points converge on
`sl_enqueue_task` in `runtime/coro/stackless.kova`. The enqueue operation checks
shutdown and the scheduler's `S_LIMIT` before incrementing active work and
publishing the task. The manager uses the requested capacity to create its
local or pool scheduler.

The existing status values are `OK = 0`, `OVERLOADED = 1`, and
`SHUTTING_DOWN = 2`. A requested zero limit disables this stackless capacity
check; it does not mean memory or other resources are unlimited. An
`OVERLOADED` result can also indicate allocation failure, so the status alone
is not proof that capacity was exhausted. Closing admission does not discard
already accepted work, which still needs to drain.

The manager's statistics combine native and stackless work. The admission
probe therefore samples active counts only with a dedicated, stackless-only
manager whose task progress is frozen. Where concurrent progress is possible,
counts are null and the record says why. The requested limit is a constructor
argument, not a lock-held read of `S_LIMIT`.

## Responsibilities

| Operation | Evidence and boundary |
| --- | --- |
| Publish | Successful admission transfers the payload; rejected work stays with the submitter and does not execute. |
| Cancel | A scope request is observed cooperatively; a sleeping child reports its canceled status. |
| Failure | Kova `par` checks sibling cancellation and preserves the winning business error. The C frame's failure event is only an application marker. |
| Cleanup | The test frame commits cleanup and completes synchronous destroy once. Other runtime frames may have suspendable destroy paths. |
| Affinity | Local normal callbacks execute on the owner. Foreign submission is allowed; foreign driving is rejected. A pool callback runs off the submitter. |
| Recovery | A drained task releases capacity and a later task can be admitted. A failure does not prevent the ordinary-package manager from accepting later work. |

Pool admission can start execution before the submission call returns; traces
relate execution to `submit_begin` and the eventual status, without requiring
`submit_result` to precede `init`. No assertion requires both workers to run a
task or a task to resume on the same pool worker.

## Pump steps and elapsed time

`pump(1)` bounds successful dispatch or timer-delivery steps. An empty pump
returns zero; a zero budget does not advance a task. Negative budgets, a pool
manager, foreign driving, and recursive local driving are rejected. An expired
timer can consume one step before the resumed task consumes the next.

The probe reports the requested and returned steps independently from
`pump_elapsed_ns`, `resume_enter_ns`, `resume_exit_ns`, and
`continuous_resume_ns`. The continuous interval is monotonic wall-clock time
inside one resume; it includes blocking and OS scheduling. It is not CPU time,
a latency guarantee, or a preemption budget.

## Consumer 341 and verification

`tests/fixtures/kov2022/contract-v1.json` defines the versioned admission
record fields and the test cases. The probe emits one JSON object per attempt,
including the entry point, requested configuration, status, publication and
ownership, and counts observed after drain. It also emits task traces. It does
not export addresses, a work-stealing pressure vector, or an inferred CPU
pressure value. This is test evidence and a source mapping, not production
telemetry or an atomic lock-held snapshot API.

The validator rejects inconsistent statuses and ownership, execution after
rejection, invalid lifecycle or affinity, an exceeded pump budget, a changed
same-seed order, unsupported preemption claims, and out-of-scope pressure or
native-task records. Negative tests mutate copies of real records when the
runtime probe is available. With `--skip-probe`, representative records exercise
the validators while the runtime-only tests are explicitly skipped.

With a configured build, run:

```sh
ctest --test-dir "$build" -N -R 'kov2022'
ctest --test-dir "$build" --no-tests=error --output-on-failure \
  -R '^kova_kov2022_executor_(boundary|runtime)$'
ctest --test-dir "$build" --no-tests=error --output-on-failure \
  --repeat until-fail:20 -R '^kova_kov2022_executor_runtime$'
```

For a prebuilt compiler and a separately linked probe, the Python harness also
accepts `python3 -B tests/cli/test_kov2022_executor_boundary.py KOVA PROBE`.
Without a probe, pass `--skip-probe` explicitly. CTest passes both executable
paths and enables both tests in the ZeroKIR allowlist.

## Blocking and non-cooperative work

The C consumer runs a real condition-variable wait inside an M23 resume. A
separate OS observer requests cancellation and submits a sentinel to the same
single-worker manager. Before releasing the condition it observes that the
original frame has not finished and the sentinel has not run. A second case
uses a computation loop that checks only an external release flag. Once
released, each task observes cancellation, cleans up, and allows the sentinel
to run. Local `pump(1)` returns only after release.

This demonstrates cooperative behavior for these controlled cases, not a
performance upper bound. Heartbeats, elapsed time, and timeout observations do
not prove forced interruption. Neither arbitrary preemption, worker termination,
work-stealing pressure policy, production admission telemetry, adaptive limits,
nor unified native/stackless capacity are specified here.
