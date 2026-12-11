# Core pre-research wiring

W11 starts from `80dfd76a`. The census covers the 63 tracked Keel sources in
`stage1/arg_governor`, `stage1/compile_baseline`, `stage1/dev_cache`, and
`stage1/opt`. The import closure from `stage1/kova_s1.kova` grew from **5/63**
to **18/63**. Eight newly reachable modules have calls from the live compiler.
That brings the census with live invocation evidence from **5/63** to
**13/63**. The other five newly reachable modules are transitive imports of
research implementation dependencies.

| Module | Live operation | Scope |
| --- | --- | --- |
| `r2_release_nonlto_cache` | `lkp_partition_cgus` calls `r2_persistent_object_key` | Native executable builds at `-O2` and `-O3`. The key covers codegen configuration, ordered declarations, and the shard's function bodies. |
| `thinlto_icf_cas` | `hac_publish_cgu_blob` calls `materialize_thinlto_blob` | The cache shares complete byte-identical objects, including their relocations and symbol tables. Function-level ICF is outside this path. |
| `s1_bounded_emit_buf` | `lil_emit_function` and `lil_run_lower` call `s1_emit_reuse_native` and `s1_emit_append_native` | The LLVM emitter reuses function scratch buffers and appends function bodies and metadata directly between native buffers. |
| `scratch_arena` | `lil_arguments` calls `ScratchArena.append_c_string` | Linker and archive argument serialization use a 16 KiB workspace with an owned-buffer fallback for larger inputs. |
| `r1_llvm_cgu_lifecycle` | `lil_build_shard` calls `r1_with_llvm_cgu` | The per-miss LLVM handle closes after codegen on both success and error. LLVM target-machine pooling would require a reusable bridge handle. |
| `generic_gec` | `specialize_function` calls `gec_exact_instance` | Repeated single-argument specializations reuse exact nominal matches. Distinct specializations keep their existing code and entry points. |
| `package_prelink_plan` | `hpb_prelink_c_objects` calls `plan_package_prelink` | Linux release builds in `--compiler-dev=fast` can reuse ordered relocatable objects for dependencies with multiple default C inputs. Prelink failures leave the loose inputs available. |
| `lazy_dwarf_link` | `lil_backend_build` and `hcc_configure` call `lazy_dwarf_cgu_mode` | On Linux, `--compiler-dev=lean-disk` retains line tables and skips eager split DWARF. A build with `--compiler-dev=off` can emit the full sidecars using a separate cache identity. |

