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
| `b9_ui_ssr_web/` | `run.py` | B9: server-side rendering, UI resume, and DOM mutation costs. |
| `b10_monorepo_incremental/` | `run.py` | B10: incremental monorepo build behavior. |
| `b11_wasm_runtime/` | `run.py` | B11: WASM instantiation and runtime execution. |
| `b12_err_obs_overhead/` | `run.py` | B12: error-path and observability overhead. |
| `b13_compiler_lsp/` | `run.py` | B13: compiler and language-server latency. |
| `b14_agent_aci_ablation/` | `run.py` | B14: 12-primitive Stage-1 agent REPL and ACI ablation. |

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
python3 benchmarks/run_all_suites.py --keelc /path/to/keelc --rounds 3
```

The orchestrator never runs suites concurrently. It prints each suite's command,
wall time, and exit status, continues through the selected list, and exits
non-zero if any suite fails. `--list` always exits zero and reports whether each
registered folder and runner exists.

`--smoke` is forwarded to B7-B14. `cross_lang` has no smoke mode, so it is
skipped in a smoke run unless named explicitly with `--suites cross_lang`.
Missing suite folders or runners are fatal by default; `--allow-missing` is
only for intentionally partial checkouts or CI bootstrap runs.

To check published reports without measuring:

```sh
python3 benchmarks/run_all_suites.py --verify-sync
```

This runs each selected suite's `--verify-sync` and independently checks that
`results.md` contains the SHA-256 of its paired `results.json`.

## Provenance and fairness

- Measure on an otherwise unloaded host. Do not run other benchmarks, builds, or
  parallel suite instances alongside a measured run.
- Use the prebuilt `keelc` and runtime archives. Benchmark worktrees must not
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
