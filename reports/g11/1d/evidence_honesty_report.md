# G11 Phase 1D evidence

**G1D passed for the applicable configurations.** The [JSON report](evidence_honesty_report.json) includes all 36 cells and their observed traces. Run `python3 -B tests/g11/1d/test_verify.py` to reproduce the gate.

## Measured bounded exploration

Each native manifest produced `FINITE_MODEL_CHECKED`. Counts are distinct states in separate runs of the [native and companion models](../../../verify/g11/README.md).

| Property | Native | Companion | Level | Scope |
|---|---:|---:|---|---|
| P1 points | 48 | 1080 | measured | Four independent capability bits. A known effect, owned or admissibly pinned frame and matching context are required. Drop, extern and unknown admit no point. |
| P2 policy | 9 | 1680 | measured | Three tasks and two workers with arbitrary proposals, invalid indices and delayed dispatch. Unique ownership, affinity, isolation, queue and capacity invariants held. |
| P3 permits | 24 | 540 | measured | Two tasks, two generations, H=2, R=1, P=3. Outstanding includes retired reservations and leases. Targets may fall below occupancy. Spent tickets cannot settle again. |
| P4 cleanup | 7 | 77 | conditional | Pending cleanup drains for two finite jobs under eventual dependency availability, fair enqueue and fair service with a reserved slot and execution unit. |
| P5 fairness | 6 | 13 | conditional | Both continuously eligible tasks receive recurring service under one bounded bypass, enabled progress points and weak fairness of aggregate polling and dispatch. |

Both negative controls are **measured**. Each returned TLC exit 13 and stuttered indefinitely in the witness.

- [`no-execution.cfg`](../../../verify/g11/cleanup/counterexample.txt) violated `Drain` after exploring 64 distinct states.
- [`unfair.cfg`](../../../verify/g11/fairness/counterexample.txt) violated `EventuallyServed` after exploring 13 distinct states.

## Proven within the SMT scope

Z3 returned `unsat` for all 31 negated obligations. The conditional liveness conclusions above also depend on environmental assumptions.

| File | Scope | Unsat obligations |
|---|---|---|
| points-safety.smt2 | Guard implications over the encoded mask, effect, borrow, lock and runtime predicates. | Poll, Yield, Migrate, Cancel, unsafe-effects |
| policy-safety.smt2 | One-task dispatch, rejection, yield, park and wake preserve aggregate ownership and count bounds given the encoded guard and unchanged other tasks. | dispatch, eligibility, rejection, yield, park, wake |
| permits-arithmetic.smt2 | Integer induction for one resource with disjoint owner counts, positive amounts, guarded settlement and distinct ticket identities. | initial, reserve, transfer, failed-publication, retire, stale-settlement, release, duplicate-release, wrong-generation, target-shrink, target-growth, blocked-above-target |
| cleanup-safety.smt2 | Queue and work inequalities and one-step rank decrease under the stated guards. | enqueue, finite-step, completion, rank |
| fairness-rank.smt2 | Nonnegative cursor rank and decrease on progress or bypass with a finite budget and point interval. | nonnegative, progress-point, interference, forced-turn |

## Measured differential results

**30 passed, 6 skipped, 0 failed.** Each cell lists `-O0` then `-O2`. Skips are classified as unsupported.

| Case | Local/pump | Pool | TPC | Observations |
|---|---|---|---|---|
| F1 | pass / pass | pass / pass | skip / skip | Both wake orders, linked then unlinked pressure count, single Drop and scope-owner destruction driving pending cancellation. |
| F2 | pass / pass | pass / pass | skip / skip | Unpublished permit refund and cancellation before and after transfer. One completion per publication and zero remaining leases. |
| F3 | pass / pass | pass / pass | pass / pass | Concurrent acquisition versus adaptive backoff, then duplicate old-ticket notifications consumed through a single optional LocalPermit after replacement. Deduplication is at the consumer. |
| F4 | pass / pass | pass / pass | skip / skip | Normal admission at three tasks, fourth rejected, cancellation and ordered parent and leaf Drop. The blocker is released before joining. |
| F5 | pass / pass | pass / pass | pass / pass | Channel handoff of logical identity and observed completion across two managers or two shards. Local uses one carrier. Pool and TPC require different carrier IDs. Eligibility is a fixture predicate. |
| F6 | pass / pass | pass / pass | pass / pass | After source rotation, a scheduled stale publisher competes with a cell read. The old sample is rejected and fresh progress grows the new target. |

## Limits

- **unsupported** TPC F1, F2 and F4 need a bounded TaskMgr with a cancellable scope. ShardGroup does not expose that owner. Both optimization levels are skipped for these three cases.
- **unknown** Unrestricted liveness, implementation refinement, arbitrary race schedules and integrated release performance remain unestablished. The proofs cover the formulas only.
- **unknown** F1 does not establish raw scope destruction without pumping. An exploratory local destroy before driving cleanup stalled. The tested owner uses LimitMgr.destroy to drive pending cleanup.
- **unknown** Raw duplicate release inside AdmissionMgr, shared physical authority across separate managers, runtime envelope migration and compiler-derived point eligibility are outside these execution traces.

## Measured tool versions

- kova 0.5.0 (stage1 self-hosted)
- Z3 version 5.4.1 - 64 bit
- TLC2 Version 2026.12.27.014309 (rev: 52a6ba2)
