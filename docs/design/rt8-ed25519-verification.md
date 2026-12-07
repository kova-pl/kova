# RT-8 verification

Ed25519 key derivation, signing, and strict verification now run in Kova. Streaming SHA-512 hashes both message spans directly for `verify_parts`. Temporary signing state uses source-level zeroing, and owned seeds retain the runtime wipe on destruction. [RFC 8032](https://www.rfc-editor.org/rfc/rfc8032.html) · [FIPS 180-4](https://csrc.nist.gov/pubs/fips/180-4/upd1/final)

`llvm-nm --undefined-only` found zero Ed25519 imports in `bootstrap/stage1_seed.bc`. The release and runtime-cache contract keeps `libkeel_crypto_rt.a`. On macOS the compatibility archive is 520 bytes and exports zero symbols.

## Runtime LOC

| Physical lines | Before | After | Change |
| --- | ---: | ---: | ---: |
| Runtime C sources | 33,199 | 32,656 | −543 |
| Private headers and includes | 1,006 | 1,006 | 0 |
| Public runtime headers | 5,042 | 5,000 | −42 |
| **Combined runtime** | **39,247** | **38,662** | **−585** |

`python3 scripts/check_c_runtime_loc.py` supplied the counts. `python3 scripts/check_decpp_budget.py --strict` passed at 1,235 C++ LOC, with zero lines added.

## Verification

Clean CMake Release build on macOS arm64 with LLVM and LLD 23.1.6, using the checked-in bitcode via `KEEL_BOOTSTRAP_SEED`. The RFC suite also passed with the checksum-verified `v0.4.3` Stage-0 release from `bootstrap.lock`.

- `keelc_std_crypto_ed25519`, `keelc_ed25519_tests`, and `keelc_relocated_crypto_tests` passed. The migrated suite retained all five RFC 8032 §7.1 vectors, split-message verification, and the original rejection cases. The same suite passed with Stage 2.
- `tests/tooling/test_cmake_cache_hooks.py` passed all four tests. The parity assertion accounts for the worker test that CMake registers only for a freshly built compiler.
- OpenSSL matched all derived keys and deterministic signatures across 26 lengths from 1 to 4,097 bytes, including SHA-512 padding boundaries. Kova also verified each signature with whole and split messages.
- Wasm32 passed RFC 8032 TEST 2 in Node with zero module imports. Native execution was verified on macOS arm64. Linux and Windows linking were untested.
- `scripts/verify_bootstrap.sh` passed with build caches disabled. Stage-2 and Stage-3 KIR, objects, and executables were byte-identical. The executable SHA-256 was `6f94dd9352e5d4cc1702ac17717dd24180ce367e9d01c1631e0ca3302a4bc7c8`. Stage 3 also passed the stdlib Ed25519 fixture.

## Benchmark

Apple M2 Max, Release (`-O3`), RFC 8032 TEST 2 one-byte message. After ten warm-up calls per operation, each sample timed 200 calls in-process. The table reports the median of five samples. Signing includes signature allocation and destruction. Verification reuses the public key and signature.

| Operation | ms/op | ops/s |
| --- | ---: | ---: |
| Sign | 2.106 | 474.7 |
| Verify | 4.173 | 239.6 |

## Implementation commits

- `aa335819328d5c0b7405adf638380687957a7226` feat(crypto): implement Ed25519 in Kova
- `34f11da5b3d74748ba22f4d91587733d67eaaab4` test(crypto): run Ed25519 vectors through Kova
- `04dc3b17a7f753b552bc977cdae759106b7018e5` build(crypto): retire the Ed25519 C runtime
- `77d8da61715c310c547afe69853a6039e667b264` test(cmake): account for the cold-worker test
- `ed47ec3b5778e4dc946317fd9c89317e885bf86e` test(crypto): resolve the stdlib in out-of-tree builds
