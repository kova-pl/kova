# Fast Local Development Cache

`scripts/kova_dev.py` keeps day-to-day Kova builds fast by reusing four
content-addressed artifacts instead of rebuilding the compiler, LLVM bridge,
and C runtime on every worktree. It is a Python 3 standard-library CLI and
works on macOS, Linux and Windows.

The cache is content based, not commit based. Editing docs, tests, or scripts
does not invalidate it. Editing `compiler/` invalidates only the compiler layer;
editing `runtime/native/` or `runtime/abi/include/keel/runtime/` invalidates only the runtime
layer; editing `compiler/backend/llvm/bridge/` invalidates only the native SDK layer.

## Layers

| Layer | Key inputs | Cached artifacts |
| --- | --- | --- |
| `stage0` | `bootstrap.lock` target and SHA-256 | Verified `v0.4.3` `kova` compiler |
| `native_sdk` | `compiler/backend/llvm/bridge/` and `native_abi_version` | `libkeel_llvm_bridge.a`/`.lib`, `keel_backend_libs.rsp`, `manifest.json` |
| `compiler` | `compiler/`, `compiler/backend/llvm/bridge/`, `bootstrap.lock` | `stage1-bin/kova`, `kova`, `keel_backend_libs.rsp`, `kova-obsd` |
| `runtime` | `runtime/native/` and `runtime/abi/include/keel/runtime/` | `libkeel_rt*.a`/`keel_rt*.lib`, `libkeel_rt_obs_stub.a`, Wasm runtime packs |

The compiler shares its frontend, artifact and CGU CAS across worktrees.
It uses the first non-empty variable in this order: `KOVA_CACHE_DIR`,
`KEEL_CACHE_DIR`, `KEEL_GLOBAL_CACHE_DIR`. Direct compiler invocations
default to `~/.cache/kova`. The development build script supplies its CAS
directory through `KEEL_GLOBAL_CACHE_DIR` and enables `KEEL_CGU_CACHE=1`.

Layer slots live under `~/.cache/kova/dev-cache` by default:

```text
dev-cache/
  stage0/<version>/<target>/
  native_sdk/<native_bridge_key>/
  compiler/<compiler_cache_key>/
  runtime/<runtime_cache_key>/
  cas/                         # custom --cache-dir / KOVA_DEV_CACHE_DIR
```

A non-default CMake preset (for example a Debug or sanitizer preset) gets an
isolated slot suffix because its binaries and archives differ even when the
source inputs match.

## Everyday commands

```sh
# What is warm right now? (text or --json)
python3 scripts/kova_dev.py status
python3 scripts/kova_dev.py status --json

# Build the host release preset, restoring caches when possible.
python3 scripts/kova_dev.py build

# Build and run CTest plus the discovered pure-Kova suites in parallel.
python3 scripts/kova_dev.py test --parallel 8

# Only the compiled-language suites, or only discovered .kova suites.
python3 scripts/kova_dev.py test --suite ctest
python3 scripts/kova_dev.py test --suite kova --filter 'tests/std_*/*.kova'
```

`build` auto-detects `macos-arm64-release`, `linux-x64-release`, or
`windows-x64-release`. Pass `--preset` to select another configured preset.
It also auto-detects `sccache` or `ccache` on `PATH` and passes
`CMAKE_C_COMPILER_LAUNCHER`/`CMAKE_CXX_COMPILER_LAUNCHER`; pass `--no-ccache`
to opt out.

### Cache fast paths

When both the compiler and runtime layers hit, `build` copies the cached
binaries and archives into `build/<preset>/`, verifies the cached `kova
--version` runs, and returns without invoking CMake or Ninja. This normally
takes well under one second. The same fast path is used by `test`, except that
a missing `CTestTestfile.cmake` triggers one configure so CTest can be run.

On a partial hit, `build` passes the cached Stage-0 compiler and the cached
LLVM bridge, and (when the merged CMake hooks support it) the cached runtime
archive directory. CMake then skips the corresponding native compilation.
With the cache hooks merged, changing only `compiler/` skips bridge and runtime
compilation, and changing only `runtime/native/` skips Stage 1. Before those hooks
land, the driver still passes a cached compiler and bridge, but CMake may
recompile the remaining C sources.

### Overrides and offline use

- `KOVA_STAGE0` points at an existing `kova`; no download is performed.
- `KOVA_DEV_CACHE_DIR` overrides the default `~/.cache/kova/dev-cache`.
- `KOVA_CACHE_DIR` overrides the compiler CAS root. The compiler warns when
  configured environment variables resolve to different directories.
