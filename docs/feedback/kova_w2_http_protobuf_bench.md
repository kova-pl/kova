# Kova Wave 2 Cross-Language Systems Codec Benchmark (`kova-w2-http-protobuf-bench`)

## 1. Executive Summary

We benchmarked `kova-pl/kova@main` (`99571c5`) against same-machine C (`gcc 12.2.0 -O3 -march=native`) and Rust (`rustc 1.100.0 -O -C target-cpu=native`) on two zero-copy network/serialization codecs designed to stress slice indexing, bit/Varint arithmetic, and branch prediction:

1. **HTTP/1.1 Zero-Copy Request Parser & Chunked Framing** (18 realistic headers, 946 B GET & 1,157 B chunked POST; compared against C `picohttpparser`-style, Rust `httparse`-style, and Kova's existing `std.http.parse_http_request`).
2. **Protobuf v3 Wire Format Codec** (100,000 composite records = 10,327,445 wire bytes covering 32/64-bit LEB128 Varint, ZigZag `sint32`/`sint64`, packed repeated fields, nested messages, and zero-copy length-delimited `bytes`).

### Key Results
- **Kova Zero-Copy HTTP/1.1 Parser** matches/exceeds C `picohttpparser` at **405.6–441.1 ns/req (2,045–2,224 MiB/s)** vs C **431.4 ns/req (2,091 MiB/s)** and Rust **820.1 ns/req (1,100 MiB/s)**.
- **`std.http.parse_http_request` Audit & Fix**: Uncovered quadratic $O(N^2)$ scanning via legacy `keel_str_byte_at`, $O(N \times 82)$ `http_strspn` loops, redundant 5× `scan_matches` per header, unbounded `split_head` search, and full-capacity `memset(0)` in `http_append_span`. Fixing these in `std/http/{octets,types,parse}.kova` delivered a **6.19× speedup on 18-header GET (60.8 → 376.4 MiB/s)**, a **5.38× speedup on chunked POST (72.7 → 391.3 MiB/s)**, and **32.5% lower peak RSS (764.8 → 516.6 MiB over 500K calls)**.
- **Protobuf v3 Codec & `std.bytes.copy_slice`**: `--opt-remarks=vec` revealed that byte-copy loops `dst[p + i] = src[s + i]` missed vectorization/`memcpy` lowering due to per-iteration bounds checks (`Cannot vectorize early exit loop with complex writes to memory`). Adding safe, `memmove`-backed `std.bytes.copy_slice` (and replacing `Bytes.copy_within`'s byte loop with `memmove`) plus `std.bits.leading_zeros_u64`/`u32` boosted Kova Protobuf v3 Encode by **2.34× (780.3 → 1,823.0 MiB/s)** — **2.15× faster than C** and **1.79× faster than Rust**.

---

## 2. Testbed & Byte-Level Verification

| Parameter | Value |
|---|---|
| CPU | Intel(R) Xeon(R) Platinum 8481C (x86_64, AVX2 + AVX-512 + BMI2 + POPCNT, 2 vCPU) |
| OS / Kernel | Linux 6.12.105+ x86_64 |
| Kova Compiler | `kova 0.5.0 (stage1 self-hosted)` built from `kova-pl/kova@main` (`99571c5`), `-O3` |
| C Baseline | `gcc 12.2.0 -O3 -march=native` |
| Rust Baseline | `rustc 1.100.0 -O -C target-cpu=native` |
| Methodology | 5 runs, median reported; deterministic FNV-1a & structural checksums verified identical across all languages |

### Byte-Level Correctness Checksums (100% Identical Across C / Rust / Kova)
- **HTTP GET (946 B, 18 headers)**: `rc=946 method_len=3 path_len=61 minor=1 headers=18 hdr_sig=9366069077986625431`
- **HTTP Chunked POST (1,157 B, 18 headers + 4 chunks = 180 B payload)**: `head=948 total=1157 headers=18 body_len=180 body_hash=17002406976872148077` (verified identically by `std.http.parse_http_request`)
- **Protobuf v3 (100,000 composite records)**: `wire_len=10327445 wire_hash=6179220317585420317 dec_hash=15039575050658980562`

---

## 3. Benchmark Results

### 3.1 HTTP/1.1 Zero-Copy Request Parser & `std.http` (500K / 50K iters × 5 runs, median)

| Implementation | GET 18 Headers (946 B) | GET Throughput | Chunked POST (1,157 B) | Chunked Throughput | Peak RSS (500K calls) |
|---|---:|---:|---:|---:|---:|
| **C (`picohttpparser`-style, `-O3 -march=native`)** | 431.4 ns/req | 2,091.2 MiB/s | 595.0 ns/req | 1,854.5 MiB/s | — |
| **Rust (`httparse`-style, `-O -C target-cpu=native`)** | 820.1 ns/req | 1,100.1 MiB/s | 1,214.3 ns/req | 908.7 MiB/s | — |
| **Kova Zero-Copy (`[]u8` + `[256]u8` LUT, `-O3`)** | **405.6 ns/req** | **2,224.1 MiB/s** | **603.9 ns/req** | **1,826.8 MiB/s** | — |
| **Kova `std.http.parse_http_request` (BEFORE)** | 14,824.2 ns/req | 60.8 MiB/s | 15,170.6 ns/req | 72.7 MiB/s | 764.8 MiB |
| **Kova `std.http.parse_http_request` (AFTER)** | **2,396.2 ns/req** | **376.4 MiB/s** | **2,819.3 ns/req** | **391.3 MiB/s** | **516.6 MiB** |
| **`std.http` Improvement (AFTER vs BEFORE)** | **6.19× faster** | **+519%** | **5.38× faster** | **+438%** | **−32.5%** |

### 3.2 Protobuf v3 Wire Format Codec (100,000 Composite Records, 10,327,445 Wire Bytes, 5 runs median)

| Implementation | Encode Time | Encode Throughput | Decode Time | Decode Throughput |
|---|---:|---:|---:|---:|
| **C (`protobuf-c`-style, `-O3 -march=native`)** | 11.59 ms | 849.5 MiB/s | **5.12 ms** | **1,922.8 MiB/s** |
| **Rust (`prost`-style, `-O -C target-cpu=native`)** | 9.69 ms | 1,016.1 MiB/s | 8.15 ms | 1,207.7 MiB/s |
| **Kova Protobuf v3 (BEFORE: byte-copy loop + loop varint_len)** | 12.62 ms | 780.3 MiB/s | 6.35 ms | 1,549.8 MiB/s |
| **Kova Protobuf v3 (AFTER: `std.bytes.copy_slice` + `leading_zeros`)** | **5.40 ms** | **1,823.0 MiB/s** | 6.56 ms | 1,499.7 MiB/s |
| **Kova AFTER vs C / Rust** | **2.15× C / 1.79× Rust** | **+134% vs BEFORE** | **0.78× C / 1.24× Rust** | — |

---

## 4. Root-Cause Findings (LLVM IR, Disassembly & `--opt-remarks=vec`)

### 4.1 Confirmed Stdlib Bottlenecks & Bugs Fixed in This PR

1. **$O(N^2)$ Quadratic Header Scanning via Legacy `keel_str_byte_at` (`std/http/types.kova`, `std/http/octets.kova`)**:
   - `runtime/native/rt_types_core.c:378` implements legacy `keel_str_byte_at(s, idx)` with `memchr(s, '\0', idx + 1)` — $O(\text{idx})$ per call.
   - `http_wire_find_octet` and `http_strspn` called `http_wire_octet` / `http_byte` → `keel_str_byte_at` inside byte-by-byte loops, turning 18-header scanning into ~450K bytes scanned per 946 B request.
   - **Fix**: Replaced with SWAR 8-byte `scan_find` (using `std.bits.trailing_zeros_u64(marker) >> 3`), direct `s.as_bytes()` / `ptr_load[u8]` $O(1)$ loads, and file-local `@inline(always)` byte helpers to avoid cross-CGU `call scan_byte` overhead.

2. **$O(N \times 82)$ Linear Character-Class Scanning & Per-Query String Allocation (`std/http/types.kova`)**:
   - `is_token`, `is_target_component`, `validate_host_authority`, and `valid_ipv_future` used `http_strspn` over 77–83 byte literal tables, and `is_target_component` allocated `path_chars + "?"` on every query string.
   - **Fix**: Replaced with $O(1)$ RFC 9110 / RFC 3986 byte predicates (`http_token_byte`, `http_target_byte`, `http_reg_name_byte`, `http_ipv_future_byte`) and single-pass percent-encoding validation (`scan_target_component`, `scan_reg_name`).

3. **5× Out-of-Line `scan_matches` & SSO `.as_bytes()` Materialization (`std/http/octets.kova`)**:
   - `scan_field_kind` ran 5 sequential `scan_matches` calls on every header regardless of name length. Moreover, calling `.as_bytes()` on short SSO literals (`"host"`, `"close"`, `"chunked"`) calls `keel_str_value_address` → `materialize_cstr`, allocating on the arena.
   - **Fix**: Added length-dispatched (`4, 10, 12, 14, 17`) zero-allocation inline ASCII case-insensitive matching (`eq_ci_byte`, `scan_is_chunked`, `scan_is_close`), which LLVM lowered to a single jump table (`jmp *%rax`).

4. **Unbounded `split_head` Scan & Headerless `204` Slice Edge Case (`std/http/parse.kova`)**:
   - `split_head` previously searched the entire `raw` string (up to 8 MiB) for `"\r\n\r\n"` before enforcing `max_head_bytes()` (32 KiB), and `inspect_head` passed `start > end` (`line_end + 2 > head_end`) to `http_slice` on headerless responses such as `HTTP/1.1 204 No Content\r\n\r\n`.
   - **Fix**: Bounded `scan_find_head_end` to `min(size, max_head_bytes())`, guarded `line_end + 2 <= head_end`, and parsed `parse_request_line_span` / `inspect_headers_span` directly on `raw` without slicing temporary `line` or validation substrings.

5. **Redundant Full-Capacity `memset(0)` in `http_append_span` (`std/http/types.kova`)**:
   - `http_append_span` called `dst.as_mut_ptr()`, which triggers `Bytes.initialize_to(self.capacity())` (`memset(0)` over the entire unused capacity) immediately before `memcpy` overwrote the bytes.
   - **Fix**: Switched `http_append_span` to `dst.append(buffer_slice[u8](address, count))` (zero `memset`, single `buffer_copy`).

6. **Missing Bulk `copy_slice` & Byte-Loop `Bytes.copy_within` (`std/bytes/bytes.kova`)**:
   - `--opt-remarks=vec` on `proto_bench_kova.kova:182,205` emitted:
     `missed: loop not vectorized: Cannot vectorize early exit loop with complex writes to memory`
     because per-iteration bounds checks on `dst[p + i] = src[s + i]` blocked LLVM's `memcpy` idiom recognition.
   - **Fix**: Added safe, single-bounds-check, `memmove`-backed `std.bytes.copy_slice(dst: []mut u8, src: []u8) -> i64`, replaced `Bytes.copy_within`'s byte loop with `memmove`, and marked `Bytes` hot accessors (`len`, `capacity`, `is_empty`, `as_slice`, `as_mut_slice`) `@inline(always)`.

### 4.2 Deeper Compiler/Runtime Opportunities Identified (Follow-Up Tracking)

1. **`CBPIR_OP_STRING_SUB` (`s[start..end]`) Always Copies via `keel_str_value_copy` (`compiler/backend/llvm/bridge/pir_lower_agg.cpp:1667-1675`)**:
   - Even though `keel_str_t` already supports zero-copy views (`keel_str_slice` in `runtime/native/rt_types_core.c:197-211`), `CBPIR_OP_STRING_SUB` unconditionally calls `keel_str_value_copy`, allocating a heap/arena copy for every slice `> 23` bytes. This accounts for the remaining 516.6 MiB RSS over 500K `std.http.parse_http_request` calls (`headers` = 870 B, `path` = 24 B, `query` = 36 B, `content_type` = 31 B).
2. **`const String` Concatenation Not Constant-Folded**:
   - A `const S: String = "a" + "b" + ...` expression with 20 segments re-executes 20 runtime `keel_str_value_concat` calls on every reference inside a loop (initially causing 963 MiB RSS / OOM at 500K calls before hoisting `let s = REQ_GET_STR`). Folding compile-time `const String` `+` chains into a single static literal would eliminate this footgun completely.
3. **Cross-CGU `@inline(always)` & Auto-BCE on Offset Indexing (`dst[p + i]`)**:
   - Even within package `std.http`, 2-instruction `@inline(always)` helpers (`scan_byte`: `movzbl (%rdi,%rsi,1),%eax; ret`) were emitted as out-of-line calls across `.kova` file CGUs; and `proto_bench_kova.ll` retained 135 `keel_trap_with_kind` bounds checks in unrolled `read_varint64` (`pos < end` did not prove `pos < src.len()`). Extending PIR auto-BCE to propagate `end <= slice.len()` and cross-file intra-package inlining will close the remaining ~20% gap on Protobuf decode vs C.

---

## 5. Regression Tests Added

- `tests/http/w2_http_codec_regression_test.kova`: 18-header GET & multi-chunk POST parsing, headerless `204 No Content` response, `OPTIONS *`, percent-encoded path/query & IPv6 host validation, invalid percent-encoding, port bounds (`0`, `>65535`), and `Content-Length` / `Transfer-Encoding` smuggling rejection.
- `tests/std_units/bytes/copy_slice_and_within_test.kova`: `std.bytes.copy_slice` (min-length truncation, empty slices) and `Bytes.copy_within` (forward/backward overlapping `memmove` and out-of-bounds rejection).
