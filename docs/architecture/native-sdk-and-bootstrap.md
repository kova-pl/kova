# Native SDK and Three-Layer Bootstrap

Status: proposed for the `v0.4.5` native bootstrap line.

## Decision

Kova uses two independent native artifacts and a fixed Stage-0 anchor:

1. **Stage 0** is always the compiler described by the checked-in `bootstrap.lock`.
2. **Plan A** publishes the LLVM bridge as the prebuilt `kova-native-sdk`, so
   `compiler/backend/llvm/bridge/` can be consumed by Rust, Zig and Kova workflows without
   rebuilding LLVM or its static dependencies.
3. **Stage 1** is built from `compiler/` with the fixed Stage-0 compiler and the
   selected native SDK.
4. **Stage 2** is the final compiler, built by Stage 1 from the same sources.

The cache boundary is content based, not commit based. Unrelated commits and
unrelated worktree edits do not invalidate a compiler cache or runtime cache.

## Native SDK contract

`scripts/native_sdk_pack.py` owns the SDK publication contract:

- Inputs are the bridge archive (`libkeel_llvm_bridge.a` or its platform
  equivalent), the public `llvm_bridge.h`, optional private `.h`/`.hpp` bridge
  headers, and `keel_backend_libs.rsp`.
- `manifest.json` records `schema`, `abi_version`, target and LLVM triple,
  backend response filename, and SHA-256 plus size for every payload file.
- The archive has one deterministic top-level directory and fixed ownership,
  modes and timestamps. `tar.zst` uses the same payload framing as `tar.gz`.
- `verify` rejects missing or extra files, symlinks, path traversal,
  checksum/size mismatches, target/triple inconsistencies, and ABI mismatch.
- `KOVA_NATIVE_SDK_DIR` is the local development override. Production builds
  select an archive from the lock by target and verify it before use.

### Layout

```text
kova-native-<abi>-<target>/
  manifest.json
  include/llvm_bridge.h              # or runtime/abi/include/keel/runtime/llvm_bridge.h
  include/llvm_bridge/...            # optional private bridge headers
  lib/libkeel_llvm_bridge.a
  keel_backend_libs.rsp
```

The SDK carries no compiler, Kova standard library, `libkeel_rt`, generated
code or host application sources. Runtime delivery remains a separate contract.

### Compatibility

The SDK is usable only when all of these agree:

- `manifest.abi_version` equals the consumer's required native ABI version.
- `manifest.target` is the host target (or an explicitly supported
  cross-compilation target).
- `manifest.target_triple` matches the provider's target triple.
- Every payload matches its manifest digest.

Changing the bridge's C ABI requires a new `abi_version`; changing only the
implementation does not. Never silently substitute a different target or ABI.

Executables that use bridge object emission or linking must handle
`__internal_llvm_worker <request>` at their entry point. Pass the request path to
`keel_llvm_bridge_worker_entry` and return its exit code. The bridge launches the
same executable for each isolated LLVM or LLD operation.

## Stage-0 anchor

`bootstrap.lock` and `bootstrap.lock.example` use schema version 1:

```json
{
  "schema_version": 1,
  "stage0_version": "v0.4.3",
  "channel": "stable",
  "native_abi_version": 1,
  "release_tag": "v0.4.3",
  "source_repository": "kova-pl/kova",
  "artifacts": {
    "linux-x86_64":  {"url": "...", "sha256": "..."},
    "linux-aarch64": {"url": "...", "sha256": "..."},
    "macos-arm64":   {"url": "...", "sha256": "..."},
    "windows-x86_64":{"url": "...", "sha256": "..."}
  }
}
```

Rules:

- All four targets are required. `stage0_version` is a concrete release tag,
  never `latest` or `rolling`.
- Artifact URLs are release assets and every SHA-256 is lowercase hexadecimal.
- Bootstrap downloads a missing archive once, verifies its digest before
  extraction, and records the selected Stage-0 path in the cache receipt.