W11 deferred the macOS ARM64 signer. The LLD images used 4 KiB CodeDirectory
slots, while the signer expected 16 KiB slots. W15 added both page sizes and
a live update path for same-size instruction edits using the existing linked
layout. See the [native hotpatch build options](../dev-cache.md#native-executable-hotpatching).

The persistent release CGU cache serves ordinary ELF and Mach-O executables.
Eligible builds default to four shards starting at 16 definitions and eight
starting at 256. Other native builds can still use the adaptive backend and
its bounded parallel CGU batches. Retaining an object, emitting split DWARF
or release line tables, or requiring module-wide coroutine lowering keeps a
single CGU. The self-host fixed-point check retains an object. The release-cache
regression exercises `-O2` and `-O3` with fresh caches, warm object hits, a
private-body edit, and an output comparison with the CGU cache disabled.
Release function origins travel inside their KIR function segments. This keeps
the frontend package patch path available when an edit changes only a body.

## Reproduce the import audit

Use the tracked sources and import edges from each revision. Starting at
`stage1/kova_s1.kova`, resolve local imports in the source directory and then
under `stage1`. Count the marked files in the four census directories.

```sh
for rev in 80dfd76a HEAD; do
  git ls-tree -r --name-only "$rev" -- stage1/arg_governor stage1/compile_baseline stage1/dev_cache stage1/opt
  git grep -nE '^import[[:space:]]+' "$rev" -- stage1
done
git grep -nE 'r2_persistent_object_key|materialize_thinlto_blob|s1_emit_(append|reuse)_native|scratch\.append_c_string|r1_with_llvm_cgu|gec_exact_instance|plan_package_prelink\(|lazy_dwarf_cgu_mode' -- 'compiler/*.kova'
```

The baseline reaches `link_action_input`, `input_discovery_index`,
`kbm3_layout`, `sema_used_symbols_cutoff`, and `std_kbm3_bundle`. In addition to
the eight call sites above, the new closure reaches `c3_cas_quota_audit`,
`s0_perf_baseline`, `chunk_kview`, `lean_disk_gc`, and `pass_fingerprint`.

## macOS arm64 benchmark before the merge

Measured on an Apple M2 Max running macOS 27.0.1 and LLVM 23.1.6. Both `kova`
executables were built in Release configuration using the pinned v0.4.3 Stage-0.
The table compares `80dfd76a` with `dc797ca0`. It reports the median of three
alternating runs with isolated frontend and artifact caches per workload. Cold
means an empty build cache. Warm repeats the same command with the output
present. Edit changes one private return value in the leaf package.

| Workload | Phase | Wall ms before → after | Peak RSS MiB before → after | Disk writes MiB before → after |
| --- | --- | ---: | ---: | ---: |
| 20 packages, release | Cold | 1167.7 → 1305.9 | 354.3 → 295.3 | 1.27 → 1.49 |
| 20 packages, release | Warm | 26.1 → 26.4 | 24.5 → 24.6 | 0.00 → 0.00 |
| 20 packages, release | Private edit | 923.6 → 551.7 | 243.9 → 180.1 | 1.00 → 0.73 |
| 50 packages, release | Cold | 2393.4 → 2467.2 | 740.6 → 621.8 | 2.88 → 3.31 |
| 50 packages, release | Warm | 26.0 → 26.3 | 24.7 → 24.8 | 0.00 → 0.00 |
| 50 packages, release | Private edit | 1856.3 → 1064.3 | 477.9 → 339.4 | 2.25 → 1.72 |
| 20 packages, debug | Cold | 1268.0 → 1299.3 | 299.3 → 299.6 | 3.28 → 3.28 |
| 20 packages, debug | Warm | 26.5 → 25.0 | 24.5 → 24.6 | 0.00 → 0.00 |
| 20 packages, debug | Private edit | 464.1 → 470.9 | 185.2 → 185.2 | 0.89 → 0.89 |
| 20 packages, `kova test` | Cold build and run | 1231.5 → 1254.4 | 176.6 → 176.8 | 2.36 → 2.36 |

RSS and physical disk writes are attributed to the `kova` process by Darwin.
Disk-write totals exclude separately attributed linker and codegen worker I/O.
Wall time includes subprocesses. The normal warm build takes the existing no-op
path on both revisions. With that path disabled, the release regression observes
four warm CGU hits. Every measured candidate release edit gets one frontend
package patch, three CGU hits, and one CGU miss.

Release private edits took 40% less wall time with 20 packages and 43% less with
50. Cold release builds used about 16% less peak RSS and took 12% and 3% longer,
respectively. Cold release writes increased as the build populated the object cache.

```sh
python3 scripts/bench_core_presearch.py "$baseline_build/kova" "$wired_build/kova" \
  --baseline-root "$baseline_checkout" --repeat 3 --output "$benchmark_json"
```

## Verification before the merge

The macOS arm64 v0.4.3 release archive matched `bootstrap.lock` with SHA-256
`eee6113469b60ce594d9714ef3e5f199aa9faa1c58f45413dd9bbb435e376212`.
`scripts/verify_bootstrap.sh` passed using that Stage-0 and a Release build
configured with the portable seed disabled. Its byte comparisons matched for
Stage-2 and Stage-3.

| Artifact | Shared SHA-256 |
| --- | --- |
| KIR | `63e3c4701cf8fcdcd6f548a0df46e097b7a6d0ef30a01fd372d21c066aa07ab3` |
| Object | `4e11059c89883f025da8a7766d5b44111b64ecd99f7366f61e9a83ae209ff3f6` |
| Executable | `15cef0c58dc90202e6ab3074567a6e420bb696490f56ceb977b656344e23d501` |

- The strict C++ budget passed at 1,749 of 2,500 lines. This branch adds zero C++ lines.
- Fifteen CTests passed across the LLVM bridge, CGU codegen, compiler pipeline,
  frontend, IR contracts, native builds, cache, and DWARF.
- `scripts/discover_kova_tests.py` passed all 71 suites selected from
  `tests/compile_baseline`, `tests/dev_cache`, `tests/compiler_opt`, and
  `tests/conformance`. All six Python compile-baseline tests also passed.
- A release executable linked from four CGUs passed `codesign --verify --strict`.
  Its embedded ad-hoc signature used 4 KiB pages.
