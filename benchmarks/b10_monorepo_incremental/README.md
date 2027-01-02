# B10 · Monorepo incremental builds

B10 compares native Keel and Go builds with debug `cargo check` and `cargo build`. Each language generates the same 500-package layered/diamond DAG plus one executable, with about 325 lines per package and about 160,000 package source lines per language. The topology and Keel workload come from `scripts/bench_incremental_monorepo.py`. Each package has two structs, an enum, closures, 24 mix functions and calls along the same dependency edges. The app folds the results of every leaf into a signed 64-bit checksum.

## Run

Use Python 3, a prebuilt Keel compiler with `libkova_rt.a`, Go, and Rust with Cargo. The driver uses `/usr/bin/time` on macOS or GNU time on Linux. All builds use local source and installed toolchains. Go module and toolchain downloads are disabled, and Cargo runs offline using only path dependencies.

```sh
python3 benchmarks/b10_monorepo_incremental/run.py --kova /path/to/kova
python3 benchmarks/b10_monorepo_incremental/run.py --smoke --out-dir /tmp/bench-smoke-b10
python3 benchmarks/b10_monorepo_incremental/run.py --verify-sync --out-dir /tmp/bench-smoke-b10
python3 -m unittest benchmarks/b10_monorepo_incremental/test_run.py
```

`--packages` defaults to 500 and `--rounds` to three measured rounds after one warmup. `--smoke` uses 20 packages, one measured round and zero warmups. Without `--kova`, the driver checks `KOVA_BIN`, then `build/kova` and `build/macos-arm64-release/kova` relative to the repository, plus any `KOVA_ROOT` or `KEEL_ROOT` checkout. `--out-dir` defaults to this suite directory.

## Build scenarios

| Scenario | Source and cache state |
| --- | --- |
| `cold_build` | Pristine source tree with an empty build cache for each profile and round. |
| `leaf_body_edit` | Change one line in the highest-numbered package's private bias function from 3 to 5. The app is its only dependent. Reuse the cold build cache. |
| `root_interface_edit` | Insert an exported 64-bit `extra` field between `left` and `right` in `pkg00`'s pair struct (shifting `right` and every downstream embedded pair's fields; `#[repr(C)]` in Rust), initialize it to `a * 3 + b * 5 + 11`, and fold distinct per-level `(left, right)` and `extra` using asymmetric prime coefficients into the checksum via `pair_root`. Keep the leaf edit and reuse the cache. |
| `worktree2_cold` | Copy the root-edited source tree and timestamps to a fresh absolute path. Reuse `KEEL_CACHE_DIR`, `GOCACHE`, or the Cargo profile's existing `CARGO_TARGET_DIR`. |

Cargo check and build have independent target directories. The mirror retains each profile's target directory so Cargo can reuse any artifacts its fingerprints and dep-info consider fresh. Cargo fingerprints can depend on source paths, and reused debug artifacts can refer to the first worktree. This scenario measures a new workspace path with shared storage. Go's default action IDs include the absolute package directory, so Worktree 2 rebuilds the copied packages while compatible standard-library artifacts can still be reused from the round-local `GOCACHE`. The Go build uses its standard flags with cgo disabled. Its cold cache includes work on Go's standard library. Keel uses its default debug build. The filesystem page cache follows normal OS behavior.

Sources, caches, and binaries live in temporary directories. Only the build command is measured. Source generation, edits, copying, and checksum execution occur outside the timer. Peak RSS is the platform's `/usr/bin/time` maximum resident set size, which measures a high-water mark and does not sum concurrent processes' memory. Every Keel, Go, and Rust binary must print the exact checksum predicted by the Python oracle in every scenario. Cargo check validates the same Rust source states and emits metadata. Cargo build supplies the Rust runtime check.

The driver atomically replaces `results.json` and `results.md` after successful builds and checksum verification. JSON records provenance, every measured sample, and median/min/max statistics. Markdown embeds the provenance and JSON SHA-256 and shows Keel's phase medians, including `load_lex_us`, `parse_collect_us`, `sema_emit_kir_us`, `kir_deserialize_us`, `llvm_lower_us`, `llvm_codegen_us`, `lld_link_us` and CGU hits/total. `--verify-sync` checks both report files without invoking the toolchains.
