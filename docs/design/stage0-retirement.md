# Stage-0 C++ Frontend Retirement

> **Status**: Checkpoint 1 complete. Checkpoint 2 is the next migration gate.
> **Scope**: `stage1/`, `src/frontend/`, `src/sema/`, `src/ir/`, `keel_build`, and the Stage-0 bootstrap path

---

## Checkpoint 1 — Stage-0 C++ Frontend Frozen as Bootstrap Seed Only

The freeze starts at the Architecture Ablation Report §6 baseline, `8cb2111`.
All new language and UI features target Stage-1 exclusively, including syntax,
type checking, lowering, diagnostics, formatting, and tooling support.

- Preserve the seed language and formatter in `src/{frontend,sema,ir}/` and
  the corresponding headers. Limit changes there to fixes that keep the
  frozen seed able to compile Stage-1.
- Use `keelc-bootstrap` for a source cold start and seed verification.
  Configure `-DKEELC_BOOTSTRAP=/absolute/path/to/keelc` to build Stage-1 with a
  prebuilt compiler. Verify the Stage-2/Stage-3 fixed point when replacing a seed.
- Use Stage-1 snapshots as the source of semantic body facts. Stage-1 emits
  calls, context uses, manager scopes and retention edges, allocation sites,
  and inferred effects, including `may_evacuate` and `may_cold_err`. The
  C++ bridge validates and decodes the JSON. Missing required facts or invalid
  records fail with a diagnostic. Syntax-only checks and source errors
  explicitly mark body facts unavailable.

### Seed migration sentinels

At `8cb2111`, the **228 dual-compiler seed cases** are the expanded calls to
`verify` in `scripts/verify_stage1_parity.sh <build-dir> --gate=all`. Each case
runs `keelc-bootstrap` and public `keelc` on the same input and compares exit
status and stdout. Negative cases also compare the primary diagnostic code
and check source spans where the fixture specifies them.

| Script entry point | Seed cases to preserve |
| :--- | :--- |
| `verify_core` | The `verify` calls for scalar and error types, package visibility, ownership, effects, context, annotations, comptime, templates, const generics, dyn traits, patterns, select, runtime access, and project/import resolution |
| `verify_struct_field_defaults` | Defaults, diagnostics, package visibility, and generated metadata consumers that enter through `verify` |
| `verify_v1` | Bounded-container success and marked-diagnostic fixtures routed through `verify` |
| `--gate=all` fixture loops | Positive and negative cases from `tests/stage1_conformance/`, examples, `tests/pass/`, and `tests/fail/`, plus the RFC 2 import/context and path-with-spaces cases |

Keep these cases as a migration sentinel while the source seed is supported.
The report's static count of 503 covers the broader gate, which includes
Stage-1 conformance, formatter checks, and dedicated metadata checks.
Put new frontend feature coverage in the Stage-1 conformance or tooling suites.

---

## 1. What Is Already Self-Hosted

The normal, multi-stage `keelc` is the Stage-1 compiler. Its lexical, parsing,
semantic, formatting, and KIR-generation work is implemented in `stage1/*.keel`.
The C++ code retained in that binary is the LLVM/LLD backend, host services, and
the CLI/tool shells.

| Surface | Stage-1 implementation | Remaining C++ shell | State |
| :--- | :--- | :--- | :--- |
| `keelc check` | `stage1/lexer.keel`, `parser.keel`, `sema_json.keel` | Multi-file/watch checks and legacy fallbacks route through `run_check_cli` | Self-hosted |
| `keelc build` | `stage1/keelc_s1.keel` frontend to KIR | Project resolution (`keel.mod`), LLVM/LLD backend | Self-hosted frontend |
| `keelc run` | Same KIR path as `build` | Host process launch | Self-hosted frontend |
| `keelc test` | Same KIR path plus Stage-1 test synthesis | Host process launch; doctest dispatch remains in C++ tools | Self-hosted frontend |
| `keelc emit-header` | Stage-1 KIR generation | C header emission in `keel_driver` | Self-hosted frontend |
| LSP analysis | `stage1_analyze_snapshot` | JSON-RPC framing and protocol state in `src/driver/lsp.hpp` | Self-hosted analysis |
| LSP formatting | `stage1_format_source` | LSP edit/range plumbing | Self-hosted formatter |
| `keelc fmt` | `stage1/fmt.keel`, `fmt_layout.keel`, `fmt_rules.keel` | File walking, `--check`/`--stdin`, atomic replacement | Self-hosted formatter |
| `keelc lint` | Stage-1 snapshot is preferred | Stage-0 fallback and C++ tool policy still linked | Stage-1-first, not retired |
| `keelc doc` | Stage-1 snapshot is preferred | Documentation model and renderer remain C++ | Stage-1-first, not retired |

