# KOV-2137 object-copy ownership baseline

This directory is a fixture-only baseline for KOV-2137. It records what the
pinned compiler observes at `729c4aa8b`; it does not modify the compiler,
stdlib, or runtime.

## Evidence boundary

- Toolchain: `C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe`
  with `C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin` on `PATH`.
- The machine-readable report is `report.json`; its schema is `schema-v1.json`.
- `fixtures/` contains only compile-only rejection fixtures and small
  source-level witnesses. `run.py` synthesizes executable probes in a
  temporary directory and records their actual compiler/runtime output.
- A `passed: true` row means the observed behavior matched the recorded
  baseline expectation. It does not assert that the desired KOV-2137
  ownership semantics are implemented.
- Each row also carries `target`, `current`, and `gap`, so a passing observation
  still pinpoints the delta from the requested contract.

## Commands

```powershell
$env:PATH = 'C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;' + $env:PATH
python -B tests/cli/test_kov2137_object_copy_ownership.py
```

The CTest entry `kova_kov2137_object_copy_ownership` invokes the same test.

## Observed ownership baseline

The move checker rejects an explicit post-move use with `E0208`. This witness
reports ``use of moved field `value` `` for the unique field case and ``use of
moved `@unique` value `map` `` for the map source-use case. A move never leaves a
replacement value; the source remains unusable. Non-move `Drop`/resource
locals drop at lexical scope exit; move assignments transfer the drop
obligation, so the destination drops once.

`Vec.clone` is callable for `Vec[i64]`, `Vec[File]`, and nested `Vec`; it does
not enforce a `T: Copy`-style bound. The nested run prints `1 1` and then
crashes under `--sanitize=mem`: Windows reports `0xC0000374` (`3221226356`),
while Linux exits `139` (`SIGSEGV`). Those are recorded baseline observations,
so the nested drop sequence remains unverified here. An ordinary unsanitized
nested probe exited `0` during local probing; that is not used as proof of the
sanitizer behavior.

The <=16-byte and >16-byte structs have identical ownership behavior in this
baseline. They have the same single `Handle` field; explicit 16-byte and
32-byte alignment produce the size split, and each moves/drops once. Size
only affects layout and call ABI; call-timing and the `ksi_*` classification
remain KOV-319 scope.

## Gaps and uncovered scope

- `Vec.clone` does not enforce a copyability bound on `T`; a resource
  element can be duplicated by the implementation. Whether this should be
  an error, a deep copy, or a retain operation is left to the target spec.
- The compiler does not expose an owner-replacement result for a failed
  assignment. This baseline therefore records `owner_after_failure` as the
  destination owner only for a successful move, and does not invent a fallback
  value for a compile-time rejected source use.
- Compile-only `Vec[File].clone()` succeeds, but no `File` is opened or run;
  external I/O is intentionally outside this baseline.
- A second slice borrow reaches lowering but fails before execution with
  `lower CBPIR to LLVM IR` and `Call parameter type does not match function
  signature`; that lowerer gap is recorded rather than interpreted as an
  ownership success. The predicate checks those stable phrases instead of
  platform-specific LLVM debug ids and instruction text.
- Raw FFI fabrication, cross-process ownership, and concurrent alias
  lifetime races are not covered by this compile/run matrix.
