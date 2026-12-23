# ADR: Route C — Frozen Sans-IO C ABI & External Native Library Strategy

> During the ABI rename, match `kova_*`, `KOVA_*` and `libkova_*` to the current header and archive prefixes `keel_*`, `KEEL_*` and `libkeel_*`.

- **Status**: Approved & Active (M27 Phase 1)
- **Scope**: `runtime/native/rt_crypto_provider.h`, `runtime/native/rt_tls_sansio.h`, `runtime/native/rt_compress_native.h`, `std/crypto/*`, `std/tls/*`, `std/compress/*`, and future `std/http` / `x/*` native extensions.

## 1. Context & Problem Statement

Kova's standard library needs production-grade, constant-time cryptography, modern TLS 1.3, and high-throughput compression (`zstd`, `gzip`/`zlib`/`deflate`, `lz4`) while honoring three core Kova invariants:

1. **Zero-bloat binaries**: A minimal Kova executable (`fn main() { println("hi") }`) must remain lean, and Wasm L0 bundles must stay `<= 8 KiB` gzipped.
2. **Fiber-native Sans-IO integration**: Kova runs M:N stackless/stackful fibers with cooperative cancellation and structured concurrency (`std.io` / `std.net`). External libraries must never block carrier OS threads on sockets or allocate unbounded heap memory.
3. **Graceful portability & future upgradability**: Builds across macOS, Linux (glibc & musl static), Windows, and Wasm must never fail when an optional system library is absent, and Kova must be able to upgrade underlying C backends to memory-safe Rust C-ABI backends later without breaking any Kova stdlib API or runtime ABI.

## 2. Decision: Route C (Frozen Sans-IO C ABI + Two-Phase Backend Evolution)

We adopt **Route C**:

1. **Freeze thin, backend-agnostic Sans-IO C ABI headers** in `runtime/native/` as the sole contract between Kova `std/*` modules and native implementations.
2. **Phase 1 (Lean Pure-C Priority)**: Ship battle-tested, compact pure-C backends behind the frozen headers with graceful `UNAVAILABLE` (`-3`) fallback to pure-Kova implementations.
3. **Phase 2 (Seamless Rust C-ABI Upgrades)**: Swap selected backends in place to memory-safe Rust `staticlib` C-ABI implementations distributed via the prebuilt Kova SDK — with **zero Kova stdlib API changes and zero C ABI breakage**.

---

## 3. Frozen Sans-IO C ABI Contracts

All native runtime boundaries follow one unified design:

- **Pure byte-buffer / state-machine I/O (Sans-IO)**: Functions accept borrowed `(const uint8_t*, size_t)` input buffers and write to bounded output buffers or memory BIOs. They never own OS sockets or block carrier threads.
- **Uniform negative status codes**:
  - `0` (`OK`)
  - `-1` (`INVALID` — malformed input, bad parameters, truncated or corrupt stream)
  - `-2` (`SYSTEM` — allocation failure or internal backend error)
  - `-3` (`UNAVAILABLE` — backend library absent on host/target; triggers transparent pure-Kova fallback)
  - `-4` (`AUTH` for crypto / `LIMIT_EXCEEDED` for compression zip-bomb defense)
- **Capability discovery bitmasks**: Runtime exposes capability queries (e.g., `uint32_t kova_rt_compress_caps(void)`) so stdlib modules and tests can inspect active backends deterministically.

### 3.1 Frozen Headers

| Subsystem | Frozen Header | Responsibility |
| :--- | :--- | :--- |
| **Crypto** | `runtime/native/rt_crypto_provider.h` | AEAD (`ChaCha20-Poly1305`, `AES-256-GCM`), SHA-256/384/512, `X25519`, `P-256`, `Ed25519`, CSPRNG, `kova_rt_crypto_zeroize`. |
| **TLS** | `runtime/native/rt_tls_sansio.h` | Memory-BIO (`BIO_s_mem()`) Sans-IO TLS 1.3 handshake/read/write state machine decoupled from OS sockets. |
| **Compression** | `runtime/native/rt_compress_native.h` | One-shot bounded Sans-IO codecs (`zstd`, `gzip`, `zlib`, raw `deflate`, `lz4` frame) with `kova_rt_compress_caps()`, `kova_rt_compress_free()`, and strict streaming `max_output_bytes` zip-bomb defense. |

### 3.2 Compression ABI (`rt_compress_native.h`) Contract Details

- **Capability bits**: `1 = ZSTD`, `2 = ZLIB` (`gzip`/`zlib`/`deflate`), `4 = LZ4` (LZ4 Frame Format `0x184D2204`), `8 = BROTLI` (reserved; **always `0` in lean core**).
- **Zip-bomb invariant**: Every `kova_rt_*_decompress` function MUST decode inside a bounded streaming loop using a fixed scratch chunk and abort immediately with `KOVA_COMPRESS_LIMIT_EXCEEDED` (`-4`) if decoded output would exceed `max_output_bytes`. Decoders MUST NEVER trust frame content-size headers to preallocate unbounded memory and MUST NEVER allocate beyond `max_output_bytes`.
- **Ownership**: On `KOVA_COMPRESS_OK`, `*out_ptr` holds a runtime-allocated buffer (or `NULL` when `*out_len == 0`) that the caller releases via `kova_rt_compress_free`. On any error, `*out_ptr = NULL`, `*out_len = 0`, and zero memory is leaked.

---

## 4. Phased Backend Roadmap

### 4.1 Phase 1 — Lean Pure-C Priority (Current)