Key formatter files:

- `stage1/fmt.keel` - trivia-preserving scanner, template strings, comments,
  error sentinels.
- `stage1/fmt_layout.keel` - delimiter validation, line layout, line wrapping,
  idempotent re-rendering.
- `stage1/fmt_rules.keel` - spacing, prefix operators, binders, import sorting.
- `stage1/keelc_s1.keel` - exports `stage1_format_source` and
  `stage1_format_available`.
- `src/driver/stage1_bridge.cpp` - weak-linked formatter bridge using
  `KEELFMT1\n` for success and `KEELFMTE1\n` for errors.

The self-hosted formatter never calls `keel::Formatter::format`. The C++ fallback
in `src/driver/fmt_tool.hpp` and `src/driver/lsp.hpp` is selected only when no
Stage-1 formatter is linked, which is the `keelc-bootstrap` case.

---

## 2. Checkpoint 2 — Decouple the Public Compiler Link Graph

Current target graph:

```text
keel_frontend -> keel_common
keel_comptime -> keel_frontend
keel_sema -> keel_frontend keel_build
keel_ir -> keel_sema
keel_codegen -> keel_ir keel_build keel_rt
keel_build -> keel_frontend
keel_driver -> keel_codegen keel_build keel_comptime
keelc-bootstrap -> keel_driver
```

The public `keelc` self-link path obtains `keel_backend_libs.rsp` from the
`keelc-bootstrap` link line via `scripts/gen_backend_rsp.py`. Give the public
compiler its own host/backend response file and remove these paths from its
link closure.

| Current link path | Checkpoint 2 target |
| :--- | :--- |
| `keel_build -> keel_frontend` | Route manifest, dependency, import discovery, and `build_cfg` readers through Stage-1 |
| `keel_driver -> keel_comptime -> keel_frontend` and driver/tool fallbacks | Keep the C++ evaluator, loader, and lexer/parser/checker/lowerer entry points in the private seed link closure |
| `keel_codegen -> keel_ir -> keel_sema` | Give codegen a backend-owned KIR and type model, and link only that model from public `keelc` |
| JSON and C ABI readers in the shared host libraries | Extract the JSON reader and the KIR/ABI metadata they need into neutral targets |

Exit when public `keelc` built via `-DKEELC_BOOTSTRAP` links without
`keel_frontend`, `keel_sema`, `keel_ir`, or `keel_comptime`, and the private
source seed still passes the sentinel corpus and bootstrap fixed point.

Audit commands:

```bash
rg -n '#include "keel/(frontend|sema|ir)/' src include
rg -n 'Lexer|Parser|AstContext|Checker|Lowerer|IrModule' src/build src/driver src/codegen
rg -n 'keel_frontend|keel_sema|keel_ir' CMakeLists.txt
```

### 2.1 `keel_frontend`

Source inventory: `src/frontend/lexer.cpp`, `parser.cpp`, `formatter.cpp`;
headers in `include/keel/frontend/`.

Production callers that still need migration:

