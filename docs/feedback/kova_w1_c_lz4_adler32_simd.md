# Wave 1 Shard `kova-w1-c`: LZ4 / Adler-32 / xxHash3 / CRC32 Auto-Vectorization & SIMD A/B Report

## 1. Environment & Build Provenance

- **Repository & Commit**: `kova-pl/kova@main` commit `17bc91a` (`feat(std,compiler): core stdlib protocols, Arc/OnceLock, collection/int helpers, and syntax paper-cuts (#851)`), including `#846` (CPU profiles & `<N x T>` SIMD), `#847` (`wrapping_*` arith), `#855` (`std.bytes`), and `#857` (loop induction auto-BCE & `--opt-remarks=vec`).
  - *Note on `nightly`*: The published `nightly` release tag (`7ac44dc7`, 2026-12-21) predates `#843-#857`; therefore all measurements were executed with a freshly bootstrapped `kova 0.5.0 (stage1 self-hosted)` compiler built from `17bc91a` against the cached LLVM 23.1.6 static musl SDK.
- **C Reference Compiler**: Clang 23.1.6 (same LLVM 23.1.6 backend as Kova) + system `zlib` (`1:1.2.13.dfsg-1+deb12u1`).
- **Host Hardware**: Linux `x86_64` (`6.12.105+`), 2 vCPUs (`Intel(R) Xeon(R) Platinum 8481C`, AVX2 + AVX-512F/BW/VL/VNNI + BMI1/BMI2 + FMA), 7.8 GiB RAM.
- **Test Corpus**: Deterministic 1 MiB (`1,048,576` bytes) mixed JSON / Kova source / structured log / 20% pseudo-random binary payload (`/tmp/kova-compress-bench/corpus_1m.bin`), shared identically by C and Kova.
- **Methodology**: 3 warmup iterations + 15 timed runs per kernel, reporting **median latency (ms)** and **throughput (MiB/s)**; C timing loop guarded with `__asm__ volatile("" : "+r"(data) : : "memory")` to prevent LLVM LICM pure-call hoisting.

---

## 2. Byte-Identical Correctness & Interoperability Verification

Every Kova kernel was verified bit-for-bit against the C `-O3` / `zlib` reference on the 1 MiB corpus:

| Algorithm | Reference (C `-O3` / `zlib`) | Pure Kova (`--release --cpu=native`) | Status |
|---|---|---|---|
| **Adler-32** | `0x2775de60` (`zlib.adler32`) | `0x2775de60` (all 5 variants + patched `std.compress.adler32_slice`) | **Bit-identical** |
| **CRC32 (IEEE)** | `0xd433f58c` (`zlib.crc32`) | `0xd433f58c` (1-byte & Slice-by-8) | **Bit-identical** |
| **XXH64 (seed=0)** | `0x0e1cc7baea09ea2e` | `0x0e1cc7baea09ea2e` | **Bit-identical** |
| **XXH3_64bits** | `0x5d93aff7e8c1a4e6` | `0x5d93aff7e8c1a4e6` (scalar & `u64x4` SIMD) | **Bit-identical** |
| **LZ4 Block Compress** | `178,118` B (5.89x ratio) | `178,118` B (`cmp -s corpus_1m.lz4_c corpus_1m.lz4_kova` == 0) | **100% Byte-identical stream** |
| **LZ4 Block Decompress** | `1,048,576` B (`xxh64 = 0x0e1cc7baea09ea2e`) | C→Kova & Kova→C cross-decompression both match `corpus_1m.bin` | **100% Byte-identical round-trip** |

---

## 3. Same-Machine A/B Throughput Benchmarks (1 MiB Corpus, Median of 15 Runs)

### 3.1 Adler-32 Progression (Solving the `git-kova` Bottleneck)

