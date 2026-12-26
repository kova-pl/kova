# KOV-1826 Official Offline Package Installation & Agent Discovery Matrix (RFC 0009 R3 / RFC 0044)

This report records the verified cross-check between [`docs/std-design-charter-v050.md`](../std-design-charter-v050.md) (updated in `#941` / `KOV-1853`), [`contracts/std_core_manifest.json`](../../contracts/std_core_manifest.json), live `std/` and `x/` source trees, the offline Stage-1 SDK bundle, and `kova query` / `kova std --compact` discovery.

> **Verification scope & cross-OS honesty**: Live compilation, offline SDK staging, lockfile enforcement, and `kova query` checks in this report were executed on **`macos-arm64`** (`aarch64-apple-darwin`, `kova 0.5.0 (stage1 self-hosted)`). Target SDK archives for `linux-x86_64`, `linux-aarch64`, and `windows-x86_64` are pinned by SHA-256 in [`toolchain-sdk.lock.json`](../../toolchain-sdk.lock.json) and packaged by `scripts/package_release.{sh,ps1}`, but their native target artifacts are not executed on a macOS host and are marked `UNKNOWN (unverified on host OS)` where host-specific runtime execution is required.

## 1. Hardening Summary (RFC 0009 R3 / RFC 0044)

1. **Zero silent source fallback for offline SDKs** (`compiler/kova_query_scan.kova`):
   - Explicit `KOVA_STD_DIR`, `KOVA_SOURCE_ROOT`, and `KOVA_INSTALLED_ROOT` overrides are pinned fail-closed and never silently fall back to checkout or executable-adjacent `std/` or `x/` directories.
   - Missing offline `x.*` extension artifacts fail closed with `E0151` (`UNKNOWN: missing offline extension package artifact`) or explicit replacement redirects (e.g. `x.archive` -> `x.archive.tar`).
2. **Locked project stability — zero silent library swaps** (`compiler/kova_query_build.kova`, `compiler/kova_query_scan.kova`):
   - When `kova.lock` is present, `kova build` / `kova check` / `kova run` / `kova test` now validate `mod.kova` dependencies strictly offline via `load_dependency_sources` (matching `kova fetch --offline`) and restrict dependency source resolution strictly to the verified locked paths (eliminating unscoped `.kova-cache` / shared global CAS cross-version leakage).
   - Swapping a locked Git source to another repo/rev or to a `path:` dependency, deleting cached artifacts, or tampering with cached contents fails closed in both `kova fetch --offline` and `kova build`.
3. **Internal & experimental package visibility** (`compiler/kova_query_build.kova`, `compiler/kova_query_scan.kova`):
   - External (untrusted) imports of `INTERNAL_ONLY` packages (`std.contracts.{math,bytes,collections,sim_caps}`, `std.internal*`, `std.sys*`, `std.recipes*`, and retired `core.*`) are rejected with `E0925` (`cannot import internal module`), including under spoofed `package std.*` declarations, project-local `x/` modules, and untrusted `KOVA_STD_DIR` overrides. (`std.contracts` is importable for KOV-1690; `std.contracts.axioms` remains usable for RFC-0023 erased `@ghost` formal verification.)
   - External imports of package-level `@experimental(...)` `std.*` modules (such as `std.obs`) emit `W0113` unless opted in via `allow_experimental` in `mod.kova`.
4. **Offline `kova query` & `kova std --compact` parity** (`contracts/std_core_manifest.json:query_files`, `compiler/query_fingerprints.kova`):
   - Added missing `std/cmp/cmp.kova` (`std.cmp`) and `x/otel/*.kova` (`x.otel`) entries to `query_files` (without modifying any package tier in `contracts/std_core_manifest.json` — all tier disputes remain tracked by `KOV-1653`) and refreshed `compiler/query_fingerprints.kova`.
   - Fixed a `[]mut u8` -> `[]u8` branch coercion error in `x/csv/csv.kova` so all 17/17 top-level shipped `x.*` canonical imports compile cleanly offline (note: the nested `x.cache.s3fifo` submodule has a pre-existing borrow-check failure `E0208`/`E0713` in `x/cache/s3fifo/s3fifo.kova`, tracked outside KOV-1826).

## 2. Complete 25-Package Matrix

### A. All 17 `MOVE_TO_X` (`x.*`) Official Extension Packages

