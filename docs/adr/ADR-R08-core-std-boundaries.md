# ADR-R08: Core Std Admission, Public Dependency Contract, and Ecosystem Extraction

- **Status**: Accepted for R08; extraction execution deferred to R09 and R10
- **Task**: `KOV-1055` (`P-KOV-117 R08`)
- **Baseline**: `origin/main` at `ad43a1fa` (2026-12-08)
- **Owner**: R08 compiler boundary; R09 data/config; R10 extended std; R13 developer tools
- **Machine contract**: `contracts/std_core_manifest.json` (schema version 1)
- **Enforcement**: `scripts/audit_std_core_boundaries.py`

## Decision

Core Std is the minimum source surface required to bootstrap, build, test, and
observe a Kova project without an ecosystem fetch. Every other top-level
`std.*` or `x.*` package is assigned an extraction tier and a target repository
in the manifest. A package is not admitted to Core because it is popular, small,
or currently in `std/`; it must be in the compiler closure, the runtime/tooling
backbone, or a stable language/host primitive with no lower-layer alternative.

The manifest is a ratchet, not descriptive documentation. It classifies every
top-level package, records the exact files permitted to import
`std.internal.opaque`, and records the only two allowed package-level SCCs.
The auditor fails closed on any unclassified package, any new opaque importer,
any new SCC, any `std.*` or `x.*` import from the runtime, or any `x.*` import
from the compiler.

This ADR deliberately adds no compiler or runtime source. Landing the contract
and auditor now gives R02, R03, and T03 a stable boundary to merge against
without creating a source dependency on the extraction work.

## Stage A and Stage B SDKs

Stage A uses the explicit Tier 0 inputs in `cmake/std_bootstrap_tier0.txt`.
The LZ4 and compression-types sources are Tier 0 for the compiler snapshot
codec even though the release manifest classifies `std.compress` as a battery.

`cmake --build build --target std-precompile` writes package metadata,
deterministic static archives, and a package manifest under
`build/std-sdk/std/cache/<triple>/`. Set `KOVA_STD_TARGETS` to a
semicolon-separated list of supported triples to build multiple overlays.
Each `kova-std-<triple>.tar.gz` can be extracted over an installed SDK. The
bundled sources provide generic bodies and legacy package dependency and
ABI information when compiling consumers.

The SDK's `index/std_capability_index.json` lists Stable and Beta entry
points using a shared `std.` prefix. Core packages default to Stable and
batteries default to Beta. A manifest entry may specify its stability
explicitly. `kova std <package> --compact` reads the corresponding public
signature slice directly from the installed or build index.

## Live Inventory and Closure

The baseline was re-derived from the checkout, not copied from the exploratory
audit note. The inventory is exact for this commit:

| Surface | Top-level packages | Keel files | Keel LOC |
| :--- | ---: | ---: | ---: |
| `std/` | 54 | 224 | 82,993 |
| `x/` | 2 | 2 | 5,352 |
| **`std/` + `x/`** | **56** | **226** | **88,345** |

The 54 `std/` packages comprise 53 directories plus the legacy root module
`std/std_test.kova`. Non-Keel assets under `std/` are not part of the Keel
package graph: 20 README/contract/attribute files, two Unicode generator
scripts, six `std.wasm` loader `.mjs` files, and three `std.web` `.mjs` files
(36 non-Keel files total). `x/` contains exactly `x.toml` and `x.yaml`, one
Keel file each.

### Compiler closure

The compiler root is selected as `compiler/` when present, otherwise
`stage1/`. At this baseline only `stage1/` exists. The exact direct closure is
19 packages:

`std.bytes`, `std.collections`, `std.compress`, `std.crypto`, `std.encoding`,
`std.fmt`, `std.internal`, `std.json`, `std.math`, `std.mem`, `std.net`,
`std.path`, `std.process`, `std.rand`, `std.sync`, `std.task`, `std.text`,
`std.unicode`, `std.workspace`.