| Implementation | `--release` (x86-64) | `--release --cpu=native` | vs. Kova Stdlib Before | vs. System `zlib` | Hot-Loop Vectorization / Traps |
|---|---:|---:|---:|---:|---|
| **Kova `std.compress.adler32_slice` (Before)** | 3.434 ms (291.2 MiB/s) | 3.426 ms (291.8 MiB/s) | 1.0x | 0.10x | Per-byte `% 65521` + checked `+` (`jb`/`jo`) |
| **Kova `checked_nmax` (NMAX=5552, checked `+`)** | 0.504 ms (1,985.3 MiB/s) | 0.503 ms (1,988.0 MiB/s) | 6.8x | 0.71x | Auto-BCE active, but per-byte `jb` traps remain |
| **Kova `wrapping_bce` (NMAX=5552, `wrapping_add`)** | 0.343 ms (2,914.5 MiB/s) | 0.338 ms (2,954.3 MiB/s) | 10.1x | 1.06x | Zero traps; 2nd-order `b += a` blocks auto-vec |
| **Kova `simd_u32x8` (`load_u8x16` + lane extract)** | 0.759 ms (1,315.8 MiB/s) | 0.837 ms (1,193.3 MiB/s) | 4.1x | 0.43x | Bottlenecked by missing `zext` / widening in `std.simd` |
| **Kova `std.compress.adler32_slice` (After, decoupled)** | **0.192 ms (5,208.7 MiB/s)** | **0.097 ms (10,352.0 MiB/s)** | **35.5x** | **3.72x** | **Vectorized (`vf=8, ic=4`), zero traps!** |
| C `zlib` `adler32()` (`-O3`) | 0.360 ms (2,782.0 MiB/s) | — | 9.5x | 1.00x | Scalar unrolled 16x |
| C `c_adler32_scalar` (Clang 23 `-O3`) | 0.380 ms (2,630.7 MiB/s) | 0.366 ms (2,734.3 MiB/s) | 9.4x | 0.98x | 2nd-order `b += a` recurrence |
| C `c_adler32_avx2` (`_mm256_sad_epu8` + `maddubs`) | — | 0.051 ms (19,746.9 MiB/s) | 67.7x | 7.10x | Hand-written AVX2 intrinsics roofline |

### 3.2 Full Suite A/B Comparison: Pure Kova vs. Clang 23 C `-O3`

> *Note*: Kova numbers below show both default multi-CGU (`kova build --release`) and single-CGU (`KOVA_CGU_COUNT=1`) to quantify `[KOVA-BUG-2]` (same-module `@inline(always)` not replicated across CGUs).

