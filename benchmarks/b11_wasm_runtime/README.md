# B11 · WASM runtime execution and cold instantiation

WebAssembly benchmark for Node.js V8 and Wasmtime. Both runtimes execute Keel
`-O3`/`-Oz` and Rust `opt-level=3`/`opt-level=z` modules on the same deterministic
workloads. V8 also runs a native JavaScript baseline.

## Workloads

| Workload | What it measures |
| --- | --- |
| A · Cold startup | Node.js V8 records compile, instantiate, and subprocess wall times for the minimal and B+C modules. Wasmtime measures fresh CLI invocation of `run` on the minimal module and `math_kernel(0)` on the B+C module. Also records raw and gzip artifact bytes. |
| B · Crypto + automata | A 32-byte SHA-256 chain, Thompson NFA membership for `^(a+)+b$` / `^(ab\|a)c$`, and a wrapping 64-bit LCG recurrence. Every profile must produce the exact same signed 64-bit checksum. |
| C · Binary64 math | `sin`, `cos`, `exp`, `log`, `sqrt`, and `pow` accumulation through Keel's freestanding `rt_wasm_math.c`, Rust's `f64` implementations, and JavaScript `Math.*`. Results must agree within `1e-9` relative tolerance. |

Full mode uses `2_000` iterations for B and `500_000` for C. `--smoke` uses
one measured round and reduces B to `100` iterations and C to `20_000`.

## Profiles and targets

- Keel: `keelc build ... --target=wasm32-wasip2 --wasm-chunks=single -O3|-Oz`
- Rust: `rustc --target wasm32-wasip1 -C opt-level=3|z -C strip=symbols`
- Native JS: `js/compute.mjs`, executed by the same V8 host

Keel uses `wasm32-wasip2` because that prebuilt runtime archive contains the
freestanding `rt_wasm_math.c` symbols used by Workload C. Both WASM profiles
produce standalone modules with no host imports.

Runtime provenance resolves `libkeel_rt_wasip2.a` (or `libkeel_rt.a`) both
beside `keelc` and in the packaged `../lib` directory, matching the compiler's
archive search.

## Run

```sh
python3 benchmarks/b11_wasm_runtime/run.py \
  --keelc /Users/jihuayu/code/keel/build/keelc \
  --smoke --out-dir /tmp/bench-smoke-b11

python3 benchmarks/b11_wasm_runtime/run.py \
  --verify-sync --out-dir /tmp/bench-smoke-b11

python3 -m unittest benchmarks/b11_wasm_runtime/test_run.py
```

Without `--smoke`, the driver uses the default `--rounds 3` and one warmup
round. `--out-dir` defaults to this folder. `--verify-sync` re-renders the
complete Markdown report from `results.json` and requires byte-exact equality
with `results.md`.

The Wasmtime section reports all four profiles when `wasmtime` is in `PATH`.
An absent CLI is recorded as `skipped` with the reason. Each Wasmtime timing
includes launch, compilation, instantiation, and the export call, with
compilation caching disabled. Wasmtime B and C throughput therefore includes
that overhead. The V8 B and C tables time calls inside a loaded process.
TinyGo presence is recorded in the toolchain provenance.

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
- The Wasmtime comparison checks the signed checksum exactly and verifies the
  finite binary64 result against the same V8 reference and tolerance.
- Reports are staged and published under an advisory lock, then replaced
  atomically. The suite intentionally does not commit smoke or loaded
  `results.json` / `results.md`; canonical results are generated unloaded by the
  coordinator.

## Files

- `run.py` and `host_v8.mjs` — build, measurement, parity, and provenance driver
- `test_run.py` — CLI, provenance, atomic report, sync, and parity tests
- `keel/`, `rust/`, `js/` — identical workload implementations
