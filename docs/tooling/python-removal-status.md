# Python removal status for 0.5.2 Eng-5 A

The checkout has 60 non-test Python files under `scripts/`. The only test there is
`test_legacy_name_ratchet.py`. The table lists each remaining file once, including
modules imported by other tools.

The self-hosted compiler resolves `kova x` through an external `kova-x` executable
beside the compiler or on PATH. This checkout supplies no such executable or task
registry. The packages in `x/` are library inputs to the offline query index.
Running `kova x --help` on the Release build reports an unknown subcommand.
No Python entry point was retired in this pass.

## First migration candidates

Start with the post-build telemetry gate once runners can invoke the same pinned
`kova-x` command. Compare its JSON, exit codes and step summary against
`tests/tooling/test_ci_telemetry_rss_ratchet.py` before switching the CI step.
The other standalone checks below can follow without introducing Kova into
the cold bootstrap.

| Files under `scripts/` | Contract to preserve or dependency to remove |
| --- | --- |
| `ci_telemetry_rss_ratchet.py`, `ci_obs_zero_cost_asm_gate.py` | Preserve timing schema and RSS limits, and compare generated assembly across observation modes. |
| `check_c_runtime_loc.py`, `check_framework_verify_signoff.py` | Preserve byte-line accounting by root and suffix, and NUL-delimited Git changes including untracked files. |
| `check_skill_drift.py`, `check_annotation_budget.py`, `check_arch_ratchet.py`, `audit_std_raii_ratchet.py` | Match source parsing, exclusions and failure diagnostics on the existing fixtures. |
| `trust_manifest.py`, `check_diagnostic_registry.py` | Consume the built compiler's inspection JSON and live diagnostics. CTest still calls Python for these checks. |
| `run_ctest_shard.py`, `run_std_units.py` | Match CTest JSON inventory, cost ordering and label exclusions, and preserve parallel unit runner failure propagation. |
| `dep_upgrade_report.py` | Calls the semantic classifier under `tools/baselines/substitutability-semantic-diff/` via Python `runpy`. Port that interface together with URL handling. |

## Host and shared dependencies

| Files under `scripts/` | Reason for retaining Python |
| --- | --- |
| `ci_escalation.py`, `ci_macos_admission.py`, `discover_nightly_targets.py`, `configure_github_merge_queue.py` | GitHub event, API and matrix decisions run independently of a compiler build. |
| `audit_stage1_boundaries.py`, `audit_stage1_presearch.py`, `audit_std_core_boundaries.py`, `check_zero_keel_ratchet.py` | Source-only gates run on a checkout. Python tests and the capability generator import audit helpers. |
| `check_cpp_loc_guard.py`, `check_decpp_budget.py`, `build_llvm_bridge_cache.py`, `ci_cache_helper.py`, `bootstrap_lock.py` | Shared bridge fingerprints and bootstrap keys are needed before cache restore. The LOC workflow also imports the report API directly. |
| `fetch_bootstrap_seeds.py`, `fetch_toolchain_sdk.py`, `prepare_ci_kova.py`, `toolchain_cache.py`, `update_bootstrap_cache.py` | Acquire, verify, locate and atomically publish the compiler and its prerequisites. |
| `build_with_mem_budget.py`, `compiler_pgo_driver.py`, `gen_backend_rsp.py` | Host admission, compiler training and CMake linker response extraction drive the build itself. |
| `audit_rt_symbol_reachability.py`, `check_rt_abi_parity.py`, `check_b0_transition.py`, `verify_stage2_no_stage0.py` | Inspect seed and runtime symbols and linker inputs. The Stage-2 verifier also embeds unittest cases. |
| `pre_merge_deliverable_gate.py` | Inspects Git blobs, Python ASTs and archives before building. |
| `build_sysroot_stubs.py`, `native_sdk_pack.py`, `package_sdk_runtime.py`, `precompile_std.py` | SDK packaging depends on host archivers, target object formats, compression and cache locks. |
| `generate_std_capability_index.py`, `std_visibility.py`, `relocated_sdk.py` | Shared Python APIs for SDK indexing, visibility and relocated SDK integration fixtures. |
| `bench_cache_accel.py`, `bench_cgu_count.py`, `bench_core_presearch.py`, `bench_incremental_monorepo.py`, `bench_m13_compare.py`, `bench_m13_workload.py` | Shared workload generators and paired measurements compare multiple compiler builds with an independent host driver. |
| `bench_v051.py`, `bench_v051_build.py`, `bench_v051_events.py`, `bench_v051_lsp.py` | Shared build harness and LSP snapshot fixtures measure subprocesses and unsaved edits. |
| `bench_coro_ablation.py`, `bench_windows_profile.py`, `measure_fast_dot.py`, `profile_compiler_resources.py` | Depend on asynchronous sockets, OS process counters, Windows Job Objects or repeatable numeric workloads. |

Outside this inventory, `tools/fv_verify/` includes Python Z3 bindings, for
example in `bmc_vc.py`. Installing the Z3 command-line executable alone does
not supply that API. The baseline, Unicode generation, debug layout, HIR and
build fingerprint tools are separate from the repository command dispatch.
