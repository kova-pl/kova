# Kova Wave 1 (`kova-w1-b`): High-Performance Pure-Kova JSON vs. C `yyjson`, Rust `serde_json`, and Python `json`

## 1. Environment & Compiler Pin

- **Kova Compiler**: `kova 0.5.0 (stage1 self-hosted)` built from `kova-pl/kova@main` commit `17bc91af48d1c12b9694ceba83a94b453b0dde31` (includes `#843`–`#857` and `#851`, official CI artifact `linux-x64-build-ctest`, run `51500630284`, artifact `17734745754`).
  - *Note*: Self-hosting the compiler from source requires ~10 GiB RAM (`scripts/build_with_mem_budget.py`) and OOMs (`exit 137`) on this 7.8 GiB / 0-swap VM; stdlib (`std/`) edits were compiled and verified live via `KOVA_STD_DIR` / `KEEL_STD_DIR` with `KEEL_NO_CACHE=1`.
- **Hardware / OS**: Linux `6.12.105+` `x86_64`, 2 vCPU (AVX-512 capable), 7.8 GiB RAM.
- **Cross-Language Toolchains**:
  - **C `yyjson`**: single-file `ibireme/yyjson` (`master`), compiled with Clang 23.1.6 `-O3 -march=native`.
  - **Rust `serde_json`**: `serde_json 1.0.157` (`zmij 1.0.23`, `itoa 1.0.19`), compiled with `--release` (`opt-level = 3`, `lto = true`, `codegen-units = 1`, `RUSTFLAGS="-C target-cpu=native"`).
  - **Kova**: `--release --cpu native` (`KEEL_NO_CACHE=1`).
  - **Python**: CPython `3.11.2` stdlib `json`.

## 2. Datasets & Byte-Level Equivalence Verification

Three deterministic realistic datasets were generated in `/tmp/kova-json-bench/data/`:

| Dataset | Shape | Input Size | Compact Output | Objects | Arrays | Strings | Keys | Ints | Floats | Bools | Nulls | Decoded String Bytes | Wrapping `i64` Sum | `f64` Sum |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `twitter.json` | Nested objects, UTF-8 (CJK/Arabic/emoji), `\n`/`\"`/`\uXXXX`/surrogate pairs | 1,669,462 B (1.59 MiB) | 1,063,093 B | 5,202 | 5,201 | 15,126 | 39,661 | 12,455 | 1 | 5,850 | 4,277 | 746,808 | `7200815420159608898` | `0.087000` |
| `citm.json` | Deeply nested maps, large integer arrays, nulls | 2,677,292 B (2.55 MiB) | 985,872 B | 18,291 | 16,426 | 1,241 | 44,051 | 50,560 | 0 | 0 | 1,994 | 398,981 | `593622303719130` | `0.000000` |
| `canada.json` | GeoJSON MultiPolygon with 112,560 13-decimal `f64` coordinates | 2,097,786 B (2.00 MiB) | 2,097,786 B | 4 | 56,842 | 4 | 8 | 0 | 112,560 | 0 | 0 | 95 | `0` | `-2595787.882335` |

**Equivalence Verification**:
- All 4 engines (`yyjson`, `serde_json`, `kova_v3`, `python_json`) produced **bit-identical** structural counts, decoded UTF-8 byte lengths, wrapping 64-bit integer sums, and floating-point sums across all 3 datasets.
- Compact serialized output of `kova_v3` is **100% byte-for-byte identical** to both C `yyjson` and Python `json` on all 3 datasets (`twitter`: 1,063,093 B, `citm`: 985,872 B, `canada`: 2,097,786 B), and **100% semantically identical** to Rust `serde_json` (which sorts object keys via `BTreeMap`).
- All 41 RFC 8259 conformance tests (valid/invalid numbers, leading zeros, lone surrogates, surrogate pairs, unescaped control chars, trailing commas, trailing garbage, UTF-8 overlong/surrogate rejection) pass.

