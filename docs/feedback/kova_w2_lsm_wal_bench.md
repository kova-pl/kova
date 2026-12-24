# Wave 2 Cross-Language Benchmark Report: `kova-w2-lsm-wal-bench`

## 1. Executive Summary

This report documents the Wave 2 storage-engine cross-language benchmark (`kova-w2-lsm-wal-bench`), comparing a pure Kova LSM-Tree + WAL storage engine against byte- and result-identical reference implementations in C (`gcc -O3 -march=native`) and Rust (`rustc -O`) on the same machine, using `kova-pl/kova@main` (`99571c5`).

Deep profiling of LLVM IR, x86-64 disassembly, Peak RSS, and runtime behavior uncovered **three real, high-impact compiler/runtime/stdlib bugs**, all fixed and regression-tested in this PR:

1. **Compiler LLVM Backend (`pir_lower_agg.cpp`, `llvm_bridge.cpp`) — `const` Array Stack Re-Materialization in Hot Loops**: Indexing a module-level `const` array (e.g., `CRC32_TABLE: [256]u32`) called `@...__kova_const_*` via `sret` and emitted **32 AVX2 `<8 x i32>` stack stores (1,024 bytes written to stack per byte processed)** inside the hot loop. Promoting constant `CBPIR_OP_ARRAY_LIT` / `CBPIR_OP_ARRAY_GET` and constant `__kova_const_*` `sret` getters to `private unnamed_addr constant` `.rodata` globals (and folding read-only `alloca` + `memcpy` chains) reduced the CRC32 inner loop to **7 x86-64 instructions/byte** with zero bounds checks in the loop, accelerating SSTable 50K lookups by **5.48×** (`3,049.05 ms → 555.95 ms`, **1.02× of `gcc -O3 -march=native`**), WAL recovery by **4.84×**, and WAL writes by **3.38×**.
2. **Runtime `std.fs` (`runtime/native/kova_pal_fs.c`) — Complete File I/O Failure on Linux `overlayfs`**: `runtime/fs/{beneath,stream}.kova` compared `fstat().st_dev != root.device` for mount confinement. On Linux `overlayfs` (Docker/Kubernetes/CI containers), directories report an anonymous overlay `st_dev` (`0:42`) while regular files report the underlying upper/lower layer `st_dev` (`0:43`), causing **every** `File.open` and `write_bytes` call to fail with `FsErr.PermissionDenied` while leaving 0-byte orphan files behind. Switching Linux confinement identity in `kova_pal_fs.c`'s `pal_fs_stat` hook to `statx(STATX_MNT_ID)` (with graceful fallback to `st_dev`) resolves the bug with zero security regression (`mnt_id` is identical across overlayfs directories and files, while still blocking true mountpoint crossings).
3. **Stdlib `std.hash.crc` (`std/hash/crc.kova`) — Missing Zero-Alloc `[]u8` API & 42.8× Throughput Bug**: `std.hash.crc` only accepted `ByteString` (no `[]u8` slice API) and computed `CRC32_IEEE_TABLE` / `CRC32C_TABLE` via a parameterized `comptime fn` that failed to fold into `.rodata` across packages, taking **21.58 s** to hash 200 MiB. Adding `crc32_ieee_bytes`, `crc32c_bytes`, `Crc32IeeeState.update_bytes`, `Crc32cState.update_bytes`, and precomputed `.rodata` tables improved 200 MiB CRC32 throughput by **42.8×** (`21,582 ms → 504 ms`, ~400 MiB/s).

---

## 2. Environment & Benchmark Specification

- **Hardware**: Intel Xeon Platinum 8481C (x86_64, AVX2/AVX-512), 2 vCPU, 7.8 GiB RAM, Linux `overlayfs` (`/`).
- **Toolchains**:
  - **C**: `gcc 12.2.0` with `-O3 -march=native`
  - **Rust**: `rustc 1.100.0` with `-O`
  - **Kova**: `kova 0.5.0 (stage1 self-hosted)` built from `kova-pl/kova@main` (`99571c5`), compiled with `--release --cpu=native --obs=off`
- **Workloads** (`/tmp/kova-lsm-bench/lsm_bench.{c,rs,kova}`):
  1. **Arena-backed SkipList MemTable**: Flat contiguous `Vec[u32]` node arena + `Vec[u8]` KV byte arena (zero per-node heap allocations, `MAX_HEIGHT = 12`, branching factor 4). Benchmarks 100,000 random inserts (20B key `pXX:<16-hex>` + 32B value), 100,000 point lookups (50K hits / 50K misses), and 1,000 prefix range scans (10 rounds × 100 prefixes = 1,000,000 scanned entries).
  2. **Cache-Line Aligned Blocked Bloom Filter**: RocksDB-style 512-bit (64B = 8 × `u64`) blocks, 10 bits/key (`1,954` blocks = `125,056` bytes), Kirsch-Mitzenmacher double hashing (`k = 7` probes within a single cache line), Lemire fast range reduction. Benchmarks 100K inserts, 100K positive queries (0 false negatives), and 200K negative queries.
  3. **Prefix-Compressed 4 KiB Data Block SSTable + CRC32 WAL**:
     - Flushes the 100K sorted MemTable into 4 KiB LevelDB/RocksDB-format Data Blocks (`RESTART_INTERVAL = 16`, varint32 `shared`/`unshared`/`val_len`, restart offset array, trailing IEEE CRC32) + Index Block, writes `table_<lang>.sst` to disk, and executes 50,000 random point lookups (Index binary search → Data Block CRC32 verification → restart binary search → prefix decode).
     - Writes 100,000 CRC32-protected WAL records (`69 B/rec`, 64 KiB buffered I/O) to `wal_<lang>.log`, performs full recovery with per-record CRC32 verification, and validates crash recovery on both a mid-record torn tail (`99,995` records + `31` trailing bytes) and a 1-bit payload flip in record `#50,000`.