The transitive closure is 21 packages: the direct set plus `std.err` and
`std.io`. There are **zero** `x.*` imports in the compiler. The compiler uses
`std.unicode.text.{default_nfc_limits,nfc}` only for canonical input-path
normalization, `std.compress.types` and `std.compress.lz4` for the bounded flat
snapshot codec, one `std.net` file for the persistent test host, and one
`std.rand` file for observability client randomness.

### Runtime boundary

The runtime root is `rt/` (or `runtime/` in a future layout). It has 55 Keel
files and **zero** direct or transitive `std.*` / `x.*` imports. The auditor
checks this independently of std classification, so a future runtime import
cannot be masked by adding a manifest entry.

## Package Disposition

The columns below are the public admission contract. “Cost” is the current
source footprint, not a proposed post-split estimate. “Opaque” is the number of
files with a direct `std.internal.opaque` import. “Compiler” means the package
is in the 21-package transitive closure.

### Core: retain in `kova-pl/kova`

| Package | Files / LOC | Actual package dependencies | Compiler | Opaque | Admission decision |
| :--- | ---: | :--- | :---: | ---: | :--- |
| `std.alloc` | 1 / 271 | — | No | 0 | Allocation vocabulary used by the runtime-facing language surface. |
| `std.bytes` | 3 / 832 | `std.internal` | Yes | 0 | Canonical byte buffers and wire views; every serialization boundary depends on it. |
| `std.collections` | 19 / 5,674 | `std.bytes`, `std.internal`, `std.mem`, `std.sync`, `std.task` | Yes | 1 | Core containers. The `sync`/`task` edges are SCC debt, not an extraction boundary. |
| `std.contracts` | 3 / 68 | — | No | 0 | Language-level contract vocabulary; tiny and dependency-free. |
| `std.crypto` | 2 / 1,375 | `std.bytes`, `std.encoding`, `std.internal`, `std.json` | Yes | 0 | SHA-256, BLAKE3, and Ed25519 are toolchain identity and artifact-integrity primitives. |
| `std.diag` | 5 / 1,424 | `std.cli`, `std.collections`, `std.internal`, `std.json` | No | 0 | Stable diagnostic model rendering. Must lose the `std.cli` edge before CLI leaves core. |
| `std.encoding` | 2 / 1,424 | `std.bytes`, `std.internal` | Yes | 0 | UTF-8/base64/hex primitives used by crypto, compression, SQL, and HTTP. |
| `std.err` | 1 / 661 | `std.internal`, `std.mem` | Transitive | 1 | Error carrier used by `std.task`; stays with the concurrency core. |
| `std.fmt` | 1 / 301 | `std.internal` | Yes | 0 | Formatting is a language/tooling primitive and a diagnostics dependency. |
| `std.fs` | 4 / 2,376 | `std.bytes`, `std.collections`, `std.internal`, `std.path` | No | 1 | Host filesystem capability model used by testing, workspace, and MCP. |
| `std.internal` | 2 / 100 | — | Yes | 0 | Private bootstrap ABI namespace. It stays in `kova-pl/kova`; external consumers may not import it. |
| `std.io` | 1 / 616 | `std.bytes`, `std.internal` | Transitive | 1 | Reader/Writer and stream vocabulary; `std.compress` pulls it into the compiler closure. |
| `std.iter` | 7 / 1,210 | `std.collections`, `std.mem`, `std.task` | No | 0 | Iterator vocabulary used by the standard library and test/tooling surfaces. |
| `std.json` | 7 / 2,745 | `std.internal` | Yes | 1 | Build manifests, protocol payloads, diagnostics, and JSON Schema all need it. |
| `std.math` | 1 / 432 | `std.collections`, `std.fmt`, `std.internal` | Yes | 0 | Scalar arithmetic and checks are language/runtime primitives. |
| `std.mem` | 1 / 645 | `std.internal` | Yes | 1 | Arena, island, and allocation manager vocabulary; the opaque handle source lives here. |
| `std.meta` | 1 / 20 | — | No | 0 | Compile-time wire-shape description is part of the language reflection contract. |
| `std.net` | 9 / 2,079 | `std.bytes`, `std.encoding`, `std.fmt`, `std.internal`, `std.sync`, `std.text` | Yes | 1 | Core TCP/UDP and address primitives; TLS and the persistent test host require it. |
| `std.obs` | 6 / 1,663 | `std.bytes`, `std.collections`, `std.fmt`, `std.json`, `std.mem`, `std.task`, `std.text` | No | 0 | Structured logging and observability are first-class toolchain output. |
| `std.os` | 1 / 398 | `std.bytes`, `std.collections`, `std.encoding`, `std.fmt`, `std.internal`, `std.text` | No | 1 | Environment/snapshot primitives used by dotenv, testing, and CLI adapters. |
| `std.path` | 1 / 1,103 | `std.collections`, `std.internal` | Yes | 0 | Canonical path parsing and confinement; imported by the compiler and filesystem layer. |
| `std.process` | 1 / 394 | `std.bytes`, `std.collections`, `std.internal` | Yes | 1 | Command construction and process handles are build-driver primitives. |
| `std.rand` | 1 / 177 | `std.bytes`, `std.collections` | Yes | 0 | Small CSPRNG/PRNG surface used by the observability client and UUIDs. |
| `std.signal` | 1 / 194 | `std.internal`, `std.task` | No | 1 | Cancellation/signal integration needed by the runtime-facing task model. |
| `std.sync` | 6 / 2,639 | `std.bytes`, `std.collections`, `std.internal`, `std.mem`, `std.task` | Yes | 1 | Core locks/channels. SCC A is explicitly retained as baseline debt. |
| `std.task` | 1 / 530 | `std.err`, `std.internal`, `std.mem`, `std.sync` | Yes | 1 | Core cancellation/task vocabulary; SCC A is explicitly retained. |
| `std.testing` | 6 / 3,296 | `std.bytes`, `std.collections`, `std.fmt`, `std.fs`, `std.internal`, `std.json`, `std.mem`, `std.os`, `std.rand`, `std.task`, `std.text` | No | 0 | The standard test harness must work without an external package fetch. |
| `std.text` | 5 / 1,607 | `std.collections`, `std.internal` | Yes | 0 | UTF-8 text scanning and byte/string primitives are compiler vocabulary. |
| `std.time` | 3 / 2,614 | `std.bytes`, `std.collections`, `std.crypto`, `std.fmt`, `std.internal` | No | 0 | Clocks and civil time are core; the 1,721-line timezone table is a future optional-data split. |
| `std.tls` | 1 / 154 | `std.bytes`, `std.internal`, `std.net` | No | 1 | Core TLS handle contract needed by `std.net` consumers and HTTP extraction. |
| `std.unicode` | 8 / 5,560 | `std.collections`, `std.internal` | Yes | 0 | Keep NFC normalization and the minimum UTF-8/property core; extract extended segmentation/property data to `kova-pl/text` in R10. |
| `std.workspace` | 2 / 984 | `std.collections`, `std.internal`, `std.text` | Yes | 0 | Manifest and workspace governance are compiler/build-system primitives. |