## 3. Same-Machine A/B Benchmark Results

All native timings are medians of **21 warm runs** after 5 warmups (`CLOCK_MONOTONIC` / `Instant.now()`), excluding file I/O. Python timings are medians of 11 warm runs after 3 warmups.

### 3.1 Parse Throughput (MiB/s, higher is better)

| Engine | `twitter` (ms / MiB/s) | `citm` (ms / MiB/s) | `canada` (ms / MiB/s) |
|---|---:|---:|---:|
| **C `yyjson`** (`-O3 -march=native`) | 1.749 ms / **910.3** | 2.825 ms / **903.9** | 2.028 ms / **986.3** |
| **Kova v3** (`std.simd.load_u8x16_at`, SoA flat tape) | 2.457 ms / **648.1** | 3.472 ms / **735.4** | 6.046 ms / **330.9** |
| **Kova v1** (`Option[u8x16]` load, byte `Vec.push`) | 3.444 ms / **462.3** | 3.869 ms / **659.9** | 5.289 ms / **378.2** |
| **Rust `serde_json`** (`--release -C target-cpu=native`) | 5.913 ms / **269.3** | 10.060 ms / **253.8** | 8.718 ms / **229.5** |
| **Python 3.11 `json`** | 7.220 ms / **220.5** | 10.046 ms / **254.2** | 23.525 ms / **85.0** |

**Key takeaway**: Pure-Kova flat-tape JSON (`kova_v3`) parses **2.41x faster than Rust `serde_json` on `twitter`**, **2.90x faster on `citm`**, and **1.44x faster on `canada`**, reaching **71%–81% of C `yyjson`** on string/object-heavy workloads.

### 3.2 Compact Serialize Throughput (MiB/s, higher is better)

| Engine | `twitter` (ms / MiB/s) | `citm` (ms / MiB/s) | `canada` (ms / MiB/s) |
|---|---:|---:|---:|
| **C `yyjson`** (`-O3 -march=native`) | 0.480 ms / **2112.7** | 0.527 ms / **1784.2** | 2.589 ms / **772.8** |
| **Rust `serde_json`** (`--release -C target-cpu=native`) | 1.307 ms / **775.8** | 1.469 ms / **640.2** | 3.227 ms / **619.9** |
| **Kova v3** (`extend_from_slice` + fast decimal `f64`) | 1.717 ms / **590.3** | 2.360 ms / **398.4** | 4.128 ms / **484.6** |
| **Kova v1** (byte `Vec.push` + `snprintf("%.17g")`) | 4.449 ms / **227.9** | 4.033 ms / **233.2** | 54.554 ms / **39.7** |
| **Python 3.11 `json`** | 13.722 ms / **73.9** | 12.549 ms / **74.9** | 50.202 ms / **39.9** |

**Key takeaway**: Replacing byte-by-byte `Vec.push` with `Vec.extend_from_slice` and replacing glibc `snprintf` with a pure-Kova verified decimal fast path improved Kova serialization by **2.59x on `twitter`**, **1.71x on `citm`**, and **12.2x on `canada`** (from 39.7 MiB/s to 484.6 MiB/s), while also producing shortest round-trip floats matching `yyjson` byte-for-byte.

### 3.3 `std.json` Before vs. After Stdlib Optimizations (Back-to-Back Same Machine)

| Benchmark | Before (ms / MiB/s) | After (ms / MiB/s) | Speedup |
|---|---:|---:|---:|
| `std.json.JsonCursor.skip_value` (`twitter`) | 4.385 ms / 363.1 | 3.660 ms / **435.0** | **1.20x (+19.8%)** |
| `std.json.JsonCursor.skip_value` (`citm`) | 7.366 ms / 346.6 | 5.814 ms / **439.2** | **1.27x (+26.7%)** |
| `std.json.JsonCursor.skip_value` (`canada`) | 12.732 ms / 157.1 | 5.662 ms / **353.3** | **2.25x (+124.9%)** |
| `std.json.JsonBuilder.elem_f64` (112,560 coords) | 69.470 ms / 30.5 | 33.537 ms / **62.0** | **2.03x (+103.3%)** |