| Workload | Kova Default Multi-CGU (`--cpu=native`) | Kova `KOVA_CGU_COUNT=1` (`--release` x86-64) | Kova `KOVA_CGU_COUNT=1` (`--cpu=native`) | C Clang 23 `-O3` (x86-64) | C Clang 23 `-O3 -march=native` |
|---|---:|---:|---:|---:|---:|
| **Adler-32 (Patched stdlib)** | 10,352.0 MiB/s | 5,208.7 MiB/s | **10,352.0 MiB/s** | 2,782.0 MiB/s (`zlib`) | 19,746.9 MiB/s (`avx2`) |
| **CRC32 IEEE (1-byte, hoisted)** | 372.6 MiB/s | 377.7 MiB/s | 378.8 MiB/s | — | — |
| **CRC32 IEEE (Slice-by-8, hoisted)** | 1,447.9 MiB/s | **1,525.1 MiB/s** | 1,454.8 MiB/s | 737.9 MiB/s (`sb8`) / 2,144.7 (`zlib`) | 4,258.5 MiB/s (`zlib`) |
| **XXH64** | 1,336.8 MiB/s *(bug #2)* | **12,114.6 MiB/s** | **11,719.0 MiB/s** | 11,104.5 MiB/s | 5,525.0–11,104.5 MiB/s |
| **XXH3_64 (scalar)** | 1,625.6 MiB/s | 2,421.3 MiB/s | 1,622.2 MiB/s | 19,683.5 MiB/s | 19,279.6 MiB/s |
| **XXH3_64 (SIMD `u64x4`)** | 2,366.3 MiB/s *(bug #2)* | **6,546.5 MiB/s** | **6,345.0 MiB/s** | — | 38,844.3 MiB/s (`avx2`) |
| **LZ4 Block Compress (stdlib)** | 596.0 MiB/s | 593.2 MiB/s | **730.8 MiB/s** | 509.7 MiB/s | 836.1 MiB/s |
| **LZ4 Block Compress (opt, C-identical)** | 451.7 MiB/s | 309.7 MiB/s | 579.6 MiB/s | 509.7 MiB/s | 836.1 MiB/s |
| **LZ4 Block Decompress (stdlib)** | 608.0 MiB/s | 535.5 MiB/s | 629.7 MiB/s | 5,627.6 MiB/s | 7,559.2 MiB/s |
| **LZ4 Block Decompress (opt, `u8x16`)** | 1,373.1 MiB/s | 1,403.7 MiB/s | **1,479.3 MiB/s** | 5,627.6 MiB/s | 7,559.2 MiB/s |

---

## 4. `--opt-remarks=vec` & Disassembly Verification

### 4.1 Adler-32: `checked_nmax` vs. `decoupled_autovec`

1. **`adler32_checked_nmax` (per-byte `jb` overflow traps confirmed in `llvm-objdump`)**:
   ```asm
   86d0: movzbl (%r10,%rbx), %ebp
   86d5: addl   %ebp, %ecx
   86d7: jb     0x872c <keel_fn_adler32_checked_nmax+0xec>
   86d9: addl   %ecx, %eax
   86db: jb     0x872c <keel_fn_adler32_checked_nmax+0xec>
   ```
   `--opt-remarks=vec`: `missed: loop not vectorized: value that could not be identified as reduction is used outside the loop`.

2. **`adler32_decoupled_autovec` (pure scalar Kova -> AVX2/AVX-512VL 4x-interleaved `vf=8`, zero traps)**:
   By rewriting each `NMAX=5552` chunk as two independent 1st-order reductions:
   $$a_{\text{new}} = a + \sum_{i=0}^{L-1} d[i], \qquad b_{\text{new}} = b + L\cdot a + \sum_{i=0}^{L-1}(L - i)\cdot d[i]$$
   combined with `wrapping_add` / `wrapping_mul` / `wrapping_sub` and `for i in 0..slice.len()` auto-BCE (`#857`):
   - `--opt-remarks=vec`: `vec-remark: vectorized: vectorized loop (vectorization width: 8, interleaved count: 4)`
   - `llvm-objdump -d` hot loop (32 bytes/iter, zero bounds/overflow traps):
     ```asm
     9720: vpmovzxbd -0x18(%r12,%r13), %ymm16
     9728: vpmovzxbd -0x10(%r12,%r13), %ymm17
     9730: vpmovzxbd -0x8(%r12,%r13),  %ymm18
     9738: vpmovzxbd (%r12,%r13),      %ymm19
     973f: vpaddd    %ymm16, %ymm7,    %ymm7
     ...
     976f: vpmulld   %ymm16, %ymm20,   %ymm16
     9775: vpaddd    %ymm11, %ymm16,   %ymm11
     ```

### 4.2 XXH3_64 (`u64x4` SIMD)
Under `KOVA_CGU_COUNT=1 --cpu=native`, `llvm-objdump` confirms true 256-bit AVX2 lowering of `<4 x i64>` SIMD ops:
```asm
155f8: vpxor    -0x38(%r13), %ymm8, %ymm8
155fe: vpsrlq   $0x20, %ymm8, %ymm9
15604: vpmuludq %ymm9, %ymm8, %ymm8
15625: vpaddq   %ymm4, %ymm0, %ymm0
15629: vpaddq   %ymm0, %ymm8, %ymm0
```
Remaining gap vs. C AVX2 (6.35 GiB/s vs. 38.8 GiB/s) is caused by per-lane scalar `load_u64_le_fast` + `vpunpcklqdq`/`vinserti128` packing instead of unaligned 256-bit vector byte loads (see `[KOVA-BUG-3]`).

---

## 5. `[KOVA-BUG]` Findings & Minimal Reproducers

### `[KOVA-BUG-1]` (P0): `const X: [N]T = comptime f()` Re-Evaluated at Runtime + Stack `memcpy` at Every Use Site

- **Observed Behavior**: Indexing a module-level `const` fixed array initialized with `comptime` (`const CRC32_T0: [256]u32 = comptime make_crc32_t0()`) inside a loop does **not** emit a static `.rodata` global. Instead, every use site emits a runtime `callq` to the `comptime` initializer function followed by a full stack `memcpy` (`1024` B for `[256]u32`, `8192` B × 8 = `64 KiB` per 8 input bytes for `[8][256]u32`).
- **Measured Impact**: `kova_crc32_byte` dropped from **378.8 MiB/s** (hoisted) to **19.5 MiB/s** (**19.4x slowdown**); `kova_crc32_sb8` slowed down **>1000x**. `std/hash/crc.kova` is also affected (recomputes `crc32_table` on every `crc32_ieee()` call).
- **Disassembly Proof (`keel_fn_kova_crc32_byte`, `--release --cpu=native`)**:
  ```asm
  11b3b: callq 0xf1e0  <keel_fn_make_crc32_t0>   ; recomputed on EVERY byte!
  11b40: movl  $0x400, %edx
  11b4d: callq 0x1fa10 <memcpy@plt>              ; 1024-byte stack copy on EVERY byte!
  ```
- **Minimal Reproducer**:
  ```kova
  comptime fn make_table() -> [256]u32 {
      let mut t: [256]u32 = [0; 256]
      let mut i: u32 = 0
      while i < 256 { t[builtin.to[i64](i)] = i ^ 0xedb88320; i += 1 }
      return t
  }
  const TABLE: [256]u32 = comptime make_table()

  @inline(.never)
  fn sum_table(data: []u8) -> u32 {
      let mut acc: u32 = 0
      for i in 0..data.len() {
          acc = acc.wrapping_add(TABLE[builtin.to[i64](data[i])])
      }
      return acc
  }
  ```
- **Expected Fix**: Materialize `comptime`-evaluated `const` aggregates as `internal constant [...]` LLVM globals in `.rodata` and lower indexing directly to `getelementptr` on the global.

### `[KOVA-BUG-2]` (P0): Default Multi-CGU Partitioning Fails to Inline Same-Module `@inline(always)` Functions

- **Observed Behavior**: Under default `kova build --release` (multi-CGU), helper functions marked `@inline(always)` in the **same file** (`load_u64_le_fast`, `xxh64_round`, `rotl64`) are placed in a separate CGU from their callers (`kova_xxh64`, `kova_xxh3_64_simd_u64x4`) without copying their bodies into the caller's CGU, resulting in out-of-line `callq` instructions inside hot loops. Setting `KOVA_CGU_COUNT=1` restores full inlining.
- **Measured Impact**:
  - `kova_xxh64`: **1,336.8 MiB/s** (default multi-CGU) → **11,719.0 MiB/s** (`KOVA_CGU_COUNT=1`) — **8.8x regression**.
  - `kova_xxh3_64_simd_u64x4`: **2,366.3 MiB/s** → **6,345.0 MiB/s** — **2.7x regression**.
  - `kova_lz4_compress_stdlib`: **596.0 MiB/s** → **730.8 MiB/s** — **1.23x regression**.
- **Minimal Reproducer**:
  ```kova
  @inline(always)
  fn helper_round(acc: u64, x: u64) -> u64 {
      return acc.wrapping_add(x.wrapping_mul(14029467366897019727))
  }

  @inline(.never)
  fn hot_caller(data: []u64) -> u64 {
      let mut acc: u64 = 0
      for i in 0..data.len() { acc = helper_round(acc, data[i]) }
      return acc
  }
  ```
  Build with `kova build --release` (default CGUs) vs. `KOVA_CGU_COUNT=1 kova build --release` and inspect `llvm-objdump -d --disassemble-symbols=keel_fn_hot_caller`.
- **Expected Fix**: Replicate same-module `@inline(always)` definitions as `available_externally` (or `linkonce_odr`) into every CGU that references them, matching `#846`'s cross-module `@inline(always)` behavior.

### `[KOVA-BUG-3]` (P1): `std.simd` Missing Unaligned Byte-Slice Vector Loads, `u8x32`, and Lane Widening

- **Observed Behavior**: `std.simd` only provides `load_u64x4([]u64, off)` / `load_u32x8([]u32, off)` (requiring typed slices rather than `[]u8`), has no `u8x32`, and has no widening conversions (`zext_u8x16_to_u16x16` / `zext_u8x16_to_u32x8`). Writing manual SIMD over byte buffers (`[]u8`) forces element-wise scalar extraction (`[builtin.to[u32](v8[0]), ...]`), causing `adler32_simd_u32x8` (1,193 MiB/s) to run **8.7x slower** than pure scalar auto-vectorization (10,352 MiB/s) and capping `xxh3_64_simd_u64x4` at 6.35 GiB/s vs. C AVX2's 38.8 GiB/s.
- **Recommended Addition**: Add `load_u32x8_le_bytes([]u8, i64)`, `load_u64x4_le_bytes([]u8, i64)`, `u8x32`, and `zext` widening intrinsics to `std.simd`.

### `[KOVA-BUG-4]` (P2): `KOVA_NO_CACHE` vs. `KEEL_NO_CACHE` Env Var Mismatch

- **Observed Behavior**: `compiler/kova_query_build.kova:3206` checks `KOVA_NO_CACHE == "1"` and ignores `KEEL_NO_CACHE=1`. When running `KEEL_NO_CACHE=1 kova build --release` without `--opt-remarks=vec` in environments where `OsFs.read_bytes` cannot read `/tmp/kova-m22-o-.../cgu.o`, the build fails with `kova: error: cannot read /tmp/kova-m22-o-.../cgu.o`, whereas passing `KOVA_NO_CACHE=1` succeeds cleanly.

---

## 6. Stdlib Fix Included in This PR

- **`std/compress/types.kova`**:
  - Upgraded `adler32_slice` and `adler32_bytes` from per-byte `% 65521` + checked `+` (`291.8 MiB/s`) to decoupled `NMAX=5552` 1st-order reductions with `wrapping_*` arithmetic and `for i in 0..slice.len()` auto-BCE (`10,352.0 MiB/s` on `--cpu=native`, **35.5x speedup**, directly eliminating the `git-kova` zlib decompression Adler-32 bottleneck).
  - Added regression test `adler32_decoupled_nmax_test` verifying canonical vectors (`""`, `"Wikipedia"`, `"123456789"`) and worst-case all-`0xff` payloads across `NMAX - 1` (`5551`), `NMAX` (`5552`), `NMAX + 1` (`5553`), and `2*NMAX + 17` (`11121`) boundaries.
- **Verification**:
  - `KEEL_NO_CACHE=1 KOVA_NO_CACHE=1 kova test std/compress/types.kova` — **PASS**
  - `KEEL_NO_CACHE=1 KOVA_NO_CACHE=1 kova test std/compress/zlib.kova` — **PASS**
  - `KEEL_NO_CACHE=1 KOVA_NO_CACHE=1 kova test std/compress/lz4.kova` — **PASS**
  - `KEEL_NO_CACHE=1 KOVA_NO_CACHE=1 kova test tests/std_units/compress/lz4_simd_test.kova` — **PASS**
