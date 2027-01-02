# VXR-13 · Cross-tool trust and refinement

P-KOV-179 · KOV-1677 · Design review

**Decision.** Reuse the meaning of a pure contract across consumers. Give
each claim one owner and keep the evidence for each abstraction separate.
A successful check transfers to an implementation only through a justified
mapping that preserves the property.

## Responsibility matrix

| Owner | Question answered | Trusted input and limit |
| --- | --- | --- |
| Native SMT, `kova verify` | Do the emitted safety and contract obligations hold under the recorded premises? | Typed HIR, lowering, used axioms and solver. Keep conditional trust and loop bounds visible. No scheduler or hardware guarantee. |
| Explicit model, `kova verify --backend=z3-bmc` | Can a listed transition violate safety within k steps? | Supplied states, edges, frame and initial set. A clean prefix leaves longer executions open. |
| TLA+ / TLC, `kova-verify` design boundary | Today, does a fixed E1 case satisfy the definedness and value invariants? Future protocol models own reachable-state and temporal questions. | Case translation, oracle, generated module, configuration and executed TLC version. No automatic correspondence to native code. |
| Herd7 | Is a specified outcome allowed for these instructions under this memory model? | Litmus program, predicate and pinned CAT model. No guarantee that the compiler emitted the program or that silicon exhibited an outcome. |
| DST | Did the instrumented implementation preserve the selected invariants and recover on this schedule? | Simulator, fault coverage, history oracle and replay. No claim about unseen schedules. |
| Property testing | Can generated inputs falsify an executable predicate? | Generator, choice tape, preconditions and oracle. Replay fixes an input. Scheduling requires separate evidence. |

The native driver orchestrates per-function VCs
(`compiler/verify/verify_driver.kova:2-7`). Its trusted components and
conditional premises are listed in `docs/architecture/verify-tcb-axiom-manifest.md:14-19`.
Bounded unrolling is labeled in `compiler/verify/hir_to_smt.kova:4409-4410`.
The explicit BMC flag dispatches to a Python helper
(`compiler/driver_verify.kova:2360-2363`, `compiler/driver_verify.kova:2315-2328`).
When lowering produces transition obligations, the helper requires both
premise consistency and postconditions. Its receipt still assumes atomic
interleaving and a finite domain (`tools/fv_verify/bmc_cli.py:65-73`,
`tools/fv_verify/bmc_cli.py:114-137`). The v1 graph format has no implicit
stutter, rejects fairness and liveness,
and treats deadlock separately from safety (`docs/bmc-model-v1.md:10-25`).

## What crosses the contract boundary

For a shared `@pure @no_suspend` predicate, preserve input types, widths,
signedness, evaluation guards and the distinction between a value, a trap
and an unsupported expression. Compare comptime and native execution with
an independent oracle (`tools/fv_verify/e1_four_way_parity.py:531-540`).
Require the solver encodings to check definedness
before comparing values. The E1 suite uses its own concrete-input Z3
encoding (`tools/fv_verify/e1_four_way_parity.py:4-13`,
`tools/fv_verify/e1_four_way_parity.py:928-961`). Its agreement cannot
validate every compiler-generated VC. See [VXR-04](vxr-04-smt-backends.md)
for comparing solvers on the same VC.

Here `kova-verify` names the intended model-checking boundary. The executable
TLC evidence in this tree comes from the retained E1 suite
(`tools/fv_verify/README.md:17-22`). The suite builds an SMIR payload and
digest, then generates TLA+ from the same case object
(`tools/fv_verify/e1_four_way_parity.py:1009-1029`,
`tools/fv_verify/e1_four_way_parity.py:1440-1456`). This leaves deserialization
of an independently exported model untested. The module fixes the inputs
and uses `Init == step = 0` and `Next == step' = step`
(`tools/fv_verify/e1_four_way_parity.py:1367-1403`). It explores no competing
protocol actions.

Require actual `tlc2.TLC` execution and inspect per-case counts before
claiming TLC coverage. `skipped_env` can leave agreement true. Unsupported
cases exercise rejection only (`tools/fv_verify/e1_four_way_parity.py:1466-1491`,
`tools/fv_verify/e1_four_way_parity.py:2163-2172`,
`tools/fv_verify/e1_four_way_parity.py:2263-2279`). Use `--require-tlc`
when this consumer is mandatory (`tools/fv_verify/e1_four_way_parity.py:2366-2370`).

## Worked boundary · publishing a lazy value

1. The bounded protocol models two callers, a possible unwind and retry,
   and a payload **presence bit** at k=10
   (`tests/verify/fv_sync_bmc/README.md:30-36`). It explicitly excludes weak
   memory and infinite starvation (`tests/verify/fv_sync_bmc/README.md:25-28`).
2. The AArch64 litmus asks whether a reader can observe ready and stale
   payload together. Require a reachable handoff, `Never` for the ordered
   pair and `Sometimes` for its relaxed control under `aarch64.cat`
   (`tests/herd7/fv_tier1/README.md:4-6`, `tests/herd7/fv_tier1/README.md:12-22`).
   Record live versus offline checks. The runner invokes Herd7 conditionally
   (`tests/herd7/fv_tier1/test_fv_tier1_herd7.py:147-151`).
3. To connect them, map the actual payload writes, ready publication and
   successful read to the litmus instructions and the abstract publish
   transition. Check emitted code for the target and every fast, retry and
   unwind path. Until that work is complete, keep publication ordering as
   an explicit premise. Neither result establishes eventual initialization.

## Admission rules for future claims

**Temporal properties.** Specify initial states, enabled actions, terminal
states, allowed stuttering and a progress predicate. For example, after a
stable heal, every admitted request eventually reaches a declared terminal
outcome. State which actions need weak fairness (continuously enabled) or
strong fairness (repeatedly enabled) and justify those assumptions against
the scheduler. Require a reachable trigger and a starvation mutant with a
reproducible prefix and cycle. Report finite model bounds and fairness with
the result. A local decreasing measure (`compiler/verify/termination.kova:1-8`)
and a [bounded recovery probe](vxr-12-chaos-consistency.md) answer narrower
questions.

**Implementation refinement.** Define a relation between concrete and
abstract states and a projection of observable calls, returns and faults.
Show that initial states correspond and every reachable concrete step maps
to legal abstract steps or an observation-preserving stutter. Cover errors,
cancellation, cleanup and restart. For liveness also rule out infinite
hidden work that defeats abstract progress and show fairness is preserved.
A matching trace checks one execution. Keep unmapped steps explicit, as in
the cancellation replay (`docs/bmc-applications.md:22-25`).

**Evidence handoff.** Bind each claim to its source and model digests,
property ID, assumptions, tool versions, bounds and replay artifacts. Retain
both the property choice tape and ordered DST observations
(`tests/issues/087_snapshot/prop_replay_test.kova:51-71`,
`tests/rt_c99/test_rt_carrier_sched.c:601-607`). Reject missing, changed or
unused choices (`tests/issues/087_snapshot/prop_replay_test.kova:91-106`).
On a conflict, preserve the counterexample, compare scopes and replay the
smallest common case. Block
the affected claim until resolved. Missing, stale or skipped evidence stays
open. A transcript digest alone cannot validate inferences or authenticate
the producer (`tools/kova_verify/proof_kernel.kova:1-5`,
`docs/verify/manager_audit_checklist.md:30-37`).
