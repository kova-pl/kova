# B11 · WASM runtime execution and cold instantiation

Dedicated WebAssembly benchmark for Node.js V8. It compares Kova `-O3`/`-Oz`,
Rust `opt-level=3`/`opt-level=z`, and a native JavaScript baseline on identical
deterministic workloads.

## Workloads

| Workload | What it measures |
| --- | --- |
| A · Cold startup | `WebAssembly.compile` + `WebAssembly.instantiate` in a fresh Node.js subprocess for a minimal `return 42` export and for the full B+C module. Also records raw and gzip artifact bytes. |
| B · Crypto + automata | A 32-byte SHA-256 chain, Thompson NFA membership for `^(a+)+b$` / `^(ab\|a)c$`, and a wrapping 64-bit LCG recurrence. Every profile must produce the exact same signed 64-bit checksum. |
| C · Binary64 math | `sin`, `cos`, `exp`, `log`, `sqrt`, and `pow` accumulation through Kova's freestanding `rt_wasm_math.c`, Rust's `f64` implementations, and JavaScript `Math.*`. Results must agree within `1e-9` relative tolerance. |

Full mode uses `2_000` iterations for B and `500_000` for C. `--smoke` uses
one measured round and reduces B to `100` iterations and C to `20_000`.

## Profiles and targets

- Kova: `kova build ... --target=wasm32-wasip2 --wasm-chunks=single -O3|-Oz`
- Rust: `rustc --target wasm32-wasip1 -C opt-level=3|z -C strip=symbols`
- Native JS: `js/compute.mjs`, executed by the same V8 host

Kova uses `wasm32-wasip2` because that prebuilt runtime archive contains the
freestanding `rt_wasm_math.c` symbols used by Workload C. Both WASM profiles
produce standalone modules with no host imports.

Runtime provenance looks for `libkova_rt_wasip2.a` in `../lib/wasm32`, beside
`kova`, then in `../lib`, matching the compiler's archive search. It falls
back to `libkova_rt.a` when the WASI archive is absent.

## Run

```sh
python3 benchmarks/b11_wasm_runtime/run.py \
  --kova ./build/macos-arm64-release/kova \
  --smoke --out-dir /tmp/bench-smoke-b11

python3 benchmarks/b11_wasm_runtime/run.py \
  --verify-sync --out-dir /tmp/bench-smoke-b11

python3 -m unittest benchmarks/b11_wasm_runtime/test_run.py
```

Without `--smoke`, the driver uses the default `--rounds 3` and one warmup
round. `--out-dir` defaults to this folder. `--verify-sync` re-renders the
complete Markdown report from `results.json` and requires byte-exact equality
with `results.md`.

`wasmtime` and `tinygo` are detected in `PATH`. Missing tools are recorded as
`skipped` and do not fail the run; optional Wasmtime checks are included when
the CLI is available.

## Fairness and hygiene

- Every language computes the same checksums from the same fixed inputs.
- Cold-start samples each use a fresh Node.js subprocess, avoiding V8 module
  caches; compile and instantiate are also timed separately.
- All compiler outputs and temporary caches live in a `TemporaryDirectory` and
  are removed on exit. No WASM or object files are written into the repo.
- Native JS has no WebAssembly artifact step, so it participates in execution
  workloads B and C but not the A compile/instantiate comparison.
- Node benchmark subprocesses run without inherited V8 coverage or compile-cache
  artifacts, and warmup arguments are prepared before timed execution.
- Optional Wasmtime checks are recorded as `ok` only when they print a single
  signed checksum matching the verified V8 Workload B result.
- Reports are staged and published under an advisory lock, then replaced
  atomically. The suite intentionally does not commit smoke or loaded
  `results.json` / `results.md`; canonical results are generated unloaded by the
  coordinator.

## Files

- `run.py` and `host_v8.mjs` — build, measurement, parity, and provenance driver
- `test_run.py` — CLI, provenance, atomic report, sync, and parity tests
- `kova/`, `rust/`, `js/` — identical workload implementations