| Package | Canonical Import | Visibility | Manifest Tier | `kova query` Stability | Platform / Native Notes | Offline Source | Replacement / Migration Path |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `x.archive` | `x.archive.tar` | public | `MOVE_TO_X` | `x` (24 indexed) | Pure Kova (POSIX tar format; cross-OS) | Bundled `x/archive/tar/` in offline SDK | Bare `x.archive` / `std.tar` -> `x.archive.tar` |
| `x.cache` | `x.cache` (nested `x.cache.s3fifo` has pre-existing `E0208`/`E0713` in `x/cache/s3fifo/s3fifo.kova`) | public | `MOVE_TO_X` | `x` (8 indexed) | Pure Kova (cross-OS; routes incidents to `std.obs`) | Bundled `x/cache/` in offline SDK | Former std cache -> `x.cache` |
| `x.config` | `x.config` (`x.config.layers`) | public | `MOVE_TO_X` | `x` (19 indexed) | Pure Kova (cross-OS; composes `x.config_core` + codecs) | Bundled `x/config/` in offline SDK | Retired `std.config` -> `x.config` |
| `x.config_core` | `x.config_core` | public | `MOVE_TO_X` | `x` (13 indexed) | Pure Kova (cross-OS; shared config value/binding layer) | Bundled `x/config_core/` in offline SDK | Direct `x.config_core` (breaks ADR-R08 SCC B) |
| `x.csv` | `x.csv` | public | `MOVE_TO_X` | `x` (21 indexed) | Pure Kova (cross-OS; zero-alloc streaming scan) | Bundled `x/csv/` in offline SDK | Direct `x.csv` |
| `x.decimal` | `x.decimal` | public | `MOVE_TO_X` | `x` (4 indexed) | Pure Kova (cross-OS; fixed-point decimal) | Bundled `x/decimal/` in offline SDK | Direct `x.decimal` |
| `x.diag` | `x.diag` | public | `MOVE_TO_X` | `x` (13 indexed) | Pure Kova (cross-OS; diagnostic rendering) | Bundled `x/diag/` in offline SDK | Direct `x.diag` |
| `x.dotenv` | `x.dotenv` | public | `MOVE_TO_X` | `x` (15 indexed) | Pure Kova (cross-OS; uses `x.config_core`) | Bundled `x/dotenv/` in offline SDK | Direct `x.dotenv` |
| `x.fs` | `x.fs.watch` | public | `MOVE_TO_X` | `x` (3 indexed) | Host PAL file watcher (verified `macos-arm64`; other OS targets `UNKNOWN` until CI host run) | Bundled `x/fs/watch/` in offline SDK | Bare `x.fs` -> `x.fs.watch` |
| `x.otel` | `x.otel` | public | `MOVE_TO_X` | `x` (20 indexed) | Pure Kova (cross-OS; W3C TraceContext, OTLP JSON, Prometheus, probes) | Bundled `x/otel/` in offline SDK | Direct `x.otel` (rides `std.obs` exporter pipeline) |
| `x.resilience` | `x.resilience` | public | `MOVE_TO_X` | `x` (16 indexed) | Pure Kova (cross-OS; retries/backoff/circuit breakers) | Bundled `x/resilience/` in offline SDK | Direct `x.resilience` |
| `x.schema` | `x.schema.json2020` | public | `MOVE_TO_X` | `x` (25 indexed) | Pure Kova (cross-OS; JSON Schema 2020-12) | Bundled `x/schema/json2020/` in offline SDK | Bare `x.schema` -> `x.schema.json2020` |
| `x.semver` | `x.semver.kernel` | public | `MOVE_TO_X` | `x` (6 indexed) | Pure Kova (cross-OS; semver version/range kernel) | Bundled `x/semver/kernel/` in offline SDK | Bare `x.semver` -> `x.semver.kernel` |
| `x.tls` | `x.tls.webpki_roots` | public | `MOVE_TO_X` | `x` (2 indexed) | Pure Kova trust roots (pairs with `std.tls` / AWS-LC in pinned SDK) | Bundled `x/tls/webpki_roots/` in offline SDK | Bare `x.tls` -> `x.tls.webpki_roots` |
| `x.toml` | `x.toml` | public | `MOVE_TO_X` | `x` (22 indexed) | Pure Kova (cross-OS; uses `x.config_core`) | Bundled `x/toml/` in offline SDK | `std.toml` / `std.encoding.toml` -> `x.toml` |
| `x.validate` | `x.validate` | public | `MOVE_TO_X` | `x` (2 indexed) | Pure Kova (cross-OS; validation extensions) | Bundled `x/validate/` in offline SDK | Direct `x.validate` (complements `std.validate`) |
| `x.yaml` | `x.yaml` | public | `MOVE_TO_X` | `x` (21 indexed) | Pure Kova (cross-OS; uses `x.config_core`) | Bundled `x/yaml/` in offline SDK | Direct `x.yaml` |