## 4. Compiler IR, Assembly & `--opt-remarks=vec` Forensics

### 4.1 Discovery 1: `Option[u8x16]` and Branch-PHI Vector Scalarization (35+ insns vs. 1 `vmovdqu`)
Disassembling `kova_v1`'s `scan_plain_ascii` (which called `std.simd.load_u8x16(buf, pos) -> Option[u8x16]`) via `llvm-objdump -d` revealed that wrapping `<16 x i8>` in `Option[u8x16]` — or even merging two `u8x16` values across an `if` branch PHI (`load_u8x16_or`) — completely scalarizes the 128-bit vector load:

```asm
; BEFORE (std.simd.load_u8x16 -> Option[u8x16]):
d6b0: movzbl (%rdi,%rcx), %eax
d6b4: movl   %eax, 0x24(%rsp)
... (16 separate scalar byte loads + 4 stack spills!) ...
d72c: vmovd  %ebx, %xmm3
d730: vpinsrb $0x1, 0x1c(%rsp), %xmm3, %xmm3
... (15 vpinsrb instructions per 16-byte chunk!) ...
```

Adding single-return `std.simd.load_u8x16_at(buf, pos) -> u8x16` (no `Option`, no branch PHI) collapsed the entire inner loop into 7 AVX-512 instructions (LLVM 23 even fused `lt_u8x16(v, 32) | gt_u8x16(v, 127)` into a single signed `vpcmpltb`):

```asm
; AFTER (std.simd.load_u8x16_at -> u8x16):
b538: vmovdqu  (%rdi,%rcx), %xmm3
b53d: vpcmpeqb %xmm0, %xmm3, %k0
b543: vpcmpeqb %xmm1, %xmm3, %k1
b549: korw     %k1, %k0, %k0
b54d: vpcmpltb %xmm2, %xmm3, %k1
b554: kortestw %k0, %k1
b558: jne      hit
```

### 4.2 Discovery 2: `mut` Scalar Parameters Spill to Memory Every Iteration
In `kova_v1`/`kova_v2`, `fn scan_plain_ascii(buf: []u8, mut pos: i64)` passed `pos` by mutable pointer (`*mut i64` in `%rdx`), causing `movq %r10, (%rdx)` on every 16-byte loop iteration. Passing `start: i64` by value and declaring `let mut pos = start` locally eliminated the per-iteration store.

### 4.3 Discovery 3: `--prove-stats` & Residual Bounds/Overflow Checks in SIMD Loops
Compiling with `--prove-stats --opt-remarks=vec` reported:
- `prove-stats: traps_eliminated=3 bounds=1 overflow=2` across the entire 580-line parser.
- Inside `while pos + 16 <= n` (with `pos = pos.wrapping_add(16)`), `builtin.load_u8x16(buf, pos)` still emitted 3 redundant checks per iteration (`testq %rdx, %rdx; js`, `cmpq %rsi, %rcx; ja`, `subq $0x10, %rax; setb`) plus a checked overflow branch (`addq $0x20, %rcx; jno`) for `pos + 16`.
- `--opt-remarks=vec` showed expected missed auto-vectorization on early-exit scalar loops (parser state machines), while `std/io/io.kova` cleanly vectorized at width 32 interleaved 4.

