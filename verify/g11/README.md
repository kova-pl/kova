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
