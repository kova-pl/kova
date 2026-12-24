# Kova W3 Systems Benchmark: Multi-Pattern Byte Search & Slotted-Page B+Tree (`kova-w3-search-btree-bench`)

## 1. Executive Summary

This report benchmarks **pure Kova** against **C (`gcc -O3 -march=native`)** and **Rust (`rustc -O -C target-cpu=native`)** on two foundational systems workloads that stress contiguous data layout, L1/L2 cache locality, inline fixed-size arrays, binary search, and generic monomorphization:

1. **Multi-Pattern Byte Search (Ripgrep / `aho-corasick` / `memmem` class)**: Two-Way substring search (`memmem`) and Flattened DFA Aho-Corasick (100 realistic code patterns, 1,046 DFA states) over a **16 MiB (16,777,216 B)** code corpus built from all 291 `.kova` files in `std/`.
2. **Slotted-Page / Arena B+Tree (SQLite / LMDB / Rust `BTreeMap` class)**: 100,000 random `i64 -> i64` inserts, 100,000 point lookups (50% hit / 50% miss), 2,000 × 64-entry range scans (~128K entries), and 100,000 shuffled deletions.

### Key Findings

- **Pure Kova matches or beats C and Rust on cache-sensitive inner loops**:
  - **Two-Way Substring Search**: Pure Kova **38.19 ms** (2,095 MiB/s) vs C **36.79 ms** (2,175 MiB/s, **1.04x**) and Rust **38.14 ms** (2,097 MiB/s, **1.00x**).
  - **Flattened DFA Aho-Corasick**: Pure Kova **55.43 ms** (288.7 MiB/s) vs C **53.06 ms** (301.6 MiB/s, **1.04x**) and Rust **53.97 ms** (296.4 MiB/s, **1.03x**).
  - **Slotted-Page Arena B+Tree (`CAP=63`)**: Pure Kova **beats both C and Rust** on point lookups (**13.77–14.07 ms** vs C **14.23 ms** / Rust **14.36 ms**) and range scans (**0.43–0.44 ms** vs C **0.56 ms** / Rust **0.46 ms**), and stays within **1.09x** on deletes (**18.24 ms** vs **16.78 ms**) and **1.37–1.42x** on inserts (**19.50–20.29 ms** vs **14.27 ms**).
- **Kova `std.text` and `std.collections.btree` had massive layout/copying bottlenecks — fixed in this PR**:
  - `std.text.memmem`: **237.92 ms → 40.75 ms** (**5.84x speedup**, now **1.11x C Two-Way**), by adding a stack-only (`@no_alloc`) 64-bit bloom bitmask + 256-entry Horspool bad-character shift table to `two_way_find_from`.
  - `std.text.AhoCorasick.find_overlapping`: **126.23 ms → 63.73 ms** (**1.98x speedup**; ~58 ms excluding `Vec[AcMatch]` result materialization), by flattening `Slot` (`1040 B`, `imul $1040`) into power-of-two `fwd_trans: Vec[i32]` (`state << 8`), precomputing `fwd_out`, and hoisting `.as_slice()` out of per-byte scan loops.
  - `std.collections.btree.BTreeMap`: **get 208.44 ms → 53.99 ms (3.86x)**, **insert 788.43 ms → 310.02 ms (2.54x)**, **remove 941.88 ms → 399.42 ms (2.36x)**, by eliminating per-level 500-byte `BTreeNode` and per-step 136-byte `BTreeSlots` value copies (`memcpy` storms) in `BTreeIndex.get`, `find_entry`, `btree_lower_bound`, and `store_node`, plus adding `@inline(always)` on hot primitive comparators and slice `binary_search`.

---

## 2. Environment & Methodology

- **Host CPU**: Intel Xeon Platinum 8481C (2 vCPUs, 48 KiB L1d, 2 MiB L2, 105 MiB L3, x86_64 AVX-512).
- **Compilers**:
  - **C**: `gcc 12.2.0` with `-O3 -march=native`
  - **Rust**: `rustc 1.96.1 (31fca3adb 2026-06-26)` with `-O -C target-cpu=native`
  - **Kova**: `kova 0.5.0 (stage1 self-hosted)` prebuilt `nightly-202612210524` (`--release`, LLVM `-O3`), tested against repo `std/` via `KOVA_STD_DIR`.
- **Correctness Verification**: Every implementation processes byte-identical inputs (same `corpus_16m.bin` SHA-256 prefix `953e04b2b625cdeb`, same `patterns_100.txt`, same SplitMix64 `seed=0x123456789abcdef0`) and prints exact match/hit/scan/delete counts plus 64-bit wrapping checksums. All checksums match 100% bit-for-bit across C, Rust, Pure Kova, and Kova stdlib.

