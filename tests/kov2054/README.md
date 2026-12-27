# KOV-2054 · Comparison and key dispatch

Baseline: `0dbab6b2b`, Windows stage1 0.5.0. From the worktree root:

```powershell
$env:PATH="$HOME\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;$env:PATH"
$compiler = '..\kova\build\win-rel\kova.exe'
python tests/kov2054/baseline.py $compiler
python tests/kov2054/baseline.py $compiler --index > tests/kov2054/sites.json
```

`inventory.json` separates intended results from observations. Passing means the snapshot reproduces, not that every law holds. `sites.json` indexes tracked client and definition references by symbol, file and line. This is lexical evidence, not a resolved call graph: mentions may include comments or unrelated methods. It does not enumerate every raw operator token. Regenerate after changes; review semantic expectations independently.

## Dispatch map

- `std/cmp/cmp.kova:32`: `Eq.eq` and legacy `ne` (default negates `eq`); `PartialOrd.partial_cmp` permits no ordering, `Ord.cmp` returns `Ordering`. `compiler/kova_hir_derive.kova:1379` synthesizes `ne` and maps `Ord` to `cmp`. Explicit method dispatch does not establish operator dispatch.
- `compiler/backend/llvm/bridge/pir_lower_expr.cpp:882`: operator lowering uses `emit_equal` (defined at 387), floating predicates or integer comparisons. Recursive field comparisons inside the helper are backend operations, not additional source calls. The probes establish frontend reachability for the tested records only. `compiler/verify/hir_to_smt.kova:854` models structural equality separately; SMT is not runtime evidence.
- `std/derive/derive.kova:55`: explicit `derive_eq` traverses fields via reflection. In `keys` unoptimized main, `Identity.eq` is called explicitly; record `==` compares both integers (`icmp eq i64`), including inside the envelope. The separate `derive_eq` specialization also distinguishes names. All three disagree with the intended ID-only equality; explicit `Identity.hash` agrees for aliases.
- `std/hash/hash.kova:27` supplies `Hasher` and `BuildHasher`, not a general `Hash` trait. `std/collections/collections.kova:181` requires non-suspending `HashKey.hash` (i64) and `equal` (bool), distinct from `Eq.eq`. `HashMap.insert` and `index_get` reach `Identity.equal`: aliases retrieve 11 and a distinct colliding ID retrieves 33.
- `std/collections/key.kova:36`: `StableKey` adapts `StableHashKey` through `stable_hash` and `stable_equal`. Byte lookup enters `hash_get_bytes` (174) or `btree_get_bytes` (`btree/btree.kova:1942`). `std/collections/map.kova:510` exposes prehashed upsert, address and get/get_mut paths; removal at 886. Map callers pass a fingerprint (1509); a hash match alone cannot identify a key.
- `std/collections/btree/btree.kova:34`: `BTreeKey.compare` returns signed i64, not `Ordering`. `ordered_key_laws` calls `Cycle.compare` and rejects the three-key cycle; this does not show that insertion enforces transitivity.

## Floating point and capability boundaries

IEEE unordered NaN pairs must fail equality and all four ordered predicates; inequality must succeed. Observed `fcmp oeq` (negated for inequality), `olt`, `ole`, `ogt`, `oge` agree for NaN. Signed zeros must compare equal and yield equal hashes. Equality succeeds but inequality **also** returns true. Direct `f64.hash` is unavailable (two E0201 diagnostics), so hash equivalence remains unverified. `missing` independently checks rejection of `eq`, `cmp` and `hash` on `Bare`; missing methods do not imply rejection of structural operators.
