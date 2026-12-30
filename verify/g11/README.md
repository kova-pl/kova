# G11 verification artifacts

`permits-arithmetic.smt2` proves preservation of the stated integer invariant
for seven abstract operations, assuming the invariant and each operation's
precondition. Run `z3 verify/g11/permits-arithmetic.smt2`; every query must
return `unsat`. The retired count remains charged until settlement. A target
shrink can leave existing outstanding units above the new target, but not the
hard limit. This is a single-resource arithmetic abstraction, not a proof of
atomicity, generation identity, unique ownership, actual implementation
conformance, or concurrency behavior. The duplicate-release query assumes the
implementation recognizes and ignores a duplicate; the query does not prove
that recognition.

`g11-permits.verify.json` is a native `kova.system.v1` descriptor; the
`permits/System.tla` and `System.cfg` files are its generated companion.
This early model has capacity one, a single enum-valued obligation, one
retirement, and no replacement generation. It does not yet represent
reservation retirement, multiple owners, or the other ten frozen actions, and
therefore does not meet P3 or the G1D gate. The enum encodes uniqueness by
construction, rather than verifying an implementation's ownership protocol.
With TLC 2026.12.27.014309 the model reached 10 distinct states (21 generated)
without an invariant violation. That result is bounded model checking only.

`fairness/Fairness.tla` is a two-task, always-eligible round-robin abstraction.
Weak fairness applies to the single aggregate executor service action, not to
individual tasks. The fair configuration reached four distinct states and
satisfied its eventual-first-service property; the unfair configuration
produced the starvation trace in `counterexample.txt`. Run with
`java -cp "$KOVA_TLC_JAR" tlc2.TLC -workers 1 -cleanup -config fair.cfg Fairness.tla`
from that directory, replacing `fair.cfg` with `unfair.cfg` for the expected
exit 13. This does not model changing eligibility, bounded interference,
migration, recurring service, or any real executor; it is not the full P5
model or the requested native fairness descriptor.