- `KOVA_CACHE_TRACE=1` writes `[cache-trace]` JSON records to stderr for
  frontend, bmeta and CGU lookups. Records include the cache root, key,
  counts and an available miss hint. `KEEL_CACHE_TRACE=1` is also supported.
- `--cache-dir` selects a one-off cache location.
- `--offline` refuses to download Stage-0 and fails cleanly when it is absent.
- `--cold-seed` ignores the compiler cache and rebuilds Stage-1 from the
checked-in bitcode seed.
- `--no-cache` neither restores nor publishes layer slots.
- `--configure` forces a configure even when both caches hit.
- `--force` runs CMake even when both caches hit, without changing the cache.
- `--dry-run` prints the planned CMake command without running it.

## Compiler cache modes

Set `KOVA_COMPILER_DEV` or pass `--compiler-dev=fast`, `--compiler-dev=lean-disk`,
or `--compiler-dev=canary`. The explicit option takes precedence. The three
modes add pass-specific versions to frontend and native backend cache keys.
Lean-disk and canary store post-comptime KIR in immutable framed cache files.
The frontend reads the header from a mapped view on hosts that support it,
then materializes the verified KIR for the compiler. An invalid frame falls
back to compilation.

Canary mode independently rebuilds 5% of layered Wasm cache hits and compares
their bytes. It replaces a mismatched action entry with the clean result.
`KOVA_DEV_CANARY_SAMPLE_BPS` overrides the sampling rate from 0 to 10,000.
Concurrent builds sharing a cache use a per-chunk lock and recheck the action
before compiling it.

`kova build --timings --json` includes baseline timing metadata and reports
verified whole-build hits as `hot_noop`. `kova cache gc --json` reports the
remaining inventory, including bytes retained by visible action roots. The
inode totals deduplicate aliases where file identities are available.

Use `kova cache verify --wire-ratchet-lock <file> --wire-ratchet-candidate <file>`
to verify an append-only wire schema. `--update-wire-ratchet` allows additions
during verification. Supply files in the `contracts/wire_ratchet.lock` format.

### Read-only native artifact mirrors

Set `KOVA_CAS_MIRROR` to a mounted mirror root and `KOVA_CAS_MIRROR_DOMAIN` to
the selected domain. Kova consults the mirror when a verified local link
action refers to a missing executable. The configured latency and throughput
estimates, `KOVA_CAS_MIRROR_RTT_MS` and `KOVA_CAS_MIRROR_MBPS`, default to 1 ms
and 1,000 Mbps. Kova compares the estimated range read with the previously
recorded local link time.

Inside `domains/<domain>/ranges/<digest-prefix>/<digest>`, store one
tab-separated row with the bundle ID, total bundle length, member offset,
and member length in bytes. Store the bundle in
`domains/<domain>/bundles/<bundle-id>.pack`. Kova reads the selected member,
checks its size and BLAKE3 digest against the local action, and uses the normal
executable delivery path. A missing, malformed, or expensive entry falls back
to linking locally.

## Native executable hotpatching

```sh
kova build src/main.kova -o ./program --hotpatch
kova build src/main.kova -o ./program --hotpatch-sock=./dev.sock
```

On macOS ARM64, `--hotpatch` keeps a baseline for the selected output in the
global cache. The first build links normally. Later builds can reuse the link
layout for same-size ARM64 move-immediate edits in a single compiler object.
The linker dependencies, object layout, and linked instruction bytes must
match the baseline. Changes to relocations, symbols, sections, or unsupported
instructions trigger a full link. Self-links, custom retained object paths,
and release symbol sidecars use the ordinary link path.

Kova updates instruction bytes and dirty SHA-256 slots on a private staging
inode, then runs strict code-signature verification and atomically replaces the
executable. The slot size comes from the CodeDirectory and supports 4 KiB and
16 KiB. A failed guard triggers a fresh native link with the linker's ad-hoc
signature. The four guard numbers in the build diagnostics are inode reuse
(1), non-ad-hoc or hardened signatures (2), unsupported geometry or layout
(3), and verification or publication failure (4).

`--hotpatch-sock` also enables local hotpatching where supported. On Unix it
offers the completed executable to the listener in a two-phase KLHP exchange.
The listener owns deployment of its copy. The local executable is ready even
if the listener is absent, staging fails, or the final acknowledgment is lost.

### KLHP executable image exchange

The client uses one Unix stream connection and a 500 ms deadline for the
exchange. Each request has a 12-byte header with the ASCII magic `KLHP`,
a little-endian 16-bit opcode, a zero 16-bit reserved field, and a
little-endian 32-bit payload length.