> **Embedded SQLite note**: No `x.sqlite` package is shipped in `x/` or `contracts/std_core_manifest.json` (`MOVE_TO_X` count = 17). SQLite integration currently lives in `examples/web_sqlite_service/` linked explicitly via `--link-lib=-lsqlite3` (host system library; not an offline bundled `x.*` package, and `links_native: "sqlite3"` singleton conflict enforcement is verified by `test_w4_fetch_lock_global_cache.py`).

### B. All 6 Post-B0 `std.*` Additions (Tier Disputes Retained for `KOV-1653`)

| Package | Canonical Import | Visibility | Manifest Tier | Source `@experimental` Marker | `kova query` Stability | Platform | Offline Source | Replacement / `KOV-1653` Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `std.cmp` | `std.cmp` | public | `TIER1_FREEZE` | absent | `stable` (4 indexed) | Cross-OS | Bundled `std/cmp/` | Manifest-aligned only; stability freeze ratification open in `KOV-1653` |
| `std.core` | `std.core` / `std.core.slice` / `std.core.mut_slice` | public | `TIER1_FREEZE` | absent | `stable` (`std.core.slice` 5, `std.core.mut_slice` 14) | Cross-OS | Bundled `std/core/` | Manifest-aligned only; slice/core freeze ratification open in `KOV-1653` |
| `std.par` | `std.par` | public | `TIER1_FREEZE` | absent | `stable` (10 indexed) | Native multi-threaded (WASM `UNKNOWN` / unverified) | Bundled `std/par/` | Manifest-aligned only; scoped fork-join surface ratification open in `KOV-1653` |
| `std.bits` | `std.bits` | public | `STD_EXPERIMENTAL` | absent (tracked gap) | `experimental` (24 indexed) | Cross-OS | Bundled `std/bits/` | Classified `STD_EXPERIMENTAL`; missing `@experimental` marker (no W0113) tracked in `KOV-1653` |
| `std.derive` | `std.derive` | public | `STD_EXPERIMENTAL` | absent (tracked gap) | `experimental` (18 indexed) | Cross-OS (comptime) | Bundled `std/derive/` | Classified `STD_EXPERIMENTAL`; missing `@experimental` marker (no W0113) tracked in `KOV-1653` |
| `std.simd` | `std.simd` | public | `STD_EXPERIMENTAL` | absent (tracked gap) | `experimental` (31 indexed) | Native SIMD (`arm64` NEON verified; `x86_64` AVX/SSE `UNKNOWN` on macOS host) | Bundled `std/simd/` | Classified `STD_EXPERIMENTAL`; missing `@experimental` marker (no W0113) tracked in `KOV-1653` |

### C. Experimental `std.obs` & `std.contracts` Visibility

| Package | Canonical Import | Visibility | Manifest Tier | Source `@experimental` Marker | `kova query` Discovery | Offline Source | Enforcement / Replacement Path |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `std.obs` | `std.obs` (`std.obs.trace`, `std.obs.logging.*`, `std.obs.narrow_cap`, ...) | public (experimental) | `STD_EXPERIMENTAL` | present (17/19 files; emits `W0113` unless opted in via `allow_experimental = ["std.obs"]`) | `experimental` (18 indexed in `std.obs`; `std.obs.Counter` excluded via `query_excluded_symbols`) | Bundled `std/obs/` | Opt in via `allow_experimental = ["std.obs"]` in `mod.kova`; cloud-native OTLP export via `x.otel` |
| `std.contracts` | KOV-1690 contract helpers; `std.contracts.axioms` erased `@ghost` kernel for `kova verify` | `internal` | `INTERNAL_ONLY` | absent | Excluded (`0` query results; `kova std std.contracts --compact` fails closed) | Bundled `std/contracts/` (mixed visibility) | External imports of `std.contracts.{math,bytes,collections,sim_caps}` rejected with `E0925`; use built-in `@requires`/`@ensures`/`@invariant` |