### `extract_r09`: data, config, and catalog formats

| Package | Files / LOC | Actual package dependencies | Target repository | Cost / default | Admission or rejection rationale |
| :--- | ---: | :--- | :--- | :--- | :--- |
| `std.config` | 2 / 1,158 | `std.diag`, `std.dotenv`, `std.json`, `std.meta`, `std.text`, `std.time`, `x.toml`, `x.yaml` | `kova-pl/data` | Optional package; no compiler cost | Generic layering is useful, but the format adapters belong outside core. SCC B must be broken first. |
| `std.csv` | 1 / 1,357 | `std.collections`, `std.config`, `std.diag`, `std.fmt`, `std.internal`, `std.json`, `std.meta` | `kova-pl/data` | Optional; no compiler cost | Tabular data is ecosystem functionality. Remove the config edge by taking options explicitly. |
| `std.dotenv` | 1 / 836 | `std.config`, `std.diag`, `std.fmt`, `std.internal`, `std.os` | `kova-pl/data` | Optional; no compiler cost | A file-format adapter, not a language primitive. Move with the config bundle after SCC B is inverted. |
| `std.hash` | 3 / 824 | `std.encoding` | `kova-pl/data` | Optional; no compiler cost | CRC/xxHash are data-integrity utilities. SQL needs only `std.hash.crc`; keep the `std.crypto` core hash APIs separate. |
| `std.schema` | 9 / 3,125 | `std.collections`, `std.fmt`, `std.internal`, `std.json`, `std.regex`, `std.text` | `kova-pl/data` | Optional; no compiler cost | JSON Schema is a data-domain package. It depends on regex and private internal ABI, so audit both before extraction. |
| `std.sql` | 6 / 2,380 | `std.bytes`, `std.collections`, `std.encoding`, `std.fs`, `std.hash`, `std.internal`, `std.mem`, `std.text` | `kova-pl/data` | Optional; no compiler cost | Storage/engine and platform file bindings are ecosystem data infrastructure. `std.hash` is only needed for CRC. |
| `x.toml` | 1 / 2,379 | `std.config`, `std.diag`, `std.fmt`, `std.internal`, `std.json`, `std.meta`, `std.time` | `kova-pl/data` | Optional; no compiler cost | Pure format codec. Its reverse edge into `std.config` is the second half of SCC B. |
| `x.yaml` | 1 / 2,973 | `std.config`, `std.diag`, `std.fmt`, `std.internal`, `std.json` | `kova-pl/data` | Optional; no compiler cost | Pure format codec with bounded expansion/alias policy. Move with TOML only after SCC B is inverted. |