### 4.4 Discovery 4: `std.json` Hot-Path Bottlenecks Fixed in This PR
1. **`std/simd/simd.kova`**: Added `load_<vec>_at` for all 11 SIMD vector types (`u8x16`, `u16x8`, `u16x16`, `u32x4`, `u32x8`, `u64x4`, `i32x4`, `i32x8`, `f32x4`, `f32x8`, `f64x4`), enabling safe bounds-checked single-instruction vector loads without `Option`/PHI scalarization.
2. **`std/json/builder.kova` (`json_push_f64`)**: Previously allocated a fresh heap buffer (`keel_buf_new()` / `keel_buf_free()`) and called `gcvt` on every single `f64`. Replaced with a pure-Kova exact-round-trip decimal fast path (using `JSON_DIGIT_PAIRS` and `keel_json_push_integer`) plus a stack `[64]u8` fallback buffer — **2.03x faster** with bit-exact binary64 round-trip parity.
3. **`std/json/cursor.kova` & `std/json/document.kova`**:
   - Added a non-whitespace first-byte fast path and `trailing_zeros_u64` jump in `json_cursor_ws`.
   - Replaced linear `j = 0..7` scan on SWAR hit in `json_unescaped_end` with `trailing_zeros_u64(stop) >> 3`.
   - Marked `json_scan_number` `@no_alloc @no_suspend @inline(always)` and tightened inner digit loops with direct `ptr_load[u8]` and unsigned `(b - 48) <= 9` range checks (**2.25x faster** on `canada.json`).

## 5. `[KOVA-BUG]` Minimal Reproducers for Follow-Up Compiler/Runtime Fixes

### `[KOVA-BUG-1]` f-string interpolation of a unit `enum` crashes CBPIR-to-LLVM-IR lowering
```kova
package main
enum MyErr { NotFound, Denied }
fn main() {
    let e = MyErr.Denied
    println(f"err={e}")
}
```
**Observed error** (`kova build` on `17bc91a`):
```text
kova: error: lower CBPIR to LLVM IR (bridge status 4): SExt only operates on integer
  %2 = sext %enum.MyErr %1 to i64, !dbg !10
```

### `[KOVA-BUG-2]` `Option[<N x T>]` and branch-PHI merges of SIMD vectors scalarize into per-lane loads + `vpinsrb`
```kova
package main
import std.simd.{load_u8x16, splat_u8x16, eq_u8x16, movemask_u8x16}
import std.bits.{trailing_zeros_u16}

pub fn scan(buf: []u8, start: i64) -> i64 {
    let mut pos = start
    let q = splat_u8x16(34)
    while pos + 16 <= buf.len() {
        if let Some(v) = load_u8x16(buf, pos) {
            let m = movemask_u8x16(eq_u8x16(v, q))
            if m != 0 { return pos + builtin.to[i64](trailing_zeros_u16(m)) }
            pos = pos.wrapping_add(16)
        } else { break }
    }
    return pos
}
```
**Observed codegen** (`--release --cpu native`): 16 scalar `movzbl` loads + 4 stack spills + 15 `vpinsrb` instructions per 16 bytes instead of 1 `vmovdqu`. Root cause: `Option[u8x16]` and `if`-merge PHIs on SIMD types lower as scalarized aggregates rather than `<16 x i8>` SSA values.

### `[KOVA-BUG-3]` Auto-BCE (`#857`) misses `while pos + 16 <= n` SIMD loops with `.wrapping_add(16)`
In the `scan_plain_ascii` loop (`while pos + 16 <= n { let v = load_u8x16_at(buf, pos); ... pos = pos.wrapping_add(16) }`), `--prove-stats` eliminates 0 bounds checks in the SIMD loop body, leaving 3 bounds checks (`pos < 0`, `pos > n`, `n - pos < 16`) and an overflow trap (`jo`) on `pos + 16` inside the hot loop.

### `[KOVA-BUG-4]` `std.json.json_valid(text)` exhausts default `MemManager` budget on ~1.6 MiB valid JSON
```kova
package main
import std.json.{json_valid}
// Calling json_valid(twitter_1_6_mib_string) traps with:
//   keel runtime trap: MemManager budget exceeded
```
**Root cause**: `std/json/format.kova:83` implements `json_valid(text)` via `json_document(text)`, which materializes a full linked-list `JsonData`/`JsonMember` DOM in the task arena without releasing it, rather than using a streaming validator with scoped duplicate-key checking.
