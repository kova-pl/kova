# G11 Phase 1D evidence

**Integrated G1D verification passed. F5 cross-worker resumption, compiler point capabilities and runtime sidecar attribution are classified as `measured`.** The [JSON report](evidence_honesty_report.json) includes all 36 cells and their observed traces. Build `kova` and `g11_1b_stackless` in the same directory to provide the compiler and `metered_stackless.o`. Set `KOVA_BIN` to that compiler and run `python3 -B tests/g11/1d/test_verify.py` to reproduce the gate.

## Measured bounded exploration

Each native manifest produced `FINITE_MODEL_CHECKED`. Counts are distinct states in separate runs of the [native and companion models](../../../verify/g11/README.md).

| Property | Native | Companion | Level | Scope |
|---|---:|---:|---|---|
| P1 points | 48 | 8352 | measured | A known effect, enabled bit, running task and zero borrows and locks are required. Poll and Yield require exhausted fuel. Only Poll can run during cleanup. Migrate requires zero pins and Cancel requires a request. |
| P2 policy | 9 | 1680 | measured | Three tasks and two workers with arbitrary proposals, invalid indices and delayed dispatch. Unique ownership, affinity, isolation, queue and capacity invariants held. |
| P3 permits | 24 | 540 | measured | Two tasks, two generations, H=2, R=1, P=3. Outstanding includes retired reservations and leases. Targets may fall below occupancy. Spent tickets cannot settle again. |
| P4 cleanup | 7 | 77 | conditional | Pending cleanup drains for two finite jobs under eventual dependency availability, fair enqueue and fair service with a reserved slot and execution unit. |
| P5 fairness | 6 | 13 | conditional | Both continuously eligible tasks receive recurring service under one bounded bypass, enabled progress points and weak fairness of aggregate polling and dispatch. |

Both negative controls are **measured**. Each returned TLC exit 13 and stuttered indefinitely in the witness.

- [`no-execution.cfg`](../../../verify/g11/cleanup/counterexample.txt) violated `Drain` after exploring 64 distinct states.
- [`unfair.cfg`](../../../verify/g11/fairness/counterexample.txt) violated `EventuallyServed` after exploring 13 distinct states.

## Proven within the SMT scope

Z3 returned `sat` for 5 witnesses (Poll, Yield, Migrate, Cancel and same-ticket replay) and `unsat` for all 31 negated obligations. The conditional liveness conclusions above also depend on environmental assumptions.

| File | Scope | Unsat obligations |
|---|---|---|
| points-safety.smt2 | Compiler and runtime masks select execution. Each singleton bit has a reachable execution, including Poll during cleanup. | Poll, Yield, Migrate, Cancel, unsafe-effects |
| policy-safety.smt2 | One-task dispatch, rejection, yield, park and wake preserve aggregate ownership and count bounds given the encoded guard and unchanged other tasks. | dispatch, eligibility, rejection, yield, park, wake |
| permits-arithmetic.smt2 | Integer preservation for disjoint owner counts. Replaying the same unit ticket and generation leaves it spent, preserves the other live ticket and debits zero after the first debit of one. | initial, reserve, transfer, failed-publication, retire, stale-settlement, release, duplicate-release, wrong-generation, target-shrink, target-growth, blocked-above-target |
| cleanup-safety.smt2 | Queue and work inequalities and one-step rank decrease under the stated guards. | enqueue, finite-step, completion, rank |
| fairness-rank.smt2 | Nonnegative cursor rank and decrease on progress or bypass with a finite budget and point interval. | nonnegative, progress-point, interference, forced-turn |

## Measured differential results

**30 passed, 6 skipped, 0 failed.** Each cell lists `-O0` then `-O2`. Skips are classified as unsupported.

| Case | Local/pump | Pool | TPC | Observations |
|---|---|---|---|---|
| F1 | pass / pass | pass / pass | skip / skip | Both wake orders, linked then unlinked pressure count, single Drop and scope-owner destruction driving pending cancellation. |
| F2 | pass / pass | pass / pass | skip / skip | A scoped parent cancels itself before commit or after transfer. Capture Drop observes two leases including a sentinel. Only the sentinel remains after rollback or child completion. Admissions and child completions are both zero before commit and both one after transfer. |
| F3 | pass / pass | pass / pass | pass / pass | Concurrent acquisition versus adaptive backoff, then duplicate old-ticket notifications consumed through a single optional LocalPermit after replacement. Deduplication is at the consumer. |
| F4 | pass / pass | pass / pass | skip / skip | An external controller fills both remaining slots and sees a fourth admission rejected. The running target observes cancellation on the sole carrier. Neither queued job starts before leaf Drop. Both stay unfinished until the observer confirms ordered Drops and target completion. |
| F5 | pass / pass | pass / pass | pass / pass | One continuation publishes and reads generation 17 at revisions 1 and 2, with progress 1 then 2. Holding each pool worker in turn forces suspension and resumption on distinct carriers. Local and TPC are same-carrier controls. Both checkpoints read the same task ID and compiler-derived capability mask. |
| F6 | pass / pass | pass / pass | pass / pass | After source rotation, a scheduled stale publisher competes with a cell read. The old sample is rejected and fresh progress grows the new target. |

### Measured F5 integration

The harness inspects the CBPIR emitted alongside each object. The progress_step entry has zero effects and caps 15. Migrate has bit 4 and requires both MVS mask 7 and guard mask 7.

The test attaches one meter to the running closure on its first poll. The metered scheduler handles subsequent transitions. Before and after the channel wait, current_facts reports task 17 and caps 15 after a checkpoint using the inspected mask. CPU, parked and ready time increase across both pool handoffs with no unknown flags.

Pool carrier IDs were 19421755 → 19421754 at `-O0` and 19421849 → 19421848 at `-O2`. IDs vary by run. The harness retains any pool watchdog warnings separately from the F5 trace.

## Limits

- **unsupported** TPC F1, F2 and F4 need a bounded TaskMgr with a cancellable scope. ShardGroup does not expose that owner. Both optimization levels are skipped for these three cases.
- **unknown** Unrestricted liveness, implementation refinement, arbitrary race schedules and integrated release performance remain unestablished. The proofs cover the formulas only.
- **unknown** F1 does not establish raw scope destruction without pumping. An exploratory local destroy before driving cleanup stalled. The tested owner uses LimitMgr.destroy to drive pending cleanup.
- **unknown** Raw duplicate release inside AdmissionMgr and shared physical authority across separate managers remain outside these traces.
- **unknown** F4 has a separate parked-target runtime gap. In an exploratory one-worker pool probe at both -O0 and -O2, a normal job confirmed entry and spun while another queued. After scope cancellation, 1,000,000 completion checks saw no completion, all three tasks remained active and neither Drop was observed. The probe exited without opening the gate. This bounded observation is outside the 36 matrix cells and leaves eventual cleanup unknown.
- **unknown** F5 checks a compiler-derived entry mask at explicit checkpoints. It does not establish that the scheduler enforces the Migrate predicate at the channel wait, that every handoff satisfies both dynamic masks, or that automatic instrumentation is correct.

## Measured tool versions

- kova 0.5.0 (stage1 self-hosted)
- Z3 version 5.4.1 - 64 bit
- TLC2 Version 2026.12.27.014309 (rev: 52a6ba2)