### `extract_r10`: extended std and protocol layer

| Package | Files / LOC | Actual package dependencies | Target repository | Cost / default | Admission or rejection rationale |
| :--- | ---: | :--- | :--- | :--- | :--- |
| `std.archive` | 6 / 1,568 | `std.bytes`, `std.fmt`, `std.text` | `kova-pl/data` | Optional; no compiler cost | Tar/PAX is a data-format implementation with zero extern bindings and no compiler callers. |
| `std.cache` | 5 / 1,063 | `std.collections`, `std.internal`, `std.json`, `std.sync`, `std.task` | `kova-pl/extras` | Optional; no compiler cost | S3-FIFO is a service utility. It must lose the opaque import and direct runtime bindings before extraction. |
| `std.compress` | 23 / 13,368 | `std.bytes`, `std.collections`, `std.encoding`, `std.fmt`, `std.io`, `std.mem`, `std.text` | `kova-pl/data` | Optional; one compiler file imports `types` + `lz4` | The #334 leaf import already decouples compiler symbols. Keep a minimal LZ4 block codec in core or move it to a compiler-internal module before the full codec suite leaves. |
| `std.extract` | 1 / 116 | — | `kova-pl/data` | Optional; no compiler cost | Bitpack readers are specialized data decoding. Pure Kova, no compiler callers. |
| `std.http` | 22 / 4,967 | `std.bytes`, `std.collections`, `std.encoding`, `std.fmt`, `std.internal`, `std.mem`, `std.net`, `std.resilience`, `std.sync`, `std.task`, `std.text`, `std.tls` | `kova-pl/net` | Optional; no compiler cost | HTTP/WebSocket is a protocol layer, not a bootstrap primitive. `server.kova` has direct opaque debt; `wire.kova` uses the type implicitly through its sibling and needs an explicit-import cleanup. |
| `std.regex` | 3 / 865 | `std.collections`, `std.internal` | `kova-pl/text` | Optional; no compiler cost | Regex engines are text-domain features. Remove it from the Wasm base list; schema keeps the dependency until its own extraction. |
| `std.resilience` | 1 / 201 | `std.cache`, `std.task` | `kova-pl/extras` | Optional; no compiler cost | Token buckets and retry policy are service middleware. Extract after cache; HTTP currently imports it. |
| `std.semver` | 4 / 811 | — | `kova-pl/extras` | Optional; no compiler cost | Version/range policy is package-manager ecosystem logic, not the compiler language core. Replace private `extern "C"` decls with core public imports during extraction. |
| `std.url` | 3 / 1,130 | `std.collections`, `std.internal` | `kova-pl/text` | Optional; no compiler cost | URL parsing is a protocol/text utility. Remove it from the Wasm base list. |
| `std.uuid` | 1 / 378 | `std.bytes`, `std.rand`, `std.time` | `kova-pl/extras` | Optional; no compiler cost | Identifier generation is application infrastructure; core already exposes its dependencies. |
| `std.validate` | 1 / 135 | `std.fmt`, `std.json` | `kova-pl/data` | Optional; no compiler cost | Validation rules are application data policy, not a bootstrap primitive. |