| Caller | Use | Required replacement |
| :--- | :--- | :--- |
| `src/build/manifest.cpp` (`KeelReader::KeelReader`, line 124) | Lexes `keel.mod`, `keel.work`, and lock data | Stage-1 manifest bridge or a pure-Keel manifest reader |
| `src/build/fetch.inc` (`parse_fetch_manifest`, line 52) | Tokenizes dependency manifests | Share the same manifest bridge |
| `src/build/step_dag.cpp` (lines 369-660, 985-1007) | Parses and interprets `build_cfg` with `AstContext` | Stage-1 `build_cfg` evaluator or a Stage-1 snapshot/JSON bridge |
| `include/keel/build/tidy.hpp` (`scan_keel_file`, line 199) | Lexes every project file to discover imports | Use Stage-1 file/import data from `stage1_analyze_snapshot` |
| `src/driver/loader.cpp` | Lexer and FFI syntax for the Stage-0 semantic pipeline | Delete with the Stage-0 module loader |
| `src/comptime/eval.cpp`, `recipes.hpp`, `annotation_pipeline.hpp` | C++ comptime and annotation pipeline over the AST | Retire with Stage-0 sema, or port missing consumers to Stage-1 metadata |
| `src/sema/bmeta.cpp` | Lexer/parser for FFI declaration syntax | Keep only until `.bmeta` import/emit is fully Stage-1 |
| `src/driver/driver.cpp` (Stage-0 pipeline) | `SourceFile`/lexer/parser/sema/IR for bootstrap build/check | Split behind `keelc-bootstrap`; remove from the self-hosted driver |
| `src/driver/fmt_tool.hpp`, `src/driver/lsp.hpp` | C++ formatter fallback | Keep for bootstrap/tests; must never be selected in self-hosted `keelc` |
| `tests/test_frontend.cpp`, `tests/test_pipeline.cpp`, `tests/test_build_system.cpp` | Legacy lexer/parser/formatter/sema tests | Keep until Stage-0 archive; replace with Stage-1 conformance coverage |

### 2.2 `keel_sema`

Source inventory: `src/sema/checker.cpp`, `bmeta.cpp`, and headers including
`checker.hpp`, `type.hpp`, `bmeta.hpp`, `json.hpp`, `query_engine.hpp`, and
`ownership.hpp`.

Production callers that still need migration:

| Caller | Use | Required replacement |
| :--- | :--- | :--- |
| `src/driver/driver.cpp` (`SemanticQuerySession`, `Checker`) | Stage-0 type checking and Stage-0 tooling | Remove the Stage-0 branch from the self-hosted driver |
| `src/driver/loader.cpp`, `semantic_tooling.hpp`, `query_session.hpp`, `baseline.hpp` | Loaded-program and semantic query model | Replace with Stage-1 snapshot APIs; split reusable JSON helpers out of `keel_sema` |
| `src/driver/lint_tool.hpp` (`snapshot_from_stage0`) | Stage-0 lint fallback | Delete the fallback; require `stage1_analyze_snapshot` |
| `src/driver/doc_tool.hpp`, `lsp.hpp` | `sema::Json` parsing plus Stage-0 fallback policy | Extract `sema::Json` into a neutral JSON utility or keep a narrow JSON-only target |
| `src/driver/stage1_bridge.cpp` | `sema::JsonReader` for snapshot decoding | Same JSON utility extraction; this is not a semantic-checking dependency |
| `src/build/bmeta_bin.cpp`, `src/build/fetch.inc` | `sema::Json` parsing | Same JSON utility extraction |
| `src/ir/lower.cpp`, `src/ir/analysis.cpp` | AST, `Checker` result, semantic types | Delete with C++ AST/IR lowering; not needed by Stage-1 KIR production |
| `src/codegen/llvm_backend.cpp` | `sema::TypePool`, `SemTypeId`, semantic type layout | KIR backend must own or import serialized type info without linking `keel_sema` |
| `src/driver/c_interop.hpp` | Semantic types and IR expressions | Move the required ABI/type model into the KIR/backend boundary |
| `tests/test_pipeline.cpp`, `test_lint_check.cpp`, `test_doc_tool.cpp`, `test_llvm_perf.cpp`, `test_tooling_ffi.cpp` | Legacy sema/tool expectations | Keep until target retirement; add Stage-1 equivalents |

### 2.3 `keel_ir`

Source inventory: `src/ir/lower.cpp`, `src/ir/analysis.cpp`; headers under
`include/keel/ir/`.

Production callers that still need migration:

