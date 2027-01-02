# KOV-2054 · Comparison and key dispatch

Original baseline: `0dbab6b2b`, Windows stage1 0.5.0. KOV-2057 refreshed the nested derive and signed-zero observations on macOS arm64. From the worktree root:

```powershell
$env:PATH="$HOME\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;$env:PATH"
$compiler = '..\kova\build\win-rel\kova.exe'
python tests/kov2054/baseline.py $compiler
python tests/kov2054/baseline.py $compiler --index > tests/kov2054/sites.json
```

`inventory.json` separates intended results from observations. Passing means the snapshot reproduces, not that every law holds. `sites.json` indexes tracked client and definition references by symbol, file and line. This is lexical evidence, not a resolved call graph: mentions may include comments or unrelated methods. It does not enumerate every raw operator token. Regenerate after changes; review semantic expectations independently.

## Dispatch map

- `std.cmp.PartialEq.eq` supplies equality. `Eq` is a marker. Explicit method dispatch does not establish operator dispatch.
- `compiler/backend/llvm/bridge/pir_lower_expr.cpp:882`: operator lowering uses `emit_equal` (defined at 387), floating predicates or integer comparisons. Recursive field comparisons inside the helper are backend operations, not additional source calls. The probes establish frontend reachability for the tested records only. `compiler/verify/hir_to_smt.kova:854` models structural equality separately; SMT is not runtime evidence.
- `derive_eq` delegates to `PartialEq`. The derived Envelope calls Identity.eq, ignoring names. Raw record and envelope equality still compare both fields.
- `std.hash.Hash.hash_into` accepts a caller-provided Hasher. The separate `HashKey.hash` and `equal` methods allow aliases to retrieve 11 and a distinct colliding ID to retrieve 33.
- `std/collections/key.kova:36`: `StableKey` adapts `StableHashKey` through `stable_hash` and `stable_equal`. Byte lookup enters `hash_get_bytes` (174) or `btree_get_bytes` (`btree/btree.kova:1942`). `std/collections/map.kova:510` exposes prehashed upsert, address and get/get_mut paths; removal at 886. Map callers pass a fingerprint (1509); a hash match alone cannot identify a key.
- `std/collections/btree/btree.kova:34`: `BTreeKey.compare` returns signed i64, not `Ordering`. `ordered_key_laws` calls `Cycle.compare` and rejects the three-key cycle; this does not show that insertion enforces transitivity.

## Floating point and capability boundaries

IEEE unordered NaN pairs must fail equality and all four ordered predicates; inequality must succeed. Observed `fcmp oeq` (negated for inequality), `olt`, `ole`, `ogt`, `oge` agree for NaN. Signed zeros must compare equal and yield equal hashes. Equality succeeds and inequality returns false. Direct `f64.hash` is unavailable (two E0201 diagnostics), so hash equivalence remains unverified. `missing` independently checks rejection of `eq`, `cmp` and `hash` on `Bare`; missing methods do not imply rejection of structural operators.