### `optional_sdk`: tooling and SDK assets

| Package | Files / LOC | Actual package dependencies | Target repository | Owner | Cost / default | Decision |
| :--- | ---: | :--- | :--- | :--- | :--- | :--- |
| `std.cli` | 13 / 3,606 | `std.bytes`, `std.collections`, `std.fmt`, `std.internal`, `std.text` | `kova-pl/extras` | R13 | Optional SDK; no compiler cost | Keep developer-tooling coordination in R13. First remove the `std.diag -> std.cli` edge or move its ANSI helper. |
| `std.mcp` | 5 / 1,460 | `std.bytes`, `std.collections`, `std.fs`, `std.io`, `std.json`, `std.mem`, `std.path`, `std.process`, `std.text` | `kova-pl/extras` | R13 | Optional SDK; no compiler cost | MCP is an editor/agent integration surface. It has a direct runtime-stdio binding to audit before release. |
| `std.std_test` | 1 / 79 | — | `kova-pl/kova` | R08 | Legacy shim; zero cost | Fold into `std.testing` or remove after the compatibility window; it stays classified so a silent orphan cannot appear. |
| `std.wasm` | 0 / 0 | JS loader assets; `std.web` ESM runtime | `kova-pl/kova` | R13 | SDK assets; zero compiler cost | Six loader `.mjs` files and no Keel package module. Keep under SDK governance; do not model it as a core Keel package. |
| `std.web` | 0 / 0 | Three ESM runtime/sidecar files | `kova-pl/kova` | R13 | SDK assets; zero compiler cost | The `std.wasm` loaders import `std/web` ESM assets relatively. This is a documented SDK edge, not a Keel package SCC. |

### Cost summary

Core is 32 top-level packages and 113 Keel files. R09 is 8 packages and 24
files (22 under `std/`, 2 under `x/`). R10 is 11 packages and 70 files.
Optional SDK is 5 packages and 19 files (including the root `std_test.kova`;
`std.wasm` and `std.web` have no Keel files). The classification total is 56
packages and 226 Keel files, exactly matching the live tree. The migration
target is to remove 24 packages and 113 Keel files from the bootstrap-bound
core surface while retaining compiler-required leaves.

## Structural Blockers and Resolution Plan

### SCC A: `std.collections <-> std.sync <-> std.task`

This is baseline core debt, not an extraction blocker. `collections` imports
`sync` for `CoMutex` and `task` for cancellation-aware operations; `sync`
imports `collections` for queues/views and `task` for ambient cancellation;
`task` imports `sync` for completion/channel primitives. All three packages
stay in Core, and the manifest explicitly allows exactly this three-member
cycle. The rule is zero new cycles; this one is cleanup debt tracked by R08.