- Bumping Stage 0 is a reviewed lock-file change. A missing or mismatched lock
  is a hard failure, not a cue to search for another compiler.
- The example file keeps deterministic placeholder digests until the actual
  `v0.4.3` assets are published and their checksums are stamped.

## Cache boundaries

`scripts/bootstrap_lock.py` computes SHA-256 cache keys from the content and
mode of every file in the configured slices:

| Cache | Inputs | Rebuild consequence |
| --- | --- | --- |
| `compiler_cache_key` | `compiler/`, `compiler/backend/llvm/bridge/`, `bootstrap.lock` | rebuild compiler stages when changed |
| `runtime_cache_key` | `runtime/native/`, `runtime/abi/include/keel/runtime/` | rebuild `libkeel_rt` when changed |

The working-tree overlay includes staged, unstaged, added, deleted, renamed,
symlink and executable-bit changes. Ignored artifacts (including build outputs
and object files) are excluded. The revision identity is not part of a cache key, so a commit
that only touches docs, tests or scripts reuses both native caches.

Example:

```sh
python3 scripts/bootstrap_lock.py tree-hash --github-output
python3 scripts/bootstrap_lock.py receipt .cache/bootstrap-receipt.json
python3 scripts/bootstrap_lock.py should-rebuild \
  --receipt .cache/bootstrap-receipt.json
```

`should-rebuild` returns JSON with `rebuild_compiler`, `rebuild_runtime` and a
human-readable `reason`. A missing receipt rebuilds both. The receipt records
only the two cache keys; it never records the host path or unrelated content.

CI sequence:

1. Validate `bootstrap.lock`.
2. Compute `compiler_cache_key` and `runtime_cache_key`.
3. Restore the compiler cache by key. On a hit, skip Stage 1, Stage 2 and the
   native bridge build.
4. Restore the runtime cache independently. On a hit, skip every C runtime
   compile and link.
5. Build only the missing layer, verify the selected native SDK, then write a
   new receipt.

The runtime cache must never depend on a compiler cache key and vice versa.
Changing only `runtime/native/` must not rebuild Stage 1 or the bridge.

## Kova test discovery

`scripts/discover_kova_tests.py` supplements hand-maintained `add_test()`
entries for pure-Kova suites. It discovers `.keel` files that contain a `@test`
declaration under `tests/conformance`, `tests/std_compress`,
`tests/std_units`, `tests/dev_cache`, `tests/compiler_opt`, `tests/rfc0018`,
`tests/workspace` and `tests/mcp` by default.
Optional directories such as `tests/compiler_opt` are skipped when absent.

Commands:

```sh
python3 scripts/discover_kova_tests.py --list
python3 scripts/discover_kova_tests.py --check
python3 scripts/discover_kova_tests.py --compiler build/kova --parallel 8
python3 scripts/discover_kova_tests.py --filter 'tests/std_*/*.keel' --json
```

`--check` validates suite metadata without launching a compiler. Normal runs
invoke `kova test` or `keelc test` per suite, run up to `--parallel` suites at
once, preserve deterministic report order, and print a clean pass/fail and
timing summary. Nested tests can use `KEELC` to invoke the selected compiler.
The signal suite uses its existing Bash harness to link the C fixture.
`--json` is suitable for CI artifact collection.

## Disjoint implementation

The bootstrap work intentionally ships as tooling, tests and documentation
only. It does not edit `CMakeLists.txt`, workflows, `stage1/` or
`runtime/native/`. A follow-up integration change can consume the lock and cache
outputs without reworking these contracts.

## Verification

The self-contained unit suite uses only stdlib and `tempfile`:

```sh
python3 -m unittest \
  tests/tooling/test_native_sdk_and_bootstrap.py -v
```

The tests cover archive reproducibility, SHA-256 manifests, ABI mismatch,
`KOVA_NATIVE_SDK_DIR`, lock schema validation, cache invalidation boundaries,
receipt transitions, GitHub output formatting, discovery filters, parallel
execution and failure reporting.
