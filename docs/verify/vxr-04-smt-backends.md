# VXR-04 · SMT backend compatibility

P-KOV-179 · KOV-1668 · Design review

Keep Z3 as the native reference. Admit cvc5 first as a shadow solver for a
checked subset of the emitted verification conditions (VCs).
Bitvectors are the shared semantics. Switching executables alone cannot
establish compatibility. The native runner resolves an explicit path,
`Z3_BIN`, then PATH, and sends Z3 flags to the selected binary
(`compiler/verify/z3_runner.kova:194-233`). The comparison and promotion
rules below are proposed. They grant no new proof credit.

## Compare the same question

Use one typed lowering for both solvers. Freeze goal kind, trust mode,
source revision, unroll bound, used axioms, parameter types and the exact
VC. Retain both semantic and executable forms
(`compiler/verify/hir_to_smt.kova:6354-6365`). Preserve declaration order,
the assertion prefix at the goal site and the negated goal. Appending later
facts can hide a failing safety check
(`compiler/verify/smt_emit.kova:814-829`, `compiler/verify/smt_emit.kova:840-865`).

| Emitted logic | Proposed cvc5 admission test | Regression that must be caught |
| --- | --- | --- |
| `QF_BV` | Start with Bool and exact 8/16/32/64-bit words. Preserve signed operators, source-signed widening and low-bit truncation. The current size types are 64-bit. | Widening `i8(-1)` must give all ones. Unsigned widening of the same bits gives 255. Signed right shift must propagate the sign. |
| `QF_ABV` | Add only checked BV-indexed, BV-valued array terms with matching sorts, equality, select and store. Ordinary indices are 64-bit. Check Bool sorts, typed keys and constant arrays separately before inclusion. | Reading back a store at the same index returns the new value. At a distinct index it preserves the old value. An out-of-range access still owes a safety VC. |
| `AUFBV` / `ALL` | Defer quantified goals and extended arrays, including array map. Keep their original logic on the reference path. | Reject attempts to drop a quantifier, weaken an array operation or relabel a script to obtain a result. |

The type and operator anchors are `compiler/verify/smt_emit.kova:122-138`,
`compiler/verify/smt_emit.kova:277-304`, `compiler/verify/smt_emit.kova:470-485`
and `compiler/verify/hir_to_smt.kova:1704`. Check actual terms as well as
the logic header. Retain separate overflow, conversion, divisor, shift and
index predicates (`compiler/verify/smt_emit.kova:490-564`). In particular,
signed MIN / −1 and division by zero must fail safety even if the solver
can evaluate the bitvector term. MIN % −1 is defined
(`compiler/verify/smt_emit.kova:538-547`, `compiler/verify/hir_to_smt.kova:1655-1674`).

## Deterministic verdicts and budgets

Compare validated raw answers **before** applying goal polarity.

| Query | `unsat` | `sat` |
| --- | --- | --- |
| Ordinary VC, prefix ∧ ¬goal | Discharged under recorded premises | Failed, request a witness |
| `premise_consistency`, entry prefix ∧ ¬false | Contradictory premises, reject vacuous proof | Consistent entry only |

The entry prefix is frozen before the body
(`compiler/verify/hir_to_smt.kova:6075-6080`). The driver reverses this
goal's result and withholds a counterexample
(`compiler/verify/verify_driver.kova:958-977`). A failed model query leaves
an ordinary SAT failure intact (`compiler/verify/z3_runner.kova:604-652`).

1. Pin each binary, version, adapter, arguments, seed where supported and
   budget before dispatch. Z3 defaults to 10,000 ms and no resource limit
   (`compiler/driver_verify.kova:2377-2378`). Each invocation uses
   `-t:<ms>` with a process deadline 5,000 ms later
   (`compiler/verify/z3_runner.kova:225-236`). Give cvc5 a separate stdin,
   option and deadline adapter. Record any transport changes. Keep Z3's
   `:smt.relevancy` and `:rlimit` local to Z3
   (`compiler/verify/smt_emit.kova:829-839`). Resource units are solver-specific.
2. Classify process timeout first. Require a clean exit and one valid decision
   for SAT/UNSAT. Treat malformed output or solver errors as infrastructure
   failures (`compiler/verify/z3_runner.kova:508-551`, `compiler/verify/z3_runner.kova:559-581`).
   A missing required solver blocks comparison. Emission alone is unchecked
   (`compiler/verify/verify_driver.kova:620-633`, `compiler/verify/verify_driver.kova:1259-1264`).
3. Preserve explicit timeout, cancellation and resource exhaustion as
   `timeout`, retaining raw `rlimit` where applicable. For clean `unknown`
   allow one bounded reason probe. Keep incomplete or absent reasons unknown,
   probe timeouts timed out and reported probe errors infrastructural
   (`compiler/verify/z3_runner.kova:76-82`, `compiler/verify/z3_runner.kova:654-749`).
   A probe cannot supply a replacement proof. Record each invocation separately.
   Classification is reproducible for a fixed transcript. Wall time can vary.

## Divergence and adoption gates

- **Agreement** requires the same raw decision on the same VC. Different SAT
  models are fine. Replay decoded witnesses against the original typed inputs
  and guards. Flag incomplete or invalid witnesses separately.
- **SAT versus UNSAT** blocks promotion and any joint proof. Quarantine the
  pair, retain both scripts, digests, versions, budgets, outputs and models,
  minimize while preserving the split, then replay on pinned builds. Check
  encoding and adapters before assigning a solver defect. Require a reviewed
  cause and permanent regression before reopening.
- **Any nondecision** leaves parity unresolved. Preserve both results, including
  any failure. Never race, vote, retry to green or substitute the faster answer.
  Shadow results leave the native receipt unchanged. In a future required pair,
  only full agreement can discharge a goal. Preserve conditional trust and the
  driver's failure, infrastructure, timeout, unknown precedence
  (`compiler/verify/verify_driver.kova:1044-1057`).

Promote each fragment independently. First require adapter tests for malformed
responses, limits and incompleteness (`tests/cli/test_kova_verify_trust_replay.py:104-147`).
Then require all in-scope positive, mutant and contradictory-entry fixtures
to produce their expected decisions on both pinned builds, with zero skips,
unresolved results or splits. Start with `tests/cli/test_kova_verify_z3.py:124-188`.
Publish exclusions and replay artifacts. Finally review solver identity,
receipt invalidation and trusted components before enabling an opt-in gate
(`docs/architecture/verify-tcb-axiom-manifest.md:10-19`). Revert to shadow
on a split or unreviewed version change. Agreement cannot detect a shared
lowering error.