Resolution: introduce a narrow private capability module (or split the
collection mutex/queue adapters into `std.collections.sync_adapter`) so the
public containers do not need the full synchronization package. No extraction
PR may add a fourth member to this SCC.

### SCC B: `std.config <-> std.dotenv <-> x.toml <-> x.yaml`

This is the hard pre-R09 blocker. `std.config.layers` imports dotenv, TOML, and
YAML adapters; `std.dotenv` imports `std.config` to produce `ConfigLayer`; and
`x.toml` / `x.yaml` import `std.config` for `ConfigLayer`, `ConfigValue`,
`load`, and `resolve`. Moving any one package alone creates a compiler-visible
external-repo cycle or a dangling core dependency.

Resolution (required before any R09 extraction):

1. Define a format-neutral `ConfigSource`/`ConfigLayer` contract in core
   `std.config` with no imports of dotenv, TOML, or YAML.
2. Move format adapters (`config_load_toml`, `config_load_yaml`,
   `config_load_dotenv`) out of `std.config.layers` into the corresponding
   ecosystem packages or a neutral `kova-pl/data` adapter package.
3. Have `x.toml` and `x.yaml` consume only the public core contract; never
   import back into `x.toml`/`x.yaml` from `std.config`.
4. Move `std.dotenv`, `x.toml`, and `x.yaml` together in one R09 extraction
   train, with a deprecation re-export window.
5. Delete SCC B from `known_scc_cycles` in the manifest in the same PR that
   removes the last edge; the auditor will then reject its reintroduction.

The manifest intentionally records SCC B until that inversion lands. This is
an explicit baseline allowlist, not an endorsement of the dependency.

### `std.internal.opaque` and private `extern "C"` leakage

There are 16 direct import sites in the live tree, all in `std/`; the manifest
records the exact file paths and zero others. The extraction-sensitive sites
are `std.cache/cache.kova` and `std.http/server.kova`. `std.http/wire.kova`
uses `OpaqueHandle` through sibling visibility without a direct import; it must
be made explicit-import clean when the package is extracted.

Extern-binding audit for extraction candidates:

| Package | Files with extern `"C"` | Declarations | Required action before extraction |
| :--- | ---: | ---: | :--- |
| `std.cache` | 3 | 12 | Replace `OpaqueHandle` with a public typed handle in `std.mem`/`std.io`; keep only public runtime ABI calls. |
| `std.http` | 1 | 32 | Replace `server.kova` opaque handle and the implicit `wire.kova` use with a public socket/shutdown capability. Audit the 32 `keel_http_*` calls against `include/keel/runtime/`. |
| `std.sql` | 2 | 37 | Audit OS mutex/condition and file I/O declarations; do not let platform syscalls leak through a private namespace. |
| `std.schema` | 1 | 1 | Replace `keel_buf_take_text_value` with a public core buffer API or a pure-Kova implementation. |
| `std.cli` | 2 | 3 | Audit `getenv`/`strlen`/`read` platform bindings; move them behind `std.os`/`std.io`. |
| `std.mcp` | 1 | 4 | Audit `keel_rt_host_*` stdio/host declarations and route through public runtime ABI. |
| `std.url` | 1 | 3 | Replace private string/buffer calls with public core helpers. |
| `std.semver` | 2 | 7 | Replace private string/buffer calls with public core helpers. |

Contract rule: an extracted package may import only public `std.*` modules. It
may not import `std.internal.*`, and it may not declare a private `extern "C"`
binding that duplicates a runtime entry point. The opaque allowlist is a
file-level baseline, so adding a new importer inside an already-listed package
still fails. Each extraction must remove its allowlist entries rather than
carry them into an external repository.

### `std.diag -> std.cli`

`std.diag/render.kova` imports `std.cli.term.{Ansi}`. This is the only
package-level diagnostic-to-CLI edge and prevents a clean R13 split. Resolution:
move ANSI/terminal capability formatting into `std.fmt` (or a small
`std.diag.ansi` module) and invert the dependency. Until then, `std.cli` is
classified `optional_sdk`, and the edge is a named prerequisite for R13.