| Phase | Opcode | Payload |
| --- | --- | --- |
| Stage | 5 | Complete executable image, up to 64 MiB |
| Commit | 6 | The 64-bit transaction ID returned by the listener |

Each reply is a little-endian status (`u32`), a zero reserved field (`u32`),
and a transaction ID (`u64`). The listener returns status zero and a nonzero
ID after staging the image. Upon commit it publishes the staged image and
replies with status zero and the same ID. An incomplete session before commit
discards that connection's stage. A lost commit reply leaves the peer's outcome
unconfirmed.

Run the native integration checks and the optional latency comparison on
macOS ARM64 with `python3 tests/tooling/test_hotpatch_codesign.py <kova> --bench 9`.

## Maintenance

```sh
# Keep the three newest generations per layer (the default).
python3 scripts/kova_dev.py clean

# Keep two.
python3 scripts/kova_dev.py clean --keep 2

# Remove the local dev-cache (Stage-0 plus layer slots).
python3 scripts/kova_dev.py clean --all
```

## Shared CAS quota and leases

The shared CAS is bounded by a sliding quota (2 GiB by default):

```sh
# Preview the oldest-first eviction without changing any file.
python3 scripts/kova_dev.py cache-gc --dry-run

# Evict down to 2 GiB, recovering stale locks and temp files as it goes.
python3 scripts/kova_dev.py cache-gc --max-mib 2048
```

`cache-gc` treats an actively held advisory lock under `locks/` (or a live
`bridge-workers/*.lock`) as an active worktree lease. It never evicts action
records, referenced blobs, or pinned roots covered by that lease. Crashed
leaders leave an unlocked `.lock` plus `.tmp` artifacts; a later sweep removes
them once the lock age is older than one second.

Eviction units are action roots, not individual files. Reclaiming an old
`ac/`, `frontend-v1/entries/`, `cas/kir-*.cgu`, or `macho-hotpatch-v1/` root removes every payload
referenced only by that root, while shared blobs stay until their last root is
gone. Retained action records therefore never point at a missing blob.

`status --json` reports the five quota categories under
`global_cas.quota.categories` and exposes `global_cas.active_lease_count`.
Physical bytes are deduplicated by `(device, inode)`, while logical bytes count
each action link. The categories are `shared_persistent`, `index_journal`,
`scratch`, `prefetch_unpack`, `runtime_old_code`, plus `toolchain_pin`.
All six rows are emitted even when their byte count is zero. A path under a
`toolchain*` root is reported as `toolchain_pin` and is always pinned.
`prefetch_halted` reflects the 2 GiB soft target or low available disk space,
not merely the presence of a cache entry.

With the default `~/.cache/kova/dev-cache`, `clean --all` leaves the shared
CAS at `~/.cache/kova/cas` intact. With an explicit `--cache-dir`, the CAS
lives inside that directory and is removed with it.

Stage-0 downloads are verified against the SHA-256 in `bootstrap.lock` before
extraction and are unpacked through a temporary directory plus an atomic
rename. A digest mismatch aborts without publishing a usable compiler.

## CMake integration

The driver uses the cache options exposed by `cmake/kova_cache.cmake` when
that helper exists:

- `KOVA_PREBUILT_COMPILER` for a Stage-0 or cached compiler.
- `KEEL_PREBUILT_LLVM_BRIDGE` for the cached bridge archive.
- `KEEL_PREBUILT_RUNTIME_DIR` for cached native and Wasm runtime archives.

`KEEL_PREBUILT_STAGE1_COMPILER` is used when available so CMake publishes an
already-built Stage-1 compiler instead of recompiling it. Because unsupported
options are probed rather than assumed, the driver works both before and after
the CMake cache-hook merge.

The receipt at `build/<preset>/bootstrap-receipt.json` records the two
`bootstrap_lock` keys used for the build. `python3 scripts/bootstrap_lock.py
should-rebuild --receipt build/<preset>/bootstrap-receipt.json` can then explain
what changed on the next invocation.

## CI and verification

The same keys drive CI restore steps:

1. Validate `bootstrap.lock`.
2. Compute `compiler_cache_key` and `runtime_cache_key` with
   `python3 scripts/bootstrap_lock.py tree-hash --github-output`.
3. Restore each layer independently by key.
4. Build only the missing layer and write a fresh receipt.

The zero-network unit suite uses temporary Git repositories and fake
`cmake`/`ctest`/compiler programs:

```sh
python3 -m unittest tests/tooling/test_kova_dev.py -v
python3 scripts/bootstrap_lock.py validate bootstrap.lock
```
