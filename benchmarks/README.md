# Keel benchmarks

Each benchmark family is self-contained in its own folder. Suites use the
Python standard library only, require no network access while running, and
write build products outside the repository.

## Directory map

| Folder | Runner | Scope |
| --- | --- | --- |
| `cross_lang/` | `run_all.py` | B1-B6: pinned Keel, Go, Rust, and C baseline across concurrency, allocation/GC, HTTP, CPU/crypto, dispatch, and cold builds. `run_all.sh` is a convenience wrapper. |
| `b7_json_string_cow/` | `run.py` | B7: JSON string copy-on-write and parse/format behavior. |
| `b8_c10k_io/` | `run.py` | B8: high-connection-count network I/O. |
| `b10_monorepo_incremental/` | `run.py` | B10: incremental monorepo build behavior. |
| `b11_wasm_runtime/` | `run.py` | B11: WASM instantiation and runtime execution. |
| `b12_err_obs_overhead/` | `run.py` | B12: error-path and observability overhead. |
| `b13_compiler_lsp/` | `run.py` | B13: compiler and language-server latency. |

B9 (UI SSR and resume) moved to the separate UI/View repository. The archived
`b9_ui_ssr_web/` sources remain for history.

## Running benchmarks

Run one suite directly when iterating on that workload:

```sh
python3 benchmarks/cross_lang/run_all.py --rounds 3
python3 benchmarks/b7_json_string_cow/run.py --rounds 3
python3 benchmarks/b7_json_string_cow/run.py --smoke --out-dir /tmp/b7-smoke
```

Run the complete index, or a canonical-order subset, from the repository root:

```sh
python3 benchmarks/run_all_suites.py --list
python3 benchmarks/run_all_suites.py
python3 benchmarks/run_all_suites.py --suites cross_lang,b7_json_string_cow
python3 benchmarks/run_all_suites.py --kova /path/to/kova --rounds 3
```

The B11 freestanding comparison is an additional smoke gate. It builds
`wasm32-unknown-unknown` Kova and Rust artifacts, checks that they have no host
imports, records deterministic stdout digests, and executes them in ABBA order.
The default result requires at least six paired runs. Fewer pairs are recorded
as `Inconclusive`. Gzip sizes are checked against the 71–96 KiB Kova and
52–70 KiB Rust ratchet windows.

```sh
python3 benchmarks/b11_wasm_runtime/run_freestanding.py \
  --kova /path/to/kova --pairs 6 --out /tmp/b11-freestanding.json
python3 benchmarks/b11_wasm_runtime/size_ratchet.py /tmp/b11-freestanding.json
```

The orchestrator never runs suites concurrently. It prints each suite's command,
wall time, and exit status, continues through the selected list, and exits
non-zero if any suite fails. `--list` always exits zero and reports whether each
registered folder and runner exists.

`--smoke` is forwarded to the registered B7, B8, and B10-B13 suites.
`cross_lang` has no smoke mode, so it is skipped in a smoke run unless named
explicitly with `--suites cross_lang`.
Missing suite folders or runners are fatal by default; `--allow-missing` is
only for intentionally partial checkouts or CI bootstrap runs.

`compute_codegen.kova` isolates a counted slice reduction and a rotate-mix
checksum from the kinds of operations exercised by T1-B. Build the same source
with both compilers using `-O3`, then alternate five timed invocations of each
executable and compare the medians. Both executables should print
`14167971567438027918`. Use `check --emit-llvm --opt=0` to inspect the checks
and intrinsics before LLVM optimization.

## Result ownership and ignore policy

Generated `b*/results.json` and `b*/results.md` reports are runner-owned
artifacts. Keep them untracked and do not commit smoke or otherwise loaded runs;
canonical B-series reports are published by a coordinated reference run. This
repository deliberately has no `benchmarks/**/results.*` Git ignore rule: a
broad rule could hide future canonical baselines, and the post-flight commit
gate already excludes untracked result artifacts from auto-commit. The
`cross_lang/results.json` and `cross_lang/results.md` baselines are tracked and
must remain tracked.

To check published reports without measuring:

```sh
python3 benchmarks/run_all_suites.py --verify-sync
```

This runs each selected suite's `--verify-sync` and independently checks that
`results.md` contains the SHA-256 of its paired `results.json`.

## Provenance and fairness

- Measure on an otherwise unloaded host. Do not run other benchmarks, builds, or
  parallel suite instances alongside a measured run.
- Use the prebuilt `kova` and runtime archives. Benchmark worktrees must not
  rebuild the compiler or leave binary artifacts behind.
- Keep workload inputs, iteration counts, warmup rounds, and deterministic
  checksums identical across languages. Any output or checksum mismatch fails
  the suite.
- Treat results as host- and toolchain-specific. Only compare reports with
  matching provenance, and preserve the recorded compiler/runtime hashes,
  platform, CPU, memory, rounds, and timestamps.
- Publish `results.json` and `results.md` atomically as a pair. Do not commit
  smoke or otherwise loaded measurements; canonical reports are generated from a
  clean, unloaded run on `main`.