| Caller | Use | Required replacement |
| :--- | :--- | :--- |
| `src/driver/driver.cpp` | Stage-0 `ir::Lowerer`, `TirAnalyzer`, IR dumping | Remove from self-hosted driver; Stage-1 emits KIR directly |
| `src/codegen/llvm_backend.cpp` | Deserializes KIR into `ir::IrModule` and LLVM-lowers it | Replace with a KIR-native codegen IR, or move the retained IR type model into a backend-owned KIR module |
| `src/driver/c_interop.hpp` | IR expression traversal for C headers | Move the required expression model to the KIR backend boundary |
| `tests/test_pipeline.cpp`, `test_llvm_perf.cpp`, `test_dwarf_debug.cpp` | IR lowering/codegen tests | Keep until Stage-0 archive; retain backend-only coverage after the split |

**Deletion blocker:** `src/ir/` cannot be deleted while `keel_codegen` still
depends on `ir::IrModule` and `sema::TypePool`. Milestone 5 must either introduce
a KIR-native backend representation or explicitly retain a small backend-owned
IR extracted out of `src/ir/` and `src/sema/`.

---

## 3. Retirement Milestones

### Milestone 1 - Self-hosted `fmt` [DONE]

- [x] Add pure-Keel formatter split under 500 LOC per file:
  `stage1/fmt.keel`, `stage1/fmt_layout.keel`, `stage1/fmt_rules.keel`.
- [x] Preserve comments, ASI boundaries, raw strings, char literals, and nested
  template strings.
- [x] Handle compact `::`, ranges, closures, binders, generics, attributes,
  pointer types, postfix `?`, unary and binary operators.
- [x] Return errors for invalid templates, unterminated strings/comments, and
  unbalanced delimiters.
- [x] Export `stage1_format_source` / `stage1_format_available` through the
  weak-linked bridge.
- [x] Route self-hosted `keelc fmt` and LSP formatting through Stage-1.
- [x] Verify corpus parity, strict idempotency, and LSP formatting.

Exit evidence:

```bash
build/ws1-fmt-selfhost/keelc fmt --stdin < tests/stage1_conformance/wa55_pos_comptime_bitwise.keel
node editors/vscode/test_lsp_stdio.mjs build/ws1-fmt-selfhost/keelc
```

### Milestone 2 - Prebuilt `-DKEELC_BOOTSTRAP` [DONE]

- [x] Add `KEELC_BOOTSTRAP` as a `CACHE FILEPATH`.
- [x] Reject a configured path that does not exist.
- [x] Use the configured executable directly for the Stage-1 custom command.
- [x] Add `--self-link` for the prebuilt path so the generated Stage-1 compiler
  links the host driver symbols, matching the C++ seed's automatic behavior.
- [x] Mark `keelc-bootstrap` `EXCLUDE_FROM_ALL` when the prebuilt executable is
  supplied.
- [x] Keep the default cold-start command unchanged.

Exit evidence:

```bash
cmake -S . -B build/ws1-fmt-prevboot -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DKEELC_BOOTSTRAP="$(pwd)/build/ws1-fmt-selfhost/keelc"
cmake --build build/ws1-fmt-prevboot --target keelc
test ! -e build/ws1-fmt-prevboot/keelc-bootstrap
build/ws1-fmt-prevboot/keelc --version
```

### Milestone 3 - Migrate Remaining AST Readers

1. Define Stage-1 host entry points for manifest and build-script data:
   - `stage1_parse_manifest` for `keel.mod`, `keel.work`, and lock data.
   - `stage1_evaluate_build_cfg` for `src/build/step_dag.cpp`.
   - Both return schema-versioned JSON or a compact typed response; do not expose
     C++ AST pointers across the bridge.
2. Replace `src/build/manifest.cpp`, `src/build/fetch.inc`, and the `Lexer` loop
   in `include/keel/build/tidy.hpp` with those entry points.
3. Replace the `AstContext` evaluator in `src/build/step_dag.cpp`; after this,
   `keel_build` no longer links `keel_frontend`.
4. Remove Stage-0 lint fallbacks:
   - Delete `snapshot_from_stage0` and the C++ candidate-validation branch from
     `src/driver/lint_tool.hpp`.
   - Make `doc_tool.hpp` and `lsp.hpp` use Stage-1 snapshots unconditionally.