---

## 3. Byte-for-Byte & Result Parity Verification

All three implementations produce identical outputs, checksums, and on-disk binary files (`cmp` exit code 0):

| Verification Metric | C (`gcc -O3 -march=native`) | Rust (`rustc -O`) | Kova (`--release --cpu=native`) | Match |
| --- | --- | --- | --- | --- |
| SkipList Arena (`nodes` words / `kv` bytes) | `432,967` / `5,200,000` | `432,967` / `5,200,000` | `432,967` / `5,200,000` | Exact |
| SkipList 100K Get (`hits` / XOR cksum) | `50,000` / `f063fcbfeac3bd40` | `50,000` / `f063fcbfeac3bd40` | `50,000` / `f063fcbfeac3bd40` | Exact |
| SkipList 1K Prefix Scan count | `1,000,000` | `1,000,000` | `1,000,000` | Exact |
| Bloom Pos Hits / Neg FPs (FPR) | `100,000` / `2,274` (`1.1370%`) | `100,000` / `2,274` (`1.1370%`) | `100,000` / `2,274` (`1.1370%`) | Exact |
| Bloom Bit-Array CRC32 | `22b11776` | `22b11776` | `22b11776` | Exact |
| SSTable Blocks / Bytes / File CRC32 | `1,215` / `4,996,237` / `2cd6eb14` | `1,215` / `4,996,237` / `2cd6eb14` | `1,215` / `4,996,237` / `2cd6eb14` | `cmp` identical |
| SSTable 50K Lookups (`hits` / XOR cksum) | `25,000` / `512ccc2d0ef38289` | `25,000` / `512ccc2d0ef38289` | `25,000` / `512ccc2d0ef38289` | Exact |
| WAL Bytes / File CRC32 | `6,900,000` / `befb2a6e` | `6,900,000` / `befb2a6e` | `6,900,000` / `befb2a6e` | `cmp` identical |
| WAL Full / Torn-Tail / Bit-Flip Recovery | `100,000` / `99,995` / `50,000` | `100,000` / `99,995` / `50,000` | `100,000` / `99,995` / `50,000` | Exact |
| WAL Full Recovery Checksum | `4cecee2600c67a93` | `4cecee2600c67a93` | `4cecee2600c67a93` | Exact |

---

## 4. A/B Benchmark Results (Median of 3 Runs)

| Workload | C (`gcc -O3 -march=native`) | Rust (`rustc -O`) | Kova BEFORE | Kova AFTER | Kova AFTER / C | Kova Speedup |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| SkipList Insert (100K) | 45.61 ms | 45.58 ms | 61.57 ms | 61.42 ms | 1.35× | 1.00× |
| SkipList Point Get (100K) | 33.10 ms | 34.34 ms | 40.06 ms | 42.23 ms | 1.28× | 0.95× |
| SkipList Prefix Scan (1M entries) | 26.63 ms | 25.51 ms | 35.22 ms | 35.34 ms | 1.33× | 1.00× |
| Blocked Bloom Build (100K) | 1.01 ms | 1.03 ms | 1.82 ms | 2.04 ms | 2.02× | 0.89× |
| Blocked Bloom Pos Query (100K) | 0.97 ms | 0.99 ms | 1.73 ms | 1.95 ms | 2.01× | 0.89× |
| Blocked Bloom Neg Query (200K) | 4.15 ms | 4.07 ms | 6.62 ms | 7.01 ms | 1.69× | 0.94× |
| SSTable Build + Write (1,215 blks) | 33.71 ms | 23.42 ms | 104.89 ms | 46.11 ms | 1.37× | **2.27×** |
| **SSTable 50K Lookups (CRC32 + BSearch)** | **545.34 ms** | **541.09 ms** | **3,049.05 ms** | **555.95 ms** | **1.02×** | **5.48×** |
| **WAL Write (100K recs, 6.9 MiB)** | **28.28 ms** | **25.03 ms** | **102.43 ms** | **30.33 ms** | **1.07×** | **3.38×** |
| **WAL Recovery (100K recs, 6.9 MiB)** | **16.22 ms** | **16.66 ms** | **102.16 ms** | **21.09 ms** | **1.30×** | **4.84×** |
| `std.hash.crc32_ieee_bytes` (200 MiB) | — | — | 21,582.2 ms | 503.8 ms | — | **42.8×** |
| `std.hash.crc32c_bytes` (200 MiB) | — | — | 20,690.9 ms | 521.8 ms | — | **39.7×** |