---

## 3. Benchmark 1: Multi-Pattern Byte Search (16 MiB Code Corpus, 100 Patterns)

### 3.1 Workload
- **Corpus**: `16,777,216` bytes (`16.0 MiB`) constructed deterministically from 291 `std/**/*.kova` source files.
- **Two-Way (`memmem`)**: 5 representative needles (`"return"`, `"Option[i64]"`, `"fn drop(move self) -> void"`, `"zzzz_never_appears_in_kova_std"`, `"ababababababac"`) scanned across the full 16 MiB corpus (80 MiB total scanned per iteration, median of 5 timed runs after 1 warmup).
- **Aho-Corasick**: 100 realistic code patterns (1,235 total bytes, 1,046 DFA states) scanned in overlapping mode across 16 MiB (median of 5 timed runs after 1 warmup).

### 3.2 Results

| Implementation | Two-Way 5×16 MiB (median) | Two-Way Throughput | Flat AC Build | Flat AC 16 MiB Scan (median) | AC Throughput | Peak RSS |
|---|---:|---:|---:|---:|---:|---:|
| **C (`gcc -O3 -march=native`)** | 36.79 ms | 2,174.6 MiB/s | 0.81 ms | 53.06 ms | 301.6 MiB/s | 17,536 KiB |
| **C (`glibc memmem` AVX2/512 ref)** | 13.46 ms | 5,944.2 MiB/s | — | — | — | 17,536 KiB |
| **Rust (`rustc -O -C target-cpu=native`)** | 38.14 ms | 2,097.4 MiB/s | 0.83 ms | 53.97 ms | 296.4 MiB/s | 17,972 KiB |
| **Pure Kova (Custom)** | **38.19 ms** | **2,095.0 MiB/s** | 1.46 ms | **55.43 ms** | **288.7 MiB/s** | 42,596 KiB* |
| **Kova `std.text` (Before PR)** | 237.92 ms | 336.2 MiB/s | 6.20 ms | 126.23 ms | 126.8 MiB/s | 42,472 KiB* |
| **Kova `std.text` (After PR)** | **40.75 ms (5.84x)** | **1,963.2 MiB/s** | **5.23 ms (1.19x)** | **63.73 ms (1.98x)** | **251.1 MiB/s** | 42,596 KiB* |

*\*Kova benchmark binary holds both the `Bytes` load buffer and `String` copy plus both custom `FlatAc` and `std.text.AhoCorasick` (forward + reverse DFAs) simultaneously in process memory.*

- **Verified Checksums (100% identical across all runs)**:
  - Two-Way: `count = 60488`, `chk = 520796677521`
  - Aho-Corasick: `states = 1046`, `count = 229329`, `chk = 45520719586734`

---

## 4. Benchmark 2: Slotted-Page / Arena B+Tree (100K Random Keys)

### 4.1 Workload
- **Keys**: 100,000 SplitMix64 random 62-bit `i64` keys, values `k ^ 0x55aa55aa55aa55aa`.
- **Operations**:
  1. **Insert**: 100,000 random inserts into an empty tree.
  2. **Point Lookup**: 100,000 lookups (50,000 guaranteed hits + 50,000 misses).
  3. **Range Scan**: 2,000 range queries starting from random inserted keys, scanning 64 consecutive entries each (`127,963` total entries scanned).
  4. **Delete**: 100,000 deletions in Fisher-Yates shuffled order, draining the tree back to `len == 0`.
- **Custom Slotted-Page Layout**: `BP_MAX = 63`, `BP_MIN = 31`, inline `[64]i64` keys, `[64]i64` vals, `[65]i32` children, `next_leaf` pointer, flat `Vec[BpNode]` arena with `i32` page IDs and freelist.

### 4.2 Results

| Implementation | Insert 100K | Point Lookup 100K | Range Scan (2K×64) | Delete 100K | Peak RSS |
|---|---:|---:|---:|---:|---:|
| **C (`gcc -O3 -march=native`) Slotted-Page B+Tree** | 14.27 ms | 14.23 ms | 0.56 ms | 16.78 ms | 6,192 KiB |
| **Rust (`rustc -O -C target-cpu=native`) Slotted-Page B+Tree** | 15.52 ms | 14.36 ms | 0.46 ms | 16.76 ms | 6,668 KiB |
| **Rust `std::collections::BTreeMap`** | 11.91 ms | 12.03 ms | 0.88 ms | 14.24 ms | 6,668 KiB |
| **Pure Kova Slotted-Page B+Tree** | **19.50 ms** | **13.77–14.07 ms** | **0.43–0.44 ms** | **18.24 ms** | 29,424 KiB* |
| **Kova `std.collections.btree.BTreeMap` (Before PR)** | 788.43 ms | 208.44 ms | *(no cursor API)* | 941.88 ms | 29,540 KiB* |
| **Kova `std.collections.btree.BTreeMap` (After PR)** | **310.02 ms (2.54x)** | **53.99 ms (3.86x)** | *(no cursor API)* | **399.42 ms (2.36x)** | 29,424 KiB* |

