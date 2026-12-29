# Borrow and pattern verification

Use Python 3.10+ with `z3-solver`. Set `KOVA_BIN` to the compiler executable.
The live runner defaults `KOVA_STD_DIR` and `KOVA_SOURCE_ROOT` to this checkout.
Run from the repository root.

```sh
python3 -B -m unittest discover -s tests/verify/fv_borrow_pattern
```

## Borrow checking

The symbolic model proves safety for one overlapping place after liveness
analysis. The live probes compare concrete traces with compiler diagnostics.

The **scope-exit regression requires a rebuilt compiler**. Run it separately
with `KOVA_BIN` pointing to the build containing the borrow fix.

```sh
python3 -B tests/verify/fv_borrow_pattern/scope_exit.py
```

Previously, assigning a slice of a local array to an outer variable and
reading an element after the block could read dead storage. The array is Copy
and needs no destructor. Returning the element by value also bypasses checks
for returning a borrowed slice. The fix records storage invalidation in the
lifetime CFG on fallthrough, break and continue. The test requires E0712 on
each edge and accepts both replacing the holder before use and copying a
slice whose backing array remains alive. The original prebuilt compiler
accepts all three dangling reads.

## Pattern coverage

For each typed case, `pattern.py` builds one formula per arm and independently
specializes a decision tree by constructor, boolean or integer interval.
Z3 checks whether any input selects a different arm or falls through in only
one encoding. Each guard has its own unconstrained boolean input, so it may
fail even if the pattern matches.

- A missing value satisfies the negation of the union of arm predicates.
- Arm k is useful if its predicate can hold while every earlier one fails.
- UNSAT proves exhaustiveness or redundancy respectively. SAT gives a concrete
  value and guard assignment, replayed through a Python first-match evaluator.
  A solver timeout or unknown result fails the test.

The live checks compare E0846 and the exact W0105 arm locations with the
model and append each missing witness to check its usefulness in Kova.
Both native range forms currently produce parser error E0101. For live
coverage tests, `pattern_probes.py` proves each small range equivalent to an
OR of literal patterns before rendering it. The SMT-only tests also cover
full-width signed bounds. The equivalence proof concerns the modeled tree
for each input matrix. The comparison with the compiler's HIR coverage
engine is differential testing within its analysis budget.
