# Core pre-research wiring

W11 starts from `80dfd76a`. The census covers the 63 tracked Keel sources in
`stage1/arg_governor`, `stage1/compile_baseline`, `stage1/dev_cache`, and
`stage1/opt`. The import closure from `stage1/keelc_s1.keel` grew from **5/63**
to **18/63**. Eight newly reachable modules have calls from the live compiler.
The other five newly reachable modules are transitive imports of research
implementation dependencies.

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

The macOS ARM64 signer remains a standalone module. The live LLD image has
4 KiB CodeDirectory slots and the linker emits no `.kova.patch` region or
trampoline table. The current refresh routine requires 16 KiB slots and a
verified patch layout. Changed images continue through the full native link.

The release shard path is limited to ordinary executables. Self-link, retained
objects, explicit split DWARF, release line tables, COFF, LLVM inspection, and
programs with suspension contracts or native vthread spawning use the existing
whole-module path. The self-host fixed-point check exercises that path. The
release-cache regression exercises `-O2` and `-O3` with fresh caches, warm object
hits, a private-body edit, and an output comparison with the CGU cache disabled.

## Reproduce the import audit

Use the tracked sources and import edges from each revision. Starting at
`stage1/keelc_s1.keel`, resolve local imports in the source directory and then
under `stage1`. Count the marked files in the four census directories.

```sh
for rev in 80dfd76a HEAD; do
  git ls-tree -r --name-only "$rev" -- stage1/arg_governor stage1/compile_baseline stage1/dev_cache stage1/opt
  git grep -nE '^import[[:space:]]+' "$rev" -- stage1
done
git grep -nE 'r2_persistent_object_key|materialize_thinlto_blob|s1_emit_(append|reuse)_native|scratch\.append_c_string|r1_with_llvm_cgu|gec_exact_instance|plan_package_prelink\(|lazy_dwarf_cgu_mode' -- 'stage1/*.keel'
```

The baseline reaches `link_action_input`, `input_discovery_index`,
`kbm3_layout`, `sema_used_symbols_cutoff`, and `std_kbm3_bundle`. In addition to
the eight call sites above, the new closure reaches `c3_cas_quota_audit`,
`s0_perf_baseline`, `chunk_kview`, `lean_disk_gc`, and `pass_fingerprint`.