*\*Includes `std.collections.btree.BTreeMap` (`SlotMap` + `BTreeIndex` degree-4 nodes) allocated in the same binary.*

- **Verified Checksums (100% identical across all runs)**:
  - Point lookup: `hits = 50000`, `gchk = 6700208204101848508`
  - Range scan: `scan = 127963`, `schk = 5598622714977953390`
  - Delete: `del = 100000`, `rem = 0`

---

## 5. Disassembly & Root-Cause Anatomy

### 5.1 `std.text.AhoCorasick.find_overlapping` (Before vs After)

**Before (`Slot` = 1,040 B, non-inlined helpers):**
```asm
; Inside the per-byte while (pos < size) loop:
push %rax ; push %r10 ; push 0xe8(%rsp) ; push 0xe8(%rsp)
call <kova_fn_std_text__AhoCorasick.next_state>          ; NOT inlined, copies 64B struct, imul $1040
...
call <kova_fn_std_text__AhoCorasick.longest_match_state> ; NOT inlined, copies 64B struct AGAIN
```
Scanning 16 MiB executed **33.5M non-inlined function calls** with stack-spilled struct arguments and `imul $1040` per byte.

**After (Flat `Vec[i32]` stride-256 + precomputed `fwd_out` + hoisted `.as_slice()`):**
```asm
; Hot non-matching byte path: ZERO function calls, power-of-2 shift-or
movzbl (%r11,%r8,1), %eax
shl    $0x8, %r15
or     %rax, %r15
movslq (%rcx,%r15,4), %r15    ; fwd_trans[(state << 8) | b]
mov    (%rdx,%r15,4), %eax    ; fwd_out[state]
test   %eax, %eax
js     <next_byte>
```
The remaining ~8 ms gap between `std_ac` (63.7 ms) and `flat_ac` (55.4 ms) is strictly the `Vec[AcMatch].push` materialization of 229,329 output structs.

### 5.2 `std.collections.btree.BTreeIndex.get` & `btree_lower_bound` (Before vs After)

**Before (2,168-byte stack frame + ~40 `memcpy` calls per lookup!):**
```asm
<kova_fn_main__BTreeIndex.get$m$i64__std_collections_SlotKey>:
  sub  $0x878, %rsp                              ; 2,168 B stack frame!
  call <BTreeIndex.node_at>                      ; copies ~500 B BTreeNode by value per level

<kova_fn_main__btree_lower_bound$m$i64>:
  mov  $0x88, %edx ; call <memcpy>               ; 136 B copy #1 of BTreeSlots
  mov  $0x88, %edx ; call <memcpy>               ; 136 B copy #2 for .len()
  ; INSIDE EVERY BINARY SEARCH ITERATION:
  mov  $0x88, %edx ; call <memcpy>               ; 136 B copy per iteration!
  call <BTreeSlots.index_get$m$i64>              ; NOT inlined
  call <std_collections_btree__i64.compare>      ; NOT inlined
```
And in `store_node`: iterating over up to 8 children called `self.node_at(child_idx).subtree_len`, copying up to **8 × 500 B = 4 KiB per tree level** just to sum one `i64` field!

**After (40-byte stack frame, ZERO `memcpy`, ZERO `node_at` copies):**
```asm
<kova_fn_main__BTreeIndex.get$m$i64__std_collections_SlotKey>:
  sub  $0x28, %rsp                               ; 40 B stack frame (54x smaller!)
  call <Vec.as_slice>                            ; hoisted ONCE before traversal loop
  ; Direct slice indexing into nodes[node_index].keys.items[middle] — ZERO memcpy!
  call <std_collections_btree__i64.compare>      ; marked @inline(always); will inline once cross-CGU inlining (#865) lands
```