| Domain | Phase 1 Native Backend | Notes & Constraints |
| :--- | :--- | :--- |
| **Crypto & TLS** | **AWS-LC** (OpenSSL 3 ABI compatible; `dlopen` fallback) | FIPS-audited, fast assembly, clean CMake/C build, single OpenSSL-compatible symbol namespace. |
| **Compression** | **`libzstd`**, **`zlib`** (optional **`zlib-ng`** / **`libdeflate`** fast path), **`liblz4`** (~15–30 KiB) | Guarded by `KOVA_HAS_LIBZSTD`, `KOVA_HAS_ZLIB`, `KOVA_HAS_LZ4`. Dynamic lazy loading (`dlopen`/`LoadLibraryA`) for zero extra user linker flags; optional static direct linking (`KOVA_COMPRESS_STATIC_*`) for `KOVA_STATIC_TOOLCHAIN`. |
| **Future HTTP/2 & QUIC** | **`nghttp2`** + **`ngtcp2` / `nghttp3`** | Pure-C Sans-IO state machines that bind cleanly to **AWS-LC**. **`quiche` is explicitly avoided** because its bundled BoringSSL symbols collide directly with AWS-LC in static builds! |

### 4.2 Phase 2 — Seamless Rust C-ABI Upgrades (Zero API/ABI Break)

Once the prebuilt Kova SDK distributes cross-compiled Rust `staticlib` archives, individual backends behind the frozen headers can be upgraded transparently without changing any Kova caller:

| Domain | Phase 2 Rust C-ABI Target | Frozen Header / Boundary |
| :--- | :--- | :--- |
| **TLS & Crypto** | **`rustls-ffi`** (backed by **`aws-lc-rs`**) | `rt_tls_sansio.h` / `rt_crypto_provider.h` |
| **Deflate / Gzip / Zlib** | **`zlib-rs`** (drop-in zlib C ABI) | `rt_compress_native.h` |
| **QUIC** | **`quinn-proto`** (Sans-IO C shim) | Future `rt_quic_sansio.h` |
| **Regex (high-throughput)** | **`regex-automata`** (C ABI shim) | Future `rt_regex_native.h` |
| **Unicode / i18n** | **`ICU4X`** (`diplomat` C ABI, data-sliced) | Optional `x/i18n` / SDK pack |

---

## 5. Binary-Size Discipline

Strict footprint hygiene is mandatory across all native runtime additions:

1. **No heavy static dictionaries or C++ runtimes in core `libkova_rt`**:
   - **Brotli (~800 KiB static dictionary)** is **forbidden** from core `libkova_rt`. `std.compress` keeps Brotli as lean pure-Kova; applications requiring maximum Brotli throughput can opt into a separate external package (`x/compress-brotli`).
   - Heavy C++ libraries (**Skia**, **ICU4C**, **RE2**) MUST NEVER be linked into core `libkova_rt`; they belong strictly in opt-in extension packages (`x/*`).
2. **Modular `.o` isolation & dead-stripping**:
   - Each native domain (`rt_compress_native.c`, `rt_crypto_openssl.c`, `rt_tls_sansio.c`) compiles into its own object file inside `libkova_rt.a` with `-ffunction-sections -fdata-sections -fvisibility=hidden` and **ZERO references from core runtime startup (`kova_rt.c`)**.
   - Combined with `-Wl,-dead_strip` (macOS) / `-Wl,--gc-sections` (Linux/Wasm) / `/OPT:REF` (Windows), programs that do not import `std.compress` (such as Hello World) incur **0 bytes of binary size overhead**.
3. **Wasm L0 `<= 8 KiB` gzip budget**:
   - Native C backends are excluded from `libkova_rt_micro_wasm*.a`.
   - Wasm targets compile freestanding `UNAVAILABLE` (`-3`) stubs in `libkova_rt_math_wasm*.a` (dead-stripped when unused), letting `std.compress` run its pure-Kova codecs or future host-provided WASI imports with zero impact on L0 size.

---

## 6. M25 Safe Wrapper Standard

Every Kova wrapper calling a frozen Sans-IO C ABI MUST follow the M25 FFI safety standard:

1. **Stratified `unsafe` capability discipline**:
   - Package manifests declare explicit `allow_unsafe: ["ffi"]` (never blanket unsafe where avoidable).
   - All `extern "C"` calls are isolated inside minimal `unsafe(ffi) { ... }` blocks; any low-level address conversion is confined to tightly audited `unsafe(mem) { ... }` helpers in one central bridge module (`std/compress/types.kova`).
2. **RAII lifetime ownership (`OpaqueHandle` + `Drop` / `defer`)**:
   - Stateful native handles (TLS sessions, streaming contexts) wrap raw pointers in `@unique` structs implementing `Drop`.
   - One-shot runtime buffers (`uint8_t*`) are unconditionally released via `defer { unsafe(ffi) { kova_rt_compress_free(ptr) } }` before returning to safe Kova code.
3. **Buffer pooling & zero-copy discipline**:
   - Streaming I/O wrappers integrate with `PinnedBuffer` / `IoBufferPool` (M25) so buffers handed across FFI boundaries remain address-stable without unnecessary copies.
4. **Defense-in-depth bounded limits**:
   - `DecompressLimits` (`max_output_bytes`, `max_expansion_ratio`, `max_window_bytes`, `max_entries`) is translated into a strict effective byte ceiling before crossing FFI and re-enforced inside every C streaming loop.
5. **Mandatory sanitizer verification**:
   - Every native wrapper MUST pass full roundtrip, negative/fuzz, and bomb-defense test suites under both normal execution and `kova test --sanitize=mem` with **0 memory leaks**.
