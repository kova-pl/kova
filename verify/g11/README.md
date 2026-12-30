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