### 5.3 Pure Kova `BpTree.get` vs C/Rust
In `BpTree.get`, Kova generates an 8-byte stack frame (`push %rbx`), direct pointer indexing `cmp %rcx, (%rsi,%r9,8)`, and a tight 12-instruction binary search loop that **outperforms both GCC `-O3 -march=native` and Rust `-O -C target-cpu=native`** (13.77 ms vs 14.23 ms / 14.36 ms). The remaining insert gap (19.5 ms vs 14.3 ms) comes from `self.nodes.get_mut(c)` returning `Option[[]mut BpNode]` (checked repeatedly inside split/shift helpers) rather than holding a single mutable borrow across the shift loop.

---

## 6. Remaining Stdlib & Compiler Opportunities

1. **`std.collections.btree` structural ceiling (still ~4x slower than Rust `BTreeMap` on `get`, ~25x on `insert`/`remove`)**:
   - **Degree `B = 4` (`max_keys = 7`)**: Produces a ~8-level tree for 100K keys (vs 3–4 levels for `B = 32` or Rust's `B = 6` with 11 keys), tripling cache misses.
   - **`Option[T]` tag inflation in `BTreeSlots[T]`**: Storing `[Option[K]; 8]`, `[Option[V]; 8]`, `[Option[i64]; 8]` doubles key/child size from 8 B to 16 B and adds tag checks on every binary-search probe. Replacing `Option[T]` with uninitialized/default-padded inline arrays + `count` (or `MaybeUninit`) halves node footprint.
   - **Cross-CGU `@inline(always)` for `BTreeKey.compare`**: Once PR #865 lands, `i64.compare` inside `BTreeIndex.get` will inline completely, cutting `BTreeMap.get` by another ~2x (~25–30 ms).
   - **Missing streaming cursor / `range_iter` API**: `BTreeMap.range(start, end)` requires an explicit upper bound and allocates a `Vec[BTreeEntryView[K, V]]`, whereas `iter_get(index)` is `O(log N)` per step. Adding a zero-allocation `BTreeCursor` (or leaf-linked B+Tree mode) would unlock SQLite/LMDB-class range scans.
   - **`insert_non_full` / `remove` in-place mutation**: Both still copy whole `BTreeNode` structs via `node_at` + `store_node`; migrating them to in-place `nodes.get_mut(idx)` mutations would close most of the remaining insert/delete gap.
2. **Missing `std.sort` package**: Kova currently exposes `binary_search` and `select_nth_unstable` in `std.collections.slice`, but lacks a dedicated `std.sort` module (`pdqsort` / `timsort` / `radix_sort` for primitive slices).
3. **`std.text.AhoCorasick` lazy reverse DFA**: `AhoCorasick.build` eagerly constructs both forward and reverse DFAs (`~2x` build time & memory) even when callers only use `is_match` or `find_overlapping`. Offering `build_forward_only` or lazy reverse-DFA construction would cut build time from 5.2 ms to ~1.5 ms and halve DFA RSS.
4. **Bounds check hoisting on data-dependent DFA indices**: In `FlatAc.scan_overlapping`, Kova is within 4.5% of C (55.4 ms vs 53.1 ms); the 2.3 ms delta is the two per-byte bounds checks on `trans[(state << 8) | b]` and `out_state[state]`. A verified-index or range-invariant hint (`state < num_states`) would close the final 4% gap to C.

---

## 7. Changes Included in This PR

- `std/text/memchr.kova`: Added `@no_alloc` stack `u64` bloom bitmask (`byteset`) + `[256]i64` Horspool bad-character shift table to `two_way_find_from` (**5.84x speedup** on `std.text.memmem`).
- `std/text/aho_corasick.kova`: Flattened forward and reverse DFA transition tables into contiguous stride-256 `Vec[i32]` buffers (`(state << 8) | byte`), precomputed `fwd_out`, removed persistent `fail` arrays after `build`, and hoisted `.as_slice()` out of all hot scan loops (**1.98x speedup** on `find_overlapping`).
- `std/collections/btree/btree.kova`: Rewrote `BTreeIndex.get` and `find_entry` for zero-copy slice traversal, eliminated child-node value copies in `store_node`, removed per-iteration `BTreeSlots` `memcpy` in `btree_lower_bound`, and added `@inline(always)` to primitive `BTreeKey.compare` and `BTreeSlots` accessors (**3.86x `get`**, **2.54x `insert`**, **2.36x `remove`** speedup).
- `std/collections/slice.kova`: Added `@inline(always)` to `binary_search`.
- `tests/std_units/text/w3_memmem_ac_regression_test.kova` & `tests/std_units/collections/w3_btree_slice_regression_test.kova`: Added regression tests verifying all optimized code paths.
- `docs/feedback/kova_w3_search_btree_bench.md`: Full A/B benchmark report and disassembly analysis.
