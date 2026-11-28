# B13 · Self-hosted compiler throughput and workspace LSP latency

Dedicated benchmark for the Stage-1 self-hosted `keelc` compiler and the
persistent editor/agent query paths used on a large workspace.

## Workload A · Self-hosted Stage-1 compile

The driver counts non-blank, non-comment SLOC in every `stage1/**/*.keel`
file. Full mode then compiles the complete self-hosted compiler entry,
`stage1/keelc_s1.keel`, into a temporary directory for each measured round:

```sh
keelc build stage1/keelc_s1.keel \
  -o <tmp>/keelc-stage1 \
  --emit-kir=<tmp>/stage1.kir \
  --keep-obj=<tmp>/stage1.o \
  --release --self-link --timings --format=json
```

`/usr/bin/time -l` supplies Darwin peak RSS. The report records wall time,
throughput in source LOC/s, peak RSS, KIR/object/binary sizes and checksums,
and the compiler's `load_lex_us`, `parse_collect_us`, `sema_emit_kir_us`,
`llvm_lower_us`, `llvm_codegen_us`, and `lld_link_us` phases.

`stage1_sloc` remains a complete inventory of every `stage1/**/*.keel` file.
`compiled_sloc` follows the transitive import closure from the measured entry,
including bundled imports such as `std.collections`, and excludes standalone
probe files that the full compiler never imports.

`--self-link` needs the source-build `keel_backend_libs.rsp`. The driver
preflights `KEEL_BACKEND_RSP` first, then executable-relative and runtime
locations matching the compiler. Standalone release tarballs omit this file;
use a source build or point `KEEL_BACKEND_RSP` at the matching response file.
Runtime archive lookup follows the compiler's installed/adjacent order before
checking the packaged `../lib` layout, and fails clearly when neither exists.

`--smoke` compiles the small Stage-1 probe entry
`stage1/tests/struct_handle_mutation.keel` instead of the full compiler. This
keeps smoke verification fast while exercising the same command, telemetry,
object, KIR, self-link, and RSS paths. The report always includes the exact
full `stage1_sloc`; throughput is computed against each entry's reachable
source closure so smoke numbers cannot be mistaken for full-compiler throughput.

## Workload B · 500-package workspace LSP and agent queries

The driver generates a deterministic Keel workspace under a temporary
directory using the layered/diamond dependency graph from
`scripts/bench_incremental_monorepo.py`. Full mode creates 500 packages;
`--smoke` creates 30.

Package modules are written directly under `src/` so the cold
`workspace/symbol` scan covers every file without project-loader
resolution. Each package exposes ten `secret_bias` symbols so the
high-hit query reaches the server's 300-result cap. The benchmark also
issues a deterministic zero-hit query first, which must walk the entire
generated workspace, return `[]`, and finish within a fixed latency
budget instead of exhausting the Stage-1 analyzer arena. It then queries
unique declarations from the first, middle, and last generated package
files and requires each result to point back to the expected package URI,
so a partially indexed workspace cannot pass.

`lsp_bench.mjs` is a self-contained Node.js stdio client with no npm
dependencies. It mirrors the JSON-RPC framing used by
`editors/vscode/test_lsp_stdio.mjs`, starts one persistent `keelc lsp` process
per session, and measures:

- `initialize` handshake latency
- cold zero-hit full-repo `workspace/symbol` latency and empty-result
  validation
- workspace warm startup, including zero-hit, package-coverage, and
  high-hit `workspace/symbol` queries
- `textDocument/didOpen` through the matching `publishDiagnostics`
- repeated `textDocument/completion` calls, asserting non-empty members
- repeated `textDocument/definition` calls, asserting the exact declaration
- repeated `textDocument/hover` calls, asserting non-empty contents

Each metric reports P50, P95, and P99 latency in milliseconds. Interactive
queries use a larger repetition count than one-shot startup/open events.

The Python driver also runs two agent-facing CLI queries against the same
generated workspace:

```sh
keelc check <workspace> --json
keelc check <workspace> --emit-sema-json
```

Both record wall time, JSON byte size, and a SHA-256 digest. JSON output is
parsed and checked for a successful, non-empty result before it is accepted.

## Run

```sh
python3 benchmarks/b13_compiler_lsp/run.py \
  --keelc /Users/jihuayu/code/keel/build/keelc \
  --smoke --out-dir /tmp/bench-smoke-b13

python3 benchmarks/b13_compiler_lsp/run.py \
  --verify-sync --out-dir /tmp/bench-smoke-b13

python3 -m unittest benchmarks/b13_compiler_lsp/test_run.py
```

Full mode defaults to `--packages 500` and `--rounds 3` with one warmup
round. `--keelc` defaults to `<repo>/build/keelc`,
`<repo>/build/macos-arm64-release/keelc`, then
`/Users/jihuayu/code/keel/build/keelc`. `--out-dir` defaults to this folder.
`--verify-sync` checks the JSON SHA-256 embedded in `results.md` against the
exact bytes of `results.json`, regenerates the full Markdown deterministically
from the parsed JSON and byte digest, and compares the entire Markdown bytes.

## Fairness and hygiene

- The full compiler is compiled from the same checked-in `stage1/` tree in
  every measured round; no compiler rebuild is performed by the benchmark.
- Frontend and backend caches are isolated per invocation under the temporary
  workspace so a prior round cannot be presented as fresh compile work.
- The LSP workspace is generated deterministically and uses the same package
  graph for every run.
- All compiler outputs, KIR, object files, manifests, and workspaces live in
  `tempfile.TemporaryDirectory()` and are removed before exit.
- Report publication and verification are serialized per output directory with
  an `fcntl` lockfile. Both files are replaced atomically, and an interrupted
  publication restores the previous report pair.
- Smoke or loaded `results.json` / `results.md` files are intentionally not
  committed; the coordinator generates canonical reports on an unloaded machine.

## Files

- `run.py` — workload generation, compiler/CLI measurement, provenance, and
  locked transactional report publishing
- `lsp_bench.mjs` — zero-dependency persistent LSP stdio client
- `test_run.py` — CLI, report rendering, sync, percentile, and checksum tests