### `input_discovery_index`: NFC core versus extended Unicode

`compiler/opt/input_discovery_index.kova` imports
`std.unicode.text.{default_nfc_limits, nfc}` for canonical input-path
normalization. `std.unicode.text` is 2,066 LOC of segmentation, UTF-8 helpers,
NFC, and generated tables; `std.unicode.properties` is another 3,494 LOC of
property/query tables. The whole package is not a reasonable compiler
dependency. Resolution:

- Retain a minimal NFC normalization entry point plus the property/table subset
  it actually reads in core `std.unicode`.
- Extract extended grapheme segmentation, case folding, property queries, and
  non-NFC generated data to `kova-pl/text` in R10.
- Keep the compiler import pointing only at `std.unicode.text.{default_nfc_limits,nfc}`
  until the NFC module is explicitly split; do not move the compiler to a text
  ecosystem package.

### Zero `compiler -> external-repo -> compiler` source cycle

No compiler source may import `x.*` or an external data/text/net repository,
and no extracted package may import compiler source. Compiler-only primitives
(bounded decompression framing, NFC, artifact hashing, manifest parsing) stay in
Core Std or a compiler-internal module. The auditor enforces the first half
(compiler imports zero `x.*`); the manifest ownership plus package CI review
enforces the external-repo half. A future extraction that needs a compiler
symbol must provide a core/public ABI module, not a reverse source import.

## Wasm Base-Package Audit

The base-package list is now centralized in
`compiler/host_wasm_std_policy.kova` rather than duplicated in
`host_wasm_classify.kova` and `host_artifact_cache_store.kova`; both consumers
call `wasm_is_standard_package` / `wasm_is_base_package`. The current
`WASM_STD_PACKAGES` array has 16 entries:

`std_core`, `std.alloc`, `std.mem`, `std.bytes`, `std.collections`, `std.json`,
`std.err`, `std.fmt`, `std.iter`, `std.encoding`, `std.regex`, `std.url`,
`std.text`, `std.compress`, `std.cache`, `std.internal.opaque`.

This list is still broader than the admitted core: `std.regex`, `std.url`,
`std.compress`, and `std.cache` are extraction targets, and
`std.internal.opaque` is private debt. The Wasm list also omits several core
packages that are not currently relevant to the classifier (`std.crypto`,
`std.path`, `std.workspace`, etc.). R10 must replace this list with a table
derived from the manifest's `core` tier, then remove the four extraction
targets and the private opaque entry. Until that table exists, the Wasm list
is architecture debt, not the admission source of truth.

## Compatibility, Offline Vendor, and Rollback Policy

- **Target repositories**: `kova-pl/kova` owns core; `kova-pl/data` owns R09
  data/config; `kova-pl/text` owns regex/URL/Unicode extensions;
  `kova-pl/net` owns HTTP/protocols; `kova-pl/extras` owns service/tooling
  utilities. The optional SDK (`std.wasm` and `std.web`) remains a
  `kova-pl/kova` asset owned by R13.
- **Offline/vendor**: every extracted package ships a `kova.mod` with exact
  version bounds and a lockfile-compatible dependency graph. `kova fetch
  --vendor` must be sufficient for an air-gapped build; no extraction may
  require host Unicode databases, network access at build time, or a
  non-vendored system package.
- **Compatibility window**: one minor version with a re-export/deprecation
  shim for moved `std.*` / `x.*` paths. Remainder diagnostics must name the
  target package, the manifest tier, and the migration action. A hard removal
  is allowed only after the window and a corresponding audit budget update.
- **Cost defaults**: core packages are required and unversioned in the
  bootstrap; R09/R10 packages are optional dependencies with zero default
  compiler closure; SDK packages are opt-in for the affected tooling target.
