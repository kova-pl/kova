# G11 1D evidence honesty report

**G1D is incomplete.** The full P1–P5 properties and F1–F6 corpora are
`unknown`: the required models, real failure traces, and differential matrix
have not been completed. No production conformance claim follows from these
artifacts. The complete machine-readable classifications are in
[evidence_honesty_report.json](evidence_honesty_report.json).

| Evidence | Level | Scope |
|---|---|---|
| Permit arithmetic preservation | proven | Seven Z3 integer obligations, assuming their guards and invariant; no implementation linkage or proof of unique ownership. |
| Single-permit state model | measured | TLC explored 10 distinct states, 21 generated; capacity one, one retirement and two invariants. |
| Two-task eventual first service | conditional | Bounded exploration with permanent eligibility, round-robin selection and weak fairness of aggregate executor service. It does not prove unrestricted liveness. |
| Fairness removed | measured | TLC exit 13: the initial state can stutter forever; the checked-in counterexample reproduces this result. |
| P1, P2, P3, P4, P5 as specified | unknown | No complete model or implementation conformance evidence. |
| F1, F2, F3, F4, F5, F6 and differential matrix | unknown | Not implemented or executed. |

Java 17.0.19 and Z3 5.4.1 were installed. TLC was initially unavailable;
TLA+ tools were downloaded and TLC reported version 2026.12.27.014309
(rev 52a6ba2). The fair model reached four distinct states (nine generated).
`kova verify` on the compile probe returned `NO_GOALS`, which is not a proof.
The native system verifier returned `FINITE_MODEL_CHECKED` for the permit model.
`KOVA_TLC_JAR=/path/to/tla2tools.jar python3 -B tests/g11/1d/test_verify.py`
reruns the implemented checks; the TLC tests skip if the JAR is not supplied.