5. Split the C++ Stage-0 driver pipeline from the self-hosted host services:
   - Keep `src/driver/driver.cpp`'s compile/check/build/run path only in the
     `keelc-bootstrap` target.
   - Build a slim self-hosted driver that owns only tool dispatch, project
     resolution, LSP framing, and Stage-1 host callbacks.
6. Extract neutral utilities before deleting libraries:
   - Move `sema::Json`/`JsonReader` to a small JSON target used by the Stage-1
     bridge and build metadata.
   - Move or serialize the semantic type metadata consumed by codegen.

Exit criteria:

- `rg '#include "keel/frontend/' src/build src/driver` returns no production
  hits other than the bootstrap-only target.
- `keel_build` has no `keel_frontend` link dependency.
- `keelc lint`, `keelc doc`, LSP, `keelc fmt`, and `keelc build` all run with
  Stage-1-only parsing and analysis.

### Milestone 4 - Prebuilt Bootstrap Release And Checksums

Produce a versioned bootstrap archive from a release build:

```text
keelc-bootstrap-<version>-<os>-<arch>/
  bin/keelc
  bin/keel_backend_libs.rsp
  lib/libkeel_rt.a
  share/keel/stage1/*.keel
  SHA256SUMS
```

Requirements:

- Rewrite `keel_backend_libs.rsp` for the extracted archive; it must not retain
  absolute paths from the release build directory.
- Keep `keel_backend_libs.rsp` adjacent to `keelc` because `--self-link` reads
  it from `LlvmBackend::executable_directory()`.
- Keep `libkeel_rt.a` at `<prefix>/lib/libkeel_rt.a` or beside `keelc`; the
  runtime resolver checks both locations.
- Either ship compatible LLVM 23/LLD 23 shared libraries and rpaths, or publish
  statically linked bootstrap binaries.
- Add `scripts/verify_bootstrap_release.sh`:
  - download the archive;
  - verify `SHA256SUMS` with `sha256sum`/`shasum -a 256`;
  - extract to a temporary directory;
  - run `keelc --version`;
  - configure with `-DKEELC_BOOTSTRAP=<extracted>/bin/keelc`;
  - build `keelc`;
  - run the Stage-2/Stage-3 fixed-point checks.
- Add a release CI job that publishes the archive and checksum manifest.
- Pin the bootstrap archive used by CI by version and SHA256, not by a moving
  "latest" URL.

### Milestone 5 - Archive And Delete The Stage-0 Frontend

Do not delete source until all gates are green:

- [ ] All production callers listed in Section 2 are migrated or explicit
  backend-only utilities.
- [ ] `keelc-bootstrap` is no longer needed to produce a release from the
  published bootstrap archive.
- [ ] Stage-1 to Stage-2 to Stage-3 KIR/object outputs are byte-identical.
- [ ] Full `ctest` is green.
- [ ] LSP test is `13/13 PASS`.
- [ ] Formatter corpus parity and idempotency are green.
- [ ] Release bootstrap checksum verification is green on every supported host.

Deletion order:

1. Remove `keel_frontend`, `keel_sema`, and `keel_ir` from self-hosted targets.
2. Split or relocate backend-owned KIR/type/metadata code.
3. Remove `keelc-bootstrap` and the C++ formatter fallback from production
   builds; keep `keelc_frontend_tests` only if it still tests retained code.
4. Move the retired tree to `archive/stage0/` for one release cycle:
   - `src/frontend/`
   - `src/sema/`
   - `src/ir/`
   - related `include/keel/{frontend,sema,ir}/` headers
   - `src/comptime/`
   - legacy frontend/pipeline tests
5. After one green release, delete the archive and remove CMake targets.

Final acceptance:

```bash
rg -n '#include "keel/(frontend|sema|ir)/' src include
cmake --build build/ws1-fmt-selfhost
ctest --test-dir build/ws1-fmt-selfhost --output-on-failure
scripts/verify_bootstrap.sh build/ws1-fmt-selfhost
node editors/vscode/test_lsp_stdio.mjs build/ws1-fmt-selfhost/keelc
```

The first command must return no production hits after the archive move. The
remaining commands must stay green throughout every checkpoint.