- **Rollback evidence**: each extraction lands as one reviewable PR containing
  the manifest tier change, the compatibility shim, the moved package's
  `kova.mod`, and CI evidence for Linux/macOS/Windows/Wasm plus Stage-2 ==
  Stage-3 bootstrap. Revert is a single git revert of that PR. The manifest
  and auditor in this ADR are the rollback guard: a revert that restores an
  extracted package must also restore its classification and SCC/opaque
  allowance in the same commit.

## Ratchet Semantics

`contracts/std_core_manifest.json` declares `schema_version: 1`, the inventory
baseline, every top-level package's tier/target/owner, the per-file
`allow_internal_opaque` list, and `known_scc_cycles`. Empty opaque lists are
serialized uniformly so every package has the same shape.

`scripts/audit_std_core_boundaries.py` is Python 3 standard-library only. It:

1. auto-detects populated `compiler/`/`stage1/` and `rt/`/`runtime/` roots;
   empty legacy directories are ignored, and if both legacy and new roots are
   populated, both are scanned and a transition-coexistence violation fails
   the gate;
2. classifies every top-level directory and root `.kova` module in `std/` and
   `x/`;
3. tokenizes top-level import statements after masking line comments, nested
   block comments, and quoted strings, including `lazy import`, aliases,
   grouped items, multi-line imports, and whitespace around dots; ordinary
   same-package imports are not package edges, but a module resolved back to
   its own source file is preserved as a package self-edge for SCC detection;
4. detects package-level SCCs with Tarjan's algorithm and compares them to the
   explicit allowlist by member set;
5. checks runtime imports of `std.*`/`x.*`, compiler imports of `x.*`, and
   opaque imports against exact file paths;
6. emits a deterministic JSON report with `ok`, roots, inventory, per-check
   evidence, warnings, and violations, and exits nonzero on any violation.

Stale manifest entries and stale allowlist entries are warnings, not silent
passes. New packages, new cycles, new opaque importers, and new runtime/compiler
edges are errors. This lets a package move in R09/R10 remove its allowance in
the same PR without weakening the gate.

## Acceptance and Verification

- `python3 scripts/audit_std_core_boundaries.py --json` exits 0 on the live
  tree and reports 56 packages, 224 `std` Keel files, 2 `x` Keel files, the
  populated runtime/compiler roots (currently `rt`/`stage1`), and exactly the
  two recorded SCCs.
- `python3 -m unittest tests/tooling/test_std_core_boundaries.py -v` covers the
  live pass and five fail-closed fixtures: unclassified package, runtime
  `std.text` import, compiler `x.yaml` import, new opaque import, and new SCC.
  It also covers the `stage1/` -> `compiler/` and `rt/` -> `runtime/`
  transitions, populated legacy/new coexistence failures, empty legacy
  directory handling, `lazy`/multi-line/comment-masked imports, and a
  singleton self-import ratchet failure.
- The ADR contains no host-specific absolute paths or local environment
  identifiers. The manifest and auditor contain repository-relative paths only.

## Consequences

**Positive**: the compiler and runtime are protected by a small, reviewable
source contract; extraction owners have a deterministic target and cost record;
the Wasm whitelist has a single documented source and a removal plan; and R02,
R03, and T03 can merge without touching compiler/runtime source.

**Negative**: SCC B remains open until R09, and SCC A until the container
cleanup lands. The opaque and extern audits are intentionally conservative;
some extraction PRs will spend effort exposing or replacing private ABI that
currently “works by proximity.” The manifest must be updated in every
extraction PR, which is the intended friction: a package cannot drift out of
core silently.

**Follow-ups**:

- R09: invert SCC B and extract R09 packages with the deprecation shim.
- R10: replace the Wasm whitelist with a manifest-derived core table; split
  LZ4 and NFC; extract R10 packages and remove their opaque allowances.
- R13: decouple `std.diag` from `std.cli`, then settle the CLI/MCP/SDK
  boundaries.
- R02/T03/R03: preserve the `compiler/` or `stage1/` fallback contract and do
  not add reverse source imports to extracted repositories.
