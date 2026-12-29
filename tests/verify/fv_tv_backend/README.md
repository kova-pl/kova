# FV-6 backend translation validation

Run from the repository root with Python 3.10+, `z3-solver` and a native Kova
compiler with its matching runtime. Set `KOVA_BIN` to the compiler path if it
is outside `build/kova`.

```sh
python3 -B -m unittest discover -v -s tests/verify/fv_tv_backend
```

The harness selects this checkout's source root and standard library. It uses
temporary directories for generated programs, objects, executables and logs.
The execution test requires native direct support. A fallback, missing trace,
compiler error, unsupported probe instruction or solver timeout fails the test.

## What the proofs cover

* The 172 numeric probes use `build --emit-llvm` at O0 to preserve the bridge's
  preconditions and trap edges. The interpreter checks return values, Option
  tags and live payloads, and trap domains. For multiplication, the checker
  substitutes an arbitrary double-width product for matching terms on both
  sides of checked and saturating operations. This proves the overflow and
  payload logic for every product, including the full 256-bit intermediate.
* The bridge emits range metadata on the four-way enum and three-way
  `Option[bool]` tags. Plain booleans are i1. The slice length uses an
  assumption following the bounds check. The suite also tests the interval
  checker separately on the plain boolean and nonnegative length domains.
  Flag and assumption checks use only preceding path conditions. The fixed
  four-iteration loop executes through its exit on both branch arms.
* Lifetime proofs cover marked, directly addressed stack slots. They consider
  all CFG edges, including infeasible paths. Each slot is dead, live without
  a store, or initialized at block entry. A shortest path to an error for one
  slot therefore takes at most three times the block count. Function exit
  implicitly ends remaining lifetimes.
* The direct comparison models cover Win64 high-word comparisons with unsigned
  ties and AArch64 subtraction with borrow. A host helper compiles this
  checkout's Win64 lowering and consumes the seed compiler's CBPIR. The COFF
  checker decodes the emitted leaf functions, including stack copies, branch
  targets and condition codes. It does not require a Windows runner.
* Native execution checks the same generated source with LLVM and direct.
  Nonzero exit codes identify individual failed checks. ARM64 adds checked,
  saturating, narrowing and wide arithmetic cases beyond the common vectors.
  The 11 injected faults must each yield a concrete, replayable Z3 model.

These checks cover the selected functions and instruction shapes. They do
not establish equivalence for arbitrary LLVM programs or all optimization
pipelines.