### Compile Time & Peak RSS

| Metric | C (`gcc -O3 -march=native`) | Rust (`rustc -O`) | Kova (`--release --cpu=native`) |
| --- | ---: | ---: | ---: |
| Clean Build Wall Time | 0.92 s | 0.74 s | 1.84 s |
| Peak RSS | 37,744 KiB | 38,336 KiB | 50,788 KiB |

---

## 5. Root-Cause Analysis & Disassembly Evidence

### 5.1 Finding 1: `const` Array Stack Re-Materialization in Hot Loops

**Before**: Module-level `const CRC32_TABLE: [256]u32` was lowered as an `sret` getter `@kova_fn_main____kova_const_CRC32_TABLE(ptr sret([256 x i32]) %__dps.out)`. When indexed inside `crc32_ieee_slice`'s loop, LLVM inlined the getter and emitted **32 AVX2 `<8 x i32>` stores (1,024 bytes)** into `%arr.tmp` **on every loop iteration**:

```llvm
; BEFORE (inside while.body.1 / vector.body, executed once per byte!):
store <8 x i32> <i32 0, i32 1996959894, ...>, ptr %arr.tmp, align 4
store <8 x i32> <i32 249268274, ...>, ptr %arr.tmp+32, align 4
; ... 30 more 32-byte stores = 1,024 bytes/byte!
```

**Fix**:
- `compiler/backend/llvm/bridge/pir_lower_agg.cpp`: Construct `llvm::ConstantArray` directly for all-constant `CBPIR_OP_ARRAY_LIT`, and emit `private unnamed_addr constant` `.rodata` globals for constant `CBPIR_OP_ARRAY_GET`.
- `compiler/backend/llvm/bridge/llvm_bridge.cpp`: Add `promote_const_sret_getters(llvm::Module&)` which folds constant-store `__kova_const_*` `sret` getters into `private unnamed_addr constant` `.rodata` globals, rewrites the getter body to a single `memcpy` for mutable callers, and replaces strictly read-only `alloca` + `memcpy` chains with direct `.rodata` loads.

**After (actual x86-64 disassembly of `kova_fn_main__crc32_ieee_slice`)**:

```asm
14200: movzbl (%rdi,%rdx,1),%r8d
14205: xor    %al,%r8b
14208: shr    $0x8,%eax
1420b: movzbl %r8b,%r8d
1420f: xor    (%rsi,%r8,4),%eax
14213: inc    %rdx
14216: cmp    %rdx,%rcx
14219: jne    14200
```

Zero `alloca`, zero stack stores, and LLVM hoisted the slice bounds check completely out of the loop into the preheader (`llvm.usub.sat`).

### 5.2 Finding 2: Linux `overlayfs` `st_dev` Mismatch in `std.fs`

On Linux `overlayfs`, `stat` reports `Device: 0,42` for directories and `Device: 0,43` for regular files created in the same directory, while `statx(..., STATX_MNT_ID)` reports the exact same kernel mount ID (`stx_mnt_id = 235`) for both. Updating the Linux `pal_fs_stat` implementation in `runtime/native/kova_pal_fs.c` to populate `out->device` from `stx_mnt_id` on Linux (falling back to `st_dev` on older kernels or non-Linux targets) fixes `OsFs`, `File.open`, `BufFileWriter`, and `write_bytes` on all Linux container filesystems while keeping mountpoint-crossing confinement intact.

### 5.3 Finding 3: `std.hash.crc` Zero-Alloc Slice API & `.rodata` Tables

Added `@pure @no_alloc @no_suspend` slice APIs (`crc32_ieee_bytes`, `crc32c_bytes`, `Crc32IeeeState.update_bytes`, `Crc32cState.update_bytes`) and replaced the parameterized `comptime fn crc32_table(poly)` with precomputed literal `[256]u32` tables so `std.hash` emits directly into `.rodata` across CGUs.

---

## 6. Remaining Opportunities (Follow-Up)

1. **Multi-Offset Bounds Check Coalescing (`BlockedBloom` 2.0× gap)**: `get_u64_le(src, off)` performs 8 sequential byte reads (`off..off+7`), emitting checked `llvm.sadd.with.overflow.i64` + 8 individual bounds checks per 8-byte load. Adding a native `std.bytes.read_u64_le_slice(src: []u8, off: i64)` primitive with a single upfront `off + 8 <= src.len()` check (or compiler coalescing) will collapse 8 byte loads into a single unaligned `movq`.
2. **PIR Auto-BCE for `while` Loops**: `--prove-stats` reported `bounds=0 overflow=6` across the engine because PIR auto-BCE currently targets `for i in 0..n` loops rather than `while i < end` loops (LLVM still hoisted simple cases, but explicit PIR bounds elimination would reduce IR size and help multi-index loops).
3. **Peak RSS (+12.4 MiB vs C)**: Kova's baseline Peak RSS (`50.8 MiB` vs `37.7 MiB` C / `38.3 MiB` Rust) reflects runtime slab preallocation and `Vec` growth overhead.
