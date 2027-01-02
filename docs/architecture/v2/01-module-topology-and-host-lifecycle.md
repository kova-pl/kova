# SDD-01 — Kova Compiler v2

## Physical Module Topology, CompilerHost, RequestScope, Structured Concurrency and WorkerSlot Lifecycle

| Property | Specification |
|---|---|
| Document | SDD-01 |
| Status | Proposed implementation contract |
| Repository | `/private/tmp/wt-kova-design-ro` |
| Pinned revision | `30b0659ada4e5d5712a3aa9e89b92d16df6f14cb` |
| Upgrade strategy | Clean-slate, breaking replacement |
| Source inventory | 518 Kova files, including 228 root files and 290 nested files |
| Physical inventory | 26 immediate subdirectories |
| Implementation language | Kova, with narrow platform and backend FFI boundaries |
| Compatibility policy | No legacy drivers, compatibility facades, forwarding modules or dual execution paths |

**Inspection boundary.** I inspected the pinned repository read-only. I did not modify files, create commits, run builds, execute tests, or invoke the audit scripts. The migration inventory was reconciled against the filesystem. The Kova interfaces below are proposed implementation contracts, checked against the pinned source where applicable. They have not been compiled.

The installed `kova-query` index reports an older compiler version and an obsolete `TaskScope` constructor. Where it disagrees with the checkout, this specification follows the pinned source.

---

# 1. Architectural contract

## 1.1 Decisions

SDD-01 establishes the following permanent rules.

1. Every compiler source belongs to exactly one physical package in L0–L9.
2. Every compiler executable has exactly one composition root.
3. `CompilerHost` owns process-lifetime resources and provider registration.
4. Every accepted invocation has exactly one `@unique RequestScope`.
5. Every resource admission is an all-or-nothing transaction.
6. Every published query result has immutable storage independent of its producer.
7. Every child task, native batch, and supervised external operation has an identifiable owner.
8. Cancellation initiates cleanup. Storage reuse requires independently established quiescence.
9. Every reusable worker slot has a monotonically increasing generation.
10. Worker counts, scheduling order, memory grants, and admission delays cannot change semantic outputs or persistent identities.

These decisions implement the architectural invariants in:

- `docs/architecture/compiler-v2-query-mem-blueprint.md:55–88`
- `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:55–93`

The author's breaking-upgrade mandate supersedes the transitional facade and Strangler-Fig migration recommendations in the second blueprint at lines 55, 138 and 154.

## 1.2 Target ownership graph

```text
Operating system
    │
    └── CompilerHost
          ├── HostCapabilities
          ├── MemLedger root
          │     ├── T0  Host control and snapshots
          │     ├── T1  Structural interning
          │     ├── T2  Immutable compiler artifacts
          │     ├── T3  Admitted execution scratch
          │     └── T4  Reusable worker storage
          ├── ProviderRegistry
          ├── WorkspaceRegistry
          │     └── FrozenVersionSlot[Snapshot]
          ├── ArtifactStore
          ├── ResourceGovernor
          ├── WorkerPool
          │     └── WorkerSlot[0..N)
          ├── ProcessSupervisor
          ├── TaskMgr instances
          └── RequestRegistry
                └── RequestScope
                      ├── CompileSessionConfig
                      ├── Command
                      ├── ProgressBudget
                      ├── SnapshotLease
                      ├── TaskScope
                      ├── NativeBatch registrations
                      ├── External operation registrations
                      ├── PublicationTransaction
                      └── DiagnosticSink
```

A workspace may outlive a request. A request cannot outlive its host. A result may outlive its producing request only after explicit promotion to an independently owned domain.

---

# 2. Physical module topology

## 2.1 Directory and package convention

The new compiler namespace is `kova.*`.

```text
compiler/
└── kova/
    ├── core/
    ├── abi/
    ├── diag/
    │   ├── model/
    │   └── render/
    ├── proof/api/
    ├── query/
    │   ├── api/
    │   └── runtime/
    ├── storage/
    ├── source/
    ├── resource/
    ├── artifact/
    │   ├── api/
    │   └── store/
    ├── syntax/
    ├── workspace/
    ├── pkg/
    │   └── solver/
    ├── hir/
    │   └── facts/
    ├── comptime/
    │   ├── api/
    │   └── interpreter/
    ├── sema/
    ├── verify/
    ├── lint/
    │   ├── hir/
    │   └── pir/
    ├── pir/
    │   └── verify/
    ├── progress/
    ├── rts/
    ├── coverage/
    ├── backend/
    │   ├── common/
    │   ├── abi/
    │   ├── aarch64/
    │   ├── x86_64/
    │   ├── wasm/
    │   └── llvm/
    ├── codegen/plan/
    ├── ctjit/
    ├── link/
    ├── sysroot/
    ├── build/
    ├── test/
    ├── obs/compiler/
    ├── compiler/
    ├── host/
    │   ├── platform/
    │   ├── cli/
    │   ├── daemon/
    │   ├── lsp/
    │   ├── obsd/
    │   ├── llvm_worker/
    │   ├── lld_worker/
    │   ├── ct_worker/
    │   └── runner/
    └── tests/
```

Physical resolution is deterministic.

```text
package kova.query.runtime
       ↓
compiler/kova/query/runtime/*.kova
```

All files in a package declare the identical full package name.

```kova
package kova.query.runtime

import kova.query.api.{QueryKey, QueryError}
import kova.resource.{CancellationToken}
import kova.artifact.api.{ArtifactId}
```

The following conventions are mandatory.

- No `.kova` files remain immediately under `compiler/`.
- No `package kova_stage1` or `package stage1.*` declarations remain.
- No relative compiler imports.
- No umbrella import modules.
- No package names inferred from filenames.
- No fallback search by unqualified module leaf.
- No filename matching its containing package's leaf when that would trigger single-file resolution instead of package resolution.
- Test-only packages cannot enter production dependency closures.

The current resolver special-cases `stage1.*` at `compiler/kova_query_scan.kova:1948–1954,2410–2429`, and supports alternate leaf resolution at lines 2207–2252. Replace these compiler-specific rules with manifest-backed `kova.*` resolution.

## 2.2 Exact layer definition

| Layer | Packages |
|---|---|
| L0 | `kova.core`, `kova.abi`, `kova.diag.model`, `kova.proof.api`, `kova.query.api` |
| L1 | `kova.storage`, `kova.source`, `kova.resource`, `kova.artifact.api` |
| L2 | `kova.syntax`, `kova.workspace`, `kova.pkg.solver`, `kova.query.runtime`, `kova.artifact.store` |
| L3 | `kova.hir`, `kova.hir.facts`, `kova.comptime.api` |
| L4 | `kova.sema`, `kova.comptime.interpreter`, `kova.verify`, `kova.lint.hir` |
| L5 | `kova.pir`, `kova.pir.verify`, `kova.progress`, `kova.lint.pir`, `kova.rts`, `kova.coverage` |
| L6 | `kova.backend.abi`, `kova.backend.common`, `kova.codegen.plan` |
| L7 | `kova.backend.aarch64`, `kova.backend.x86_64`, `kova.backend.wasm`, `kova.backend.llvm`, `kova.ctjit` |
| L8 | `kova.link`, `kova.sysroot`, `kova.pkg`, `kova.build`, `kova.test`, `kova.diag.render`, `kova.obs.compiler` |
| L9 | `kova.compiler`, `kova.host.platform`, `kova.host.cli`, `kova.host.daemon`, `kova.host.lsp`, `kova.host.obsd`, `kova.host.llvm_worker`, `kova.host.lld_worker`, `kova.host.ct_worker`, `kova.host.runner`, `kova.tests` |

The additional L9 packages give platform capabilities and independently linked child executables explicit physical ownership.

---

# 3. Complete physical migration inventory

## 3.1 Mapping notation

The following tables are exhaustive for the pinned 228 root files.

| Operation | Meaning |
|---|---|
| MOVE | Transfer the implementation to the designated package, rewrite imports and remove the original file. |
| SPLIT | Distribute implementation responsibilities across the explicitly named target modules and remove the original file. |
| MERGE | Incorporate the implementation into the named target module and remove the original file. |
| DELETE | Remove the implementation or forwarding facade entirely. |

For compactness:

- `driver_fmt:11` means `compiler/driver_fmt.kova:11`.
- Package names omit the common `kova.` prefix.
- `sema/borrow_cfg` means `compiler/kova/sema/borrow_cfg.kova`, declaring `package kova.sema`.
- MOVE retains the source basename, with `driver_` replaced by `command_`, `host_` by `service_`, and `kova_` removed. These mechanical renames apply only to the MOVE table.
- All SPLIT and MERGE destinations use the exact basenames specified in their tables.
- MOVE does not preserve CLI parsing, ambient environment access, or legacy cross-package dependencies inside the transferred implementation.

### Inventory reconciliation

| Disposition | Root files |
|---|---:|
| MOVE | 145 |
| SPLIT | 65 |
| MERGE | 5 |
| DELETE | 13 |
| **Total** | **228** |

Every source stem occurs exactly once across these four dispositions.

## 3.2 MOVE — 145 root files

| Layer | Target package | Existing source stems and anchors |
|---|---|---|
| L0 | `core` | `kinds:10` |
| L0 | `abi` | `abi_flags:8`, `target_abi:4`, `rt_atomic_intrinsics:7` |
| L0 | `proof.api` | `verify_audit:3` |
| L1 | `source` | `frontend_sources:7` |
| L2 | `workspace` | `build_options:11`, `build_script:11`, `build_workspace_resolver:8`, `rt_pkg_policy:12` |
| L2 | `syntax` | `kova_syntax_decl:16`, `kova_syntax_expr:15`, `kova_syntax_type:13` |
| L2 | `artifact.store` | `daemon_flat_cas:12` |
| L3 | `hir.facts` | `kova_hir_manager_authorization:5`, `kova_hir_invariant_index:12`, `kova_hir_region_effect:12`, `kova_resource_facts:14` |
| L4 | `sema` | `kova_hir_proof_index:15`, `kova_hir_probe_cost:10`, `kova_hir_bmeta:17`, `kova_hir_budget:26`, `kova_hir_coherence:26`, `kova_hir_contracts:28`, `kova_hir_derive:30`, `kova_hir_manager:12`, `kova_hir_manager_contracts:13`, `kova_hir_mono:32`, `kova_hir_mono_xpkg:17`, `kova_hir_pattern:17`, `kova_hir_share_generics:23`, `kova_hir_state_machine:22`, `sema_lock_guard:12` |
| L4 | `lint.hir` | `kova_hir_perf_lint:15` |
| L4 | `verify` | `abi_verif_arena_escape:6`, `abi_verif_compact:8`, `kova_final_wave_a:11`, `kova_g2_obligations:14`, `kova_rfc_signoff:12`, `rt_verif_coro:7`, `rt_verif_io_mem:7`, `rt_verif_sync:7`, `verify_cache:11` |
| L5 | `pir` | `rt_suspend_contracts:8` |
| L6 | `backend.abi` | `pir_abi_image:8` |
| L6 | `codegen.plan` | `llvm_cgu_analysis:19` |
| L7 | `backend.wasm` | `direct_wasm32:33` |
| L7 | `backend.llvm` | `llvm_ir_analysis_manager:10`, `llvm_ir_analysis_passes:13`, `llvm_ir_analysis_types:18`, `llvm_ir_lower:26`, `llvm_ir_tv:22`, `llvm_lower_cgu:39`, `llvm_pgo_plan:12` |
| L8 | `build` | `artifact_evidence:31`, `host_cache_accel:16`, `optimization_evidence:15`, `cli_check_governance:20`, `driver_c_bindgen:17`, `driver_copy_cost:13`, `driver_dev_ops:18` |
| L8 | `build` | `driver_doc_model:20`, `driver_doc_render:16`, `driver_doc_runner:22`, `driver_effect_reports:32`, `driver_fix:15`, `driver_fmt:11` |
| L8 | `build` | `driver_inspect:25`, `driver_inspect_hir:20`, `driver_inspect_schema:7`, `driver_inspect_task:34`, `driver_pack3_inspect:15`, `driver_patch:16` |
| L8 | `build` | `driver_query_calls:20`, `driver_query_reindex:14`, `driver_query_v3:45`, `driver_query_workspace:35`, `driver_std:8`, `driver_tool_inputs:7` |
| L8 | `build` | `fmt:7`, `fmt_layout:8`, `fmt_rules:6`, `host_platform_governance:34`, `host_project_build_deps:43`, `host_project_build_manifest:24`, `host_project_native_ownership:15`, `kova_emit_analysis:35`, `kova_fix_rules:12`, `proof_environment:22`, `query_fingerprints:4`, `sema_json:23` |
| L8 | `link` | `dev_hotpatch_diff:32`, `driver_android:11`, `driver_link_args:14`, `driver_msvc_discovery:16`, `host_project_build_link:28`, `lld_win_iat:12` |
| L8 | `test` | `driver_bench:14` |
| L8 | `pkg` | `build_fetch:31`, `host_platform_tidy:34`, `toolchain_update:19` |
| L8 | `sysroot` | `host_wasm_std_policy:4` |
| L8 | `diag.render` | `std_import_hints:9`, `driver_diag_agent:11`, `host_debug_dwarf:9`, `host_debug_format:14`, `host_debug_symbolize:13` |
| L8 | `obs.compiler` | `kova_obs_bundle:8`, `kova_obs_cards:8`, `kova_obs_core:12`, `kova_obs_fairness:11`, `kova_obs_index:11`, `kova_obs_latency:9`, `kova_obs_pgo_map:11`, `kova_obs_profile:7`, `kova_obs_profile_sim:16`, `kova_obs_sidecar:11`, `kova_obs_symbol_store:10`, `kova_obs_symbolize:13`, `kova_obs_why_diff:25`, `llvm_obs_index:12` |
| L8 | `obs.compiler` | `obs_agent_stream:10`, `obs_audit:10`, `obs_audit_queue:14`, `obs_capture_session:26`, `obs_client:12`, `obs_compiler_path:12`, `obs_manifest_cache:14`, `obs_mtls:11`, `obs_operation_dictionary:7`, `obs_protocol:5`, `obs_replay_runner:19`, `obs_runtime_contract_envelope:10`, `obs_runtime_contract_negotiate:11`, `obs_runtime_contract_types:7`, `obs_server:15`, `obs_session_pool:7` |
| L9 | `host.platform` | `host_directory:9`, `host_toolchain:8`, `host_uds:5`, `platform_errno:3` |
| L9 | `host.daemon` | `daemon_protocol:14`, `daemon_session:13` |
| L9 | `host.lsp` | `driver_lsp_query_nav:21` |
| L9 | `host.obsd` | `obsd_main:18` |

The MOVE operation preserves domain functionality. In particular, the semantic index behind `driver_query_v3` remains a supported feature. Its versioned output schema does not justify maintaining a second command dispatcher.

## 3.3 SPLIT — 65 root files

### Build, host and protocol decomposition

| Existing source | Exact target modules |
|---|---|
| `build_cas:15` | `artifact.api/keys`, `artifact.store/objects` |
| `build_dag:16` | `workspace/actions`, `core/digest`, `hir.facts/bmeta`, `sema/validate_bmeta` |
| `build_engine:19` | `build/engine`, `pkg/fetch_plan` |
| `daemon_scheduler:18` | `compiler/admission`, `host.daemon/transport` |
| `direct_backend:27` | `codegen.plan/select`, `build/emit` |
| `doc_tags:21` | `syntax/doc_tags`, `lint.hir/doc_rules`, `build/doc_formats` |
| `driver_build:24` | `build/proofs`, `build/translation` |
| `driver_check:20` | `workspace/discover`, `build/check`, `diag.render/check` |
| `driver_cli:10` | `core/command`, `host.cli/grammar`, `compiler/resolve` |
| `driver_daemon:34` | `host.daemon/rpc`, `host.daemon/control`, `compiler/flight` |
| `driver_daemon_query:35` | `compiler/workspaces`, `sysroot/lease`, `build/check` |
| `driver_dev:29` | `build/watch`, `host.daemon/subscriptions` |
| `driver_diag_run:15` | `diag.render/agent`, `compiler/execute` |
| `driver_lsp:23` | `host.lsp/protocol`, `host.lsp/lanes`, `compiler/revision` |
| `driver_lsp_query:28` | `source/overlay`, `workspace/imports`, `host.lsp/snapshot` |
| `driver_lsp_semantic:23` | `host.lsp/features`, `host.lsp/tokens`, `build/analysis` |
| `driver_main:43` | `host.cli/usage`, `compiler/execute`, `diag.render/usage` |
| `driver_pkg:28` | `host.cli/pkg`, `pkg/operations` |
| `driver_query:21` | `host.cli/query`, `build/catalog` |
| `driver_stdio:6` | `host.platform/streams`, `core/json`, `diag.render/agent` |
| `driver_sysroot:28` | `host.cli/sysroot`, `sysroot/operations` |
| `driver_test_discover:21` | `host.cli/test`, `test/discovery`, `test/admit`, `test/report` |
| `driver_verify:137` | `host.cli/verify`, `build/verify`, `diag.render/verify` |
| `host_cache_gc:10` | `artifact.store/gc`, `compiler/maintenance` |
| `host_driver_tools:27` | `pkg/init`, `build/cache` |
| `host_frontend_cache:16` | `source/inputs`, `artifact.store/stamps` |
| `host_hardening:17` | `resource/pressure`, `artifact.store/gc`, `link/dylib` |
| `host_hotpatch_uds:21` | `host.daemon/hotpatch`, `host.runner/patch` |
| `host_obs_cli:58` | `host.cli/obs`, `obs.compiler/operations` |
| `host_pgo_cli:39` | `host.cli/pgo`, `build/profile` |
| `host_platform:17` | `core/paths`, `host.platform/fs`, `host.platform/process` |
| `host_platform_timings:30` | `obs.compiler/timing`, `build/analysis` |
| `host_resources_cli:18` | `host.cli/resources`, `resource/status` |
| `host_test_runner:23` | `test/batch`, `test/fixtures` |

**Responsibility boundaries**

- `driver_cli.kova:72–95,471–525,771–928` supplies the initial grammar, validation predicates, and argument consumption rules. The new parser produces typed command data.
- `driver_main.kova:44–65,465–686` loses `DriverServices`, `DriverExecutable`, recursive dispatch and early subcommand interception.
- `driver_build.kova:36–130` transfers proof admission to `build/proofs`. Translation validation at lines 131–217 goes to `build/translation`.
- `driver_check.kova:54–184` becomes workspace discovery. Lines 352–585 become typed outcomes. Rendering beginning at line 593 belongs to `diag.render`.
- `driver_daemon.kova:287–309` loses the separate `query_check` execution path.
- `driver_test_discover.kova:696–715` loses its unconditional filesystem-lock retry loop.
- `host_frontend_cache.kova:205` contains an empty end-of-request function. Delete that function.

### Semantic decomposition

| Existing source | Exact target modules |
|---|---|
| `kova_comptime_check:39` | `lint.hir/comptime`, `build/checks` |
| `kova_hir_borrow:41` | `sema/borrow_cfg`, `sema/borrow_places`, `sema/borrow_moves`, `sema/borrow_loans`, `sema/borrow_views`, `sema/borrow_suspension`, `sema/borrow_cleanup`, `sema/borrow_quiescence` |
| `kova_hir_check:40` | `sema/statements`, `sema/types`, `sema/check_body` |
| `kova_hir_check_call:28` | `sema/calls`, `sema/methods`, `sema/builtins` |
| `kova_hir_check_closures:21` | `sema/closures`, `sema/captures`, `sema/projections` |
| `kova_hir_check_const_eval:22` | `comptime.interpreter/scalar`, `sema/const_eval` |
| `kova_hir_check_expr:23` | `sema/expressions`, `sema/inference` |
| `kova_hir_effects:17` | `sema/effect_transfer`, `sema/effect_scc` |
| `kova_hir_lower:28` | `sema/providers`, `sema/unsafe_policy` |
| `kova_hir_model:27` | `hir/declarations`, `hir/body`, `hir.facts/manager`, `hir.facts/cleanup` |
| `kova_hir_pool:38` | `hir/intern`, `hir/type_rows`, `hir/export_index` |
| `kova_hir_resolve:26` | `sema/declarations`, `sema/resolve` |
| `kova_hir_resolve_exports:27` | `sema/imports`, `sema/publication`, `hir/export_index` |

Representative extraction anchors:

| Existing anchor | Destination |
|---|---|
| `kova_hir_borrow.kova:635` | `sema/borrow_cfg` |
| `kova_hir_borrow.kova:1266,4402` | `sema/borrow_loans` |
| `kova_hir_borrow.kova:6194` | `sema/borrow_places` |
| `kova_hir_borrow.kova:8025` | `sema/borrow_moves` |
| `kova_hir_borrow.kova:8559` | `sema/borrow_views` |
| `kova_hir_borrow.kova:10923` | `sema/borrow_cleanup` |
| `kova_hir_model.kova:288–337` | `hir.facts/manager`, `hir.facts/cleanup` |
| `kova_hir_model.kova:339–579` | `hir/declarations` |
| `kova_hir_model.kova:580–747` | `hir/body` |
| `kova_hir_lower.kova:197–227` | `sema/unsafe_policy` |
| `kova_hir_lower.kova:228–270` | Remove redundant whole-package entry variants and implement one provider interface. |

No transitional `TypedHir` compatibility materializer is introduced. Consumers requiring a complete semantic snapshot must explicitly demand the relevant immutable records.

### Query, syntax, backend and entry-point decomposition

| Existing source | Exact target modules |
|---|---|
| `kova_query_build:137` | `build/plan`, `build/execute`, `build/noop`, `link/identity`, `link/stage`, `test/run`, `codegen.plan/summary` |
| `kova_query_build_cas:59` | `obs.compiler/phases`, `codegen.plan/keys`, `build/shards`, `artifact.store/io` |
| `kova_query_cache:18` | `hir/export_codec`, `query.runtime/identity`, `build/hydrate` |
| `kova_query_dag:41` | `query.runtime/ready`, `resource/native`, `sema/frontend`, `pir/lower`, `build/demand` |
| `kova_query_graph:49` | `query.runtime/db`, `query.runtime/green`, `source/text`, `syntax/parse`, `sema/providers`, `pir/proofs`, `build/proofs`, `obs.compiler/dictionary` |
| `kova_query_model:22` | `query.api/keys`, `query.runtime/deps`, `source/stat`, `syntax/digest`, `hir/digest`, `pir/artifact` |
| `kova_query_scan:32` | `syntax/outline`, `workspace/scan`, `workspace/resolve_import` |
| `kova_s1:32` | `compiler/main`, `compiler/register` |
| `kova_s1_driver:41` | `build/project`, `compiler/execute`, `build/analysis` |
| `kova_std_sysroot:29` | `sysroot/index`, `sysroot/pack`, `sysroot/lease` |
| `kova_syntax_arena:9` | `core/span`, `syntax/lexer`, `syntax/ast`, `syntax/trivia` |
| `llvm_jit_bridge:12` | `link/runtime`, `host.runner/invoke` |
| `llvm_lower_link:22` | `link/target`, `link/args`, `link/request`, `host.lld_worker/invoke` |
| `llvm_worker:22` | `backend.llvm/protocol`, `host.llvm_worker/main`, `link/request` |
| `process:5` | `diag.render/usage`, `host.platform/temp` |
| `runtime_abi:6` | `core/text`, `core/paths`, `abi/runtime`, `host.platform/os` |
| `session_config:8` | `core/config`, `compiler/resolve`, `host.platform/environment` |
| `test_manifest:7` | `core/test_case`, `test/selector` |

Hot-hub extraction is governed by these additional rules.

| Existing anchor | Required replacement |
|---|---|
| `kova_query_graph.kova:254–290` | Remove environment resolution from the database. Inject immutable search roots and identity. |
| `kova_query_graph.kova:1136–1257` | Generic red-green validation in `query.runtime/green`. |
| `kova_query_graph.kova:1365–1501` | Delete eager merged dependency exports. Use indexed export access. |
| `kova_query_graph.kova:1502–1648` | Registered semantic providers. |
| `kova_query_graph.kova:1900–1995` | PIR artifact provider. |
| `kova_query_graph.kova:1996–2134` | Immutable, version-checked publication. |
| `kova_query_graph.kova:2415–2614` | Proof contracts, policy inputs and provider-independent proof consumption. |
| `kova_query_graph.kova:2850–2858` | Delete the single-package compatibility wrapper. |
| `kova_query_graph.kova:2859` | Observation dictionary construction. |
| `kova_query_dag.kova:347–365,652–670` | Coordinator-owned ready queues and dependency release. |
| `kova_query_dag.kova:1066–1236` | Frontend provider dispatch. |
| `kova_query_dag.kova:1395–1426` | Delete the encode/decode ownership-detachment path. |
| `kova_query_dag.kova:1486–1640` | Typed backend job preparation. |
| `kova_query_dag.kova:1641–1693` | Delete the polling worker loop. |
| `kova_query_build.kova:1237–1286,6897` | Supervised Runner execution. |
| `kova_query_build.kova:1287–1951` | Link identity, archive inputs and staged outputs. |
| `kova_query_build.kova:2925–2931` | Remove mandatory CGU creation for native linking. |
| `kova_query_build.kova:3853–4155` | Summary-driven CGU planning and CAS probing. |
| `kova_query_build.kova:4365–4444,5660` | Delete command-plan dispatch and replace with typed build execution. |
| `kova_std_sysroot.kova:300,875,1030` | Validation, bundle construction and lazy lease acquisition. |
| `runtime_abi.kova:10–42,277–383` | Inject process, filesystem, environment, and root-discovery capabilities. |

## 3.4 MERGE — 5 root files

| Existing source | Target | Required result |
|---|---|---|
| `build_dag_json:10` | `core/json` | One canonical JSON primitive implementation, also receiving relevant encoding primitives from `driver_stdio`. |
| `compile_session:14` | `compiler/resolve` | One session resolver. Remove `BackendEnvOptions`, duplicated environment lookup, and secondary session construction. |
| `daemon_singleflight:13` | `compiler/flight` | Merge canonical request identity with the new shared-operation owner. |
| `driver_environment:13` | `host.platform/environment` | One bootstrap environment snapshot reader. Delete request-time process environment lookup. |
| `kova_openness_wire:9` | `workspace/openness` | Merge metadata header validation with workspace import admission. |

The existing session duplication is visible in `compiler/compile_session.kova:53–96,125–168` and `compiler/session_config.kova:102–201`.

## 3.5 DELETE — 13 root files

| Existing file and anchor | Reason |
|---|---|
| `compiler/daemon_worker.kova:54–171` | Legacy compiler-worker driver, including process-global argv replacement at lines 80–81. |
| `compiler/direct_aarch64.kova:1–56` | Explicit compatibility facade and obsolete KIR-facing entry. |
| `compiler/driver_doc.kova:1–5` | Import-only umbrella. |
| `compiler/driver_fmt_lint.kova:1–9` | Import-only compatibility facade. |
| `compiler/host_debug_decode.kova:1–10` | Import-only facade. |
| `compiler/host_platform_services.kova:1–16` | Import-only integration facade. |
| `compiler/host_project_build.kova:1–5` | Import-only umbrella. |
| `compiler/kova_hir.kova:1–19` | Import-only semantic umbrella. |
| `compiler/kova_hir_aspect.kova:1–230` | Legacy aspect lowering. Retain the explicit unmigrated-aspect diagnostic. |
| `compiler/kova_query.kova:1–10` | Query forwarding facade. |
| `compiler/kova_syntax.kova:1–7` | Parser forwarding facade. |
| `compiler/llvm_ir_analysis.kova:1–6` | LLVM analysis umbrella. |
| `compiler/obs_runtime_contract.kova:17–21` | Import-only contract umbrella. |

Deleting `daemon_worker.kova` also removes `daemon_worker_main`, the recursive `exec_fn` callback, process argv mutation, and worker-reset pseudo-commands. Generic process creation and clock functionality are implemented through the platform capability contract.

The legacy aspect helper paths in `compiler/kova_hir_resolve.kova:253–320` must be removed together with the aspect module, except for explicit rejection of unsupported source syntax.

## 3.6 All 26 existing subdirectories

For directory MOVE operations, preserve existing relative basenames unless a specific rename is listed. For directory SPLIT operations, each unlisted child goes to the stated default package.

| # | Existing directory | Kova files | Disposition and exact destination |
|---:|---|---:|---|
| 1 | `arg_governor/` | 16 | SPLIT. G00–G08 and G13–G14 → L1 `resource`. G09–G12 → L9 `host.platform`. G15 → L9 `tests/governor`. |
| 2 | `backend/` | 0 | SPLIT native bridge sources between L7 `backend.llvm/bridge`, L9 `host.lld_worker/bridge`, and L9 `host.runner/bridge`. See §3.7. |
| 3 | `build/` | 1 | MOVE `runtime_components` → L8 `build`. |
| 4 | `cli/` | 1 | MOVE `explain` → L8 `build/explain_cost`. |
| 5 | `compile_baseline/` | 6 | SPLIT. `c3_cas_quota_audit` → L2 `artifact.store`; `cgu_partition` → L6 `codegen.plan`; `r1_llvm_cgu_lifecycle` → L7 `backend.llvm`; `r2_release_nonlto_cache` → L8 `build`; `s0_perf_baseline` → L0 `core/phase_metrics`; `s1_bounded_emit_buf` → L1 `storage`. |
| 6 | `comptime/` | 7 | SPLIT. `capabilities`, `contract`, `read_set`, `semantic_policy` → L3 `comptime.api`; `interpreter` → L4 `comptime.interpreter`; `result_cache` → L4 `sema/ct_cache`; `execution` → L4 `sema/ct_service` with injected execution interface. |
| 7 | `coverage/` | 4 | SPLIT. `region_contract`, `native_fast_counter_cache` → L5 `coverage`; `llvm23_instrprof_covmap` → L7 `backend.llvm`; `lcov_json_lsp_reporter` → L8 `diag.render`. |
| 8 | `ct_jit/` | 5 | SPLIT. `host_abi`, `protocol` → L7 `ctjit`; `arena`, `host_services` → L9 `host.ct_worker`; DELETE `bootstrap_stub`. |
| 9 | `dev_cache/` | 17 | SPLIT according to §3.8. |
| 10 | `diagnostics/` | 27 | SPLIT according to §3.8. |
| 11 | `direct_aarch64/` | 11 | MOVE all target lowering, ABI, frame, allocation and object implementation → L7 `backend.aarch64`. |
| 12 | `direct_common/` | 9 | SPLIT. `llvm_abi` → L6 `backend.abi`; `direct_caps` → L6 `codegen.plan`; remaining seven → L6 `backend.common`. |
| 13 | `direct_x86_64/` | 13 | MOVE all target implementations → L7 `backend.x86_64`. |
| 14 | `hir/` | 1 | MOVE `cfg_place_state` → L3 `hir.facts`. |
| 15 | `hir_facts/` | 8 | MOVE all eight → L3 `hir.facts`. |
| 16 | `lint/` | 12 | SPLIT. `model`, `registry`, `selection`, `reference_usage`, `rules_agent_traps`, `rules_cfg`, `rules_perf` → L4 `lint.hir`; `pir_pass` → L5 `lint.pir`; `autofix`, `baseline`, `engine` → L8 `build`; `output` → L8 `diag.render`. |
| 17 | `opt/` | 25 | SPLIT according to §3.8. Delete the `opt` package boundary. |
| 18 | `pgo/` | 14 | SPLIT. `kpgo_catalog`, `kpgo_codec`, `kpgo_codec_v2`, `kpgo_ir`, `kpgo_match`, `kpgo_raw` → L5 `pir`; remaining eight → L8 `build`. Transport-specific OBS acquisition uses injected observation input. |
| 19 | `pir/` | 47 | SPLIT according to §3.8. |
| 20 | `pkg/` | 1 | MOVE `solver` → L2 `pkg.solver/resolve`. |
| 21 | `progress/` | 5 | SPLIT. `inspect` → L8 `build/inspect_progress`; remaining four → L5 `progress`. |
| 22 | `rts/` | 6 | SPLIT. `cli_runner` → L8 `test/affected`; `dep_graph`, `hir_capture`, `sidecars`, `test_cas` → L5 `rts`; DELETE `port_skeleton`. |
| 23 | `storage/` | 11 | SPLIT. `artifact` → L2 `artifact.store/root`; `manifest` → L2 `workspace/manifest`; `command` → L9 `host.platform/command`; `supply_chain_caps` → L1 `resource/supply_chain`; `storage` → L1 `storage/buffer`; remaining six → L1 `storage`. |
| 24 | `tests/` | 3 | MOVE to L9 test-only packages `tests.generic_channel`, `tests.pir_bce_branch_exit`, `tests.pir_bce_simd_wrapping`. |
| 25 | `verify/` | 38 | SPLIT according to §3.8. |
| 26 | `workspace/` | 2 | MOVE `graph`, `resolve` → L2 `workspace`. |
| | **Total** | **290** | |

The two nested deletions have concrete evidence.

- `compiler/ct_jit/bootstrap_stub.kova:1–37` implements a disabled bootstrap stub.
- `compiler/rts/port_skeleton.kova:1–9` returns an unconditional readiness Boolean.

Both disappear from the target tree.

## 3.7 Native bridge boundaries

The existing native bridge contains 14 C/C++/header files under `compiler/backend/llvm/bridge/`.

| Current file | Exact physical destination |
|---|---|
| `llvm_bridge.cpp` | SPLIT into `backend/llvm/bridge/codegen.cpp`, `host/lld_worker/bridge/link.cpp`, `host/llvm_worker/bridge/entry.cpp` |
| `llvm_bridge.h` | SPLIT into `backend/llvm/bridge/codegen.h`, `host/lld_worker/bridge/link.h` |
| `llvm_bridge_jit.cpp` | `host/runner/bridge/jit.cpp` |
| `llvm_bridge_lazy.c` | `backend/llvm/bridge/loader.c`, restricted to codegen loading |
| `pir_dwarf.cpp` | `backend/llvm/bridge/pir_dwarf.cpp` |
| `pir_lower.cpp` | `backend/llvm/bridge/pir_lower.cpp` |
| `pir_lower_internal.h` | `backend/llvm/bridge/pir_lower_internal.h` |
| `cbpir_wire.h` | `backend/common/wire/cbpir_wire.h` |
| `pir_lower_agg.cpp` | `backend/llvm/bridge/pir_lower_agg.cpp` |
| `pir_lower_expr.cpp` | `backend/llvm/bridge/pir_lower_expr.cpp` |
| `pir_lower_rt.cpp` | `backend/llvm/bridge/pir_lower_rt.cpp` |
| `pir_types.cpp` | `backend/llvm/bridge/pir_types.cpp` |
| `pir_lower_control.cpp` | `backend/llvm/bridge/pir_lower_control.cpp` |
| `macho_stack.c` | `host/platform/native/macho_stack.c` |

The linker extraction is grounded in `compiler/backend/llvm/bridge/llvm_bridge.cpp:632,707,1445,1480,1581`.

No compiler executable links the JIT implementation from `llvm_bridge_jit.cpp`. The Runner owns that implementation.

## 3.8 Detailed nested-directory splits

### `dev_cache/`

| Target | Existing children |
|---|---|
| L2 `artifact.store` | `bundle_range_index`, `cas_gc_quota`, `cas_singleflight`, `chunk_kview`, `lean_disk_gc`, `remote_cost_selector_kernel`, `trust_domain_kernel`, `wire_canonical` |
| L3 `comptime.api` | `shm_zero_copy_comptime` protocol and shared world descriptors |
| L6 `codegen.plan` | `pass_fingerprint` |
| L8 `link` | `lazy_dwarf_link`, `link_action_input`, `macho_adhoc_codesign` |
| L8 `build` | `blast_canary`, `feature_gate`, `pipeline_bridge`, `ratchet_enforcer` |

`pipeline_bridge` is renamed `cache_policy`. Delete any forwarding-only implementation.

### `diagnostics/`

| Target | Existing children |
|---|---|
| L0 `diag.model` | `origin`, `registry`, `incident_trigger_model`, `incident_trigger_types`, `incident_bundle_schema` |
| L4 `lint.hir` | `call_protocol_classifier`, `repair` |
| L8 `diag.render` | All remaining children, except those listed below |
| L8 `obs.compiler` | `obs_readonly_router`, `live_provider_adapter`, `live_read_model`, `site_map_manifest` |
| L2 `artifact.store` | `incident_bundle_store` byte storage, without diagnostic policy |

All generic diagnostic facts remain independent of CLI and observation protocols.

### `opt/`

| Target | Existing children |
|---|---|
| L1 `storage` | `scratch_arena` |
| L2 `workspace` | `input_discovery_index` |
| L2 `artifact.store` | `cacheable_env_key`, `projection_cas`, `kbm3_layout` |
| L4 `sema` | `generic_gec`, `sema_used_symbols_cutoff`, `table_derive_json` |
| L5 `pir` | `coro_cgu_unlock`, `modal_escape`, `scc_batch_switch` |
| L6 `codegen.plan` | `compiler_pgo_layout`, `package_prelink_plan`, `outline_tape_dag` |
| L7 `backend.aarch64` | `aarch64_direct_emitter` |
| L7 `backend.wasm` | `wasm32_direct_emitter` |
| L7 `backend.llvm` | `mvs_llvm_attrs`, `rt_thinlto_inline` |
| L8 `link` | `coff_x86_64_writer`, `dwarf5_ehframe_writer`, `elf64_direct_writer`, `thinlto_icf_cas` |
| L8 `sysroot` | `std_kbm3_bundle` |
| L8 `test` | `persistent_test_host` |
| L9 `host.daemon` | `hotpatch_uds_protocol` |

`cacheable_env_key` becomes a canonical configuration fingerprint function accepting immutable values.

### `pir/`

The default target is L5 `kova.pir`.

| Exception | Target |
|---|---|
| `abi_consistency_gate`, `abi_table`, `c_abi_plan` | L6 `backend.abi` |
| `cbpir_cgu` | L6 `codegen.plan` |
| `cbpir_verify`, `cleanup_coro_verify`, `cleanup_verify`, `coro_certificate`, `range_certificate`, `verify_types` | L5 `pir.verify` |
| `progress_points` | L5 `progress` |
| `pco_manager`, `pco_plan`, `pco_verified_facts`, `manager_guard` | L5 `pir`, consuming L0 proof contracts |
| `optimization_evidence` | L5 `pir.verify/evidence` |
| `hir_to_cbpir` | SPLIT into `pir/lower_body`, `pir/lower_context`, `pir/lower_result` |

PIR lowering produces ABI-neutral signatures. L6 classifies them for concrete targets. Move any target classification currently required during lowering behind the immutable ABI description contract.

### `verify/`

The default target is L4 `kova.verify`.

| Exception | Target |
|---|---|
| `proof_api` | L0 `proof.api/contracts` |
| `hir_to_smt` | SPLIT into `verify/smt_context`, `verify/smt_expr`, `verify/smt_memory`, `verify/smt_contract`, `verify/smt_manager`, `verify/smt_control` |
| `verify_driver` | SPLIT into `verify/obligations`, `verify/verdict`, `verify/report_model`, `diag.render/proof_human`, `diag.render/proof_json`, `diag.render/proof_agent` |
| `verify_obs_conflict` | SPLIT into `verify/conflict_model`, `verify/conflict_decode`, `verify/conflict_reconcile`, `verify/conflict_quarantine`, `diag.render/conflict_report` |
| `z3_runner` | SPLIT into `verify/z3_request`, `verify/z3_decode`, `verify/z3_witness` |
| `z3_scheduler` | `verify/solver_plan`, with actual execution owned by RequestScope |
| `z3_pool` | Retain partitioning, framing, validation and reset-policy logic in `verify/z3_protocol`. Physical process ownership moves to the supervisor. |

Rendering extraction is directly supported by `compiler/verify/verify_driver.kova:1495,2068,2448,2456,2503`.

---

# 4. Dependency matrix and enforcement

## 4.1 Allowed layer edges

A row imports the columns marked `✓`. `D` denotes an explicitly enumerated same-layer dependency.

| Importer | L0 | L1 | L2 | L3 | L4 | L5 | L6 | L7 | L8 | L9 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| L0 | D | | | | | | | | | |
| L1 | ✓ | D | | | | | | | | |
| L2 | ✓ | ✓ | D | | | | | | | |
| L3 | ✓ | ✓ | ✓ | D | | | | | | |
| L4 | ✓ | ✓ | ✓ | ✓ | D | | | | | |
| L5 | ✓ | ✓ | ✓ | ✓ | ✓ | D | | | | |
| L6 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | D | | | |
| L7 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | D | | |
| L8 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | D | |
| L9 | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | D |

The lower-layer allowance is subject to package-specific restrictions below. A lower layer number alone does not authorize access to an implementation-specific package.

## 4.2 Same-layer edges

All same-layer edges outside this list are forbidden.

| Importer | Permitted same-layer imports |
|---|---|
| `abi` | `core` |
| `diag.model` | `core` |
| `proof.api` | `core`, `abi` |
| `query.api` | `core`, `abi`, `diag.model`, `proof.api` |
| `source` | `storage` |
| `resource` | `storage` |
| `artifact.api` | `storage` |
| `workspace` | `syntax`, `pkg.solver` |
| `query.runtime` | None |
| `artifact.store` | None |
| `hir.facts` | `hir` |
| `comptime.api` | `hir`, `hir.facts` |
| `sema` | None |
| `comptime.interpreter` | None |
| `verify` | None |
| `lint.hir` | None |
| `pir.verify` | `pir` |
| `progress` | `pir` |
| `lint.pir` | `pir` |
| `coverage` | `pir` |
| `rts` | `pir` |
| `backend.common` | `backend.abi` |
| `codegen.plan` | `backend.abi`, `backend.common` |
| L7 packages | None |
| `link` | None |
| `sysroot` | None |
| `pkg` | None |
| `obs.compiler` | None |
| `diag.render` | `obs.compiler` |
| `build` | `link`, `sysroot`, `pkg`, `obs.compiler`, `diag.render` |
| `test` | `build`, `obs.compiler`, `diag.render` |
| `host.cli` | `host.platform` |
| `host.daemon` | `host.platform` |
| `host.lsp` | `host.platform` |
| `host.obsd` | `host.platform` |
| `host.llvm_worker` | `host.platform` |
| `host.lld_worker` | `host.platform` |
| `host.ct_worker` | `host.platform` |
| `host.runner` | `host.platform` |
| `compiler` | `host.platform`, `host.cli`, `host.daemon`, `host.lsp` |
| `tests.*` | Explicit test manifest dependencies only |

The three inbound protocol adapters produce typed events. They never import `kova.compiler`. The composition root owns dispatch.

## 4.3 Mandatory dependency inversions

### Inversion 1 — Query runtime and providers

Current violations are structurally visible in `compiler/kova_query_model.kova:5–17`, where query models import TypedHIR and PIR lowering.

L2 `query.runtime` may import only:

```text
kova.core
kova.abi
kova.query.api
kova.diag.model
kova.proof.api
kova.storage
kova.source
kova.resource
kova.artifact.api
```

Provider registration occurs exclusively in `kova.compiler/register.kova`.

```kova
package kova.query.api

pub struct QueryKey {
    pub kind: u16,
    pub subject: u64,
    pub instance: u64,
    pub projection: u16,
}

pub struct ValueId {
    pub domain: u32,
    pub index: u32,
    pub generation: u64,
}

pub enum QueryError {
    Cancelled,
    Cycle(QueryKey),
    InvalidKey,
    MissingProvider(u16),
    InvalidArtifact,
    ResourceExhausted,
    ProviderFailed(u32),
}

pub enum ProviderStep {
    Need(QueryKey),
    Produced(ValueId),
    Failed(QueryError),
}

pub struct ProviderCall {
    pub request: u64,
    pub revision: u64,
    pub frame: u64,
    pub key: QueryKey,
}

pub trait QueryProvider {
    pub fn evaluate(self, call: ProviderCall) -> ProviderStep
}
```

`ValueId` identifies an independently retained immutable result. It cannot be reconstructed from a scratch address.

The runtime maintains provider descriptors, dependency edges, ordering, waiters, and revision validation. It never materializes `TypedHir`, calls LLVM, or parses source text directly.

### Inversion 2 — Sema and comptime

`kova.sema` imports `kova.comptime.api`.

```kova
package kova.comptime.api

pub enum CtEngine {
    Scalar,
    Interpreter,
    NativeWorker,
}

pub enum CtError {
    Cancelled,
    FuelExhausted,
    ForbiddenRead,
    InvalidInput,
    Unavailable,
    WorkerFailed,
    InvalidResult,
}

pub struct CtRequest {
    pub request: u64,
    pub revision: u64,
    pub body: u64,
    pub input: u64,
    pub fuel: u64,
    pub policy_digest: String,
    pub engine: CtEngine,
}

pub struct CtResult {
    pub value: u64,
    pub reads: u64,
    pub fuel_used: u64,
}

pub trait CtExecution {
    pub fn execute(self, request: CtRequest) -> Result[CtResult, CtError]
}
```

The composition root injects the permitted interpreter and native broker implementations.

`compiler/comptime/execution.kova:47–79` supplies the original execution-service concept. Remove its concrete engine-selection dependency from semantic execution.

### Inversion 3 — Verify and PIR

The existing proof API at `compiler/verify/proof_api.kova:11–37,48–84,116–226` moves to L0.

- L4 emits proof outcomes and evidence.
- L5 consumes validated proof contracts.
- L8 connects operation-specific verification authority to lowering.
- No L4 source imports `kova.pir`.
- `kova.pir` and `kova.pir.verify` cannot import the concrete `kova.verify` package.

A stored proof report cannot construct live Manager-PCO authority.

### Inversion 4 — Diagnostic facts and rendering

```kova
package kova.diag.model

pub enum Severity {
    Note,
    Warning,
    Error,
    Fatal,
}

pub struct DiagnosticFact {
    pub code: u32,
    pub severity: Severity,
    pub file: u32,
    pub start: u32,
    pub end: u32,
    pub phase: u16,
    pub subject: u64,
    pub template: u32,
    pub arguments: u64,
    pub cause: Option[u64],
}
```

L0–L7 produce structured facts. Rendering, localization, CLI color, source excerpts, JSON, agent format and LSP conversion belong to L8 or the L9 protocol encoder.

The deterministic sort key is:

```text
(
    canonical_workspace_relative_path,
    start_byte,
    end_byte,
    severity_rank,
    diagnostic_code,
    phase_rank,
    stable_subject_key,
    normalized_argument_digest,
    normalized_cause_digest
)
```

Deduplication compares the complete normalized fact, including relevant causes. Worker ID, collection order and transient allocation identity are prohibited sort components.

---

# 5. Boundary audit and CMake contract

## 5.1 Single authoritative package manifest

Introduce:

```text
contracts/compiler_packages_v2.json
```

The manifest is authoritative for package membership, layer assignment, source roles, allowed same-layer edges, restricted dependencies, entry points and native linkage.

Representative schema instance:

```json
{
  "schema_version": 2,
  "source_root": "compiler/kova",
  "namespace": "kova",
  "packages": [
    {
      "name": "kova.query.runtime",
      "layer": 2,
      "directory": "query/runtime",
      "role": "library",
      "same_layer": [],
      "lower_packages": [
        "kova.core",
        "kova.abi",
        "kova.query.api",
        "kova.diag.model",
        "kova.proof.api",
        "kova.storage",
        "kova.source",
        "kova.resource",
        "kova.artifact.api"
      ],
      "external_roots": ["std", "rt"],
      "native_groups": []
    },
    {
      "name": "kova.compiler",
      "layer": 9,
      "directory": "compiler",
      "role": "compiler_entry",
      "same_layer": [
        "kova.host.platform",
        "kova.host.cli",
        "kova.host.daemon",
        "kova.host.lsp"
      ],
      "lower_packages": "*",
      "external_roots": ["std", "rt"],
      "native_groups": ["platform"]
    }
  ],
  "entrypoints": {
    "kova": "compiler/kova/compiler/main.kova",
    "kova-obsd": "compiler/kova/host/obsd/obsd_main.kova",
    "kova-llvm-worker": "compiler/kova/host/llvm_worker/main.kova",
    "kova-lld-worker": "compiler/kova/host/lld_worker/main.kova",
    "kova-ct-worker": "compiler/kova/host/ct_worker/main.kova",
    "kova-runner": "compiler/kova/host/runner/main.kova"
  },
  "required_modules": [
    "kova.verify.atomic_artifact",
    "kova.verify.evidence_graph",
    "kova.verify.herd7_m2",
    "kova.verify.herd7_m3"
  ],
  "root_kova_file_limit": 0,
  "allow_unknown_packages": false,
  "allow_legacy_imports": false
}
```

Schema constraints:

| Field | Constraint |
|---|---|
| `name` | Unique, fully qualified, matches directory exactly |
| `layer` | Integer from 0 through 9 |
| `directory` | Relative POSIX path, no traversal or symlink escape |
| `role` | `library`, `compiler_entry`, `service_entry`, `isolated_worker`, `test` |
| `same_layer` | Explicit array, defaults to empty |
| `lower_packages` | Exact array or `"*"` subject to universal restrictions |
| `external_roots` | Explicit allowlist |
| `native_groups` | Subset of `platform`, `llvm_codegen`, `lld`, `jit`, `sandbox` |
| `entrypoints` | Existing files with exactly one `main` each |
| `required_modules` | Existing non-forwarding implementations |

A package entry covers files immediately inside its directory. Descendant directories require separate package entries.

## 5.2 Upgrade `scripts/audit_stage1_boundaries.py`

The existing five-layer heuristic at `scripts/audit_stage1_boundaries.py:20–99` must be deleted. Its fallback at line 82 currently assigns an unclassified module to the top layer, which would hide migration omissions.

Retain and extend:

- Tokenization at lines 112–327.
- Import graph construction at lines 411–426.
- SCC detection at lines 427–492.
- Existing standard-library and foundation checks at lines 589–679.
- Machine-readable reporting at lines 681–704.

Replace `resolve_import()` at lines 373–393 with exact manifest resolution.

### Mandatory audit rules

| ID | Rejection condition |
|---|---|
| `K2B001` | Root-level compiler `.kova` file |
| `K2B002` | Missing or duplicate package membership |
| `K2B003` | Package declaration and directory mismatch |
| `K2B004` | Unknown compiler import |
| `K2B005` | Upward layer import |
| `K2B006` | Unauthorized same-layer edge |
| `K2B007` | Package dependency cycle |
| `K2B008` | File import cycle where explicit module imports exist |
| `K2B009` | `stage1.*`, `kova_stage1`, or unqualified compiler import |
| `K2B010` | Import-only compiler umbrella |
| `K2B011` | Forwarding-only compatibility module |
| `K2B012` | Query runtime imports concrete provider |
| `K2B013` | Semantic engine imports concrete CT engine |
| `K2B014` | PIR and Verify import each other's implementation |
| `K2B015` | Lower-layer diagnostic rendering or direct stream output |
| `K2B016` | Ambient environment, argv or cwd access outside the platform snapshot boundary |
| `K2B017` | Process environment or process argv mutation |
| `K2B018` | Mutable compiler-global state |
| `K2B019` | Direct unmanaged external process creation |
| `K2B020` | Production dependency on a test package |
| `K2B021` | Unauthorized native bridge or JIT dependency |
| `K2B022` | ISA allowlist violation |
| `K2B023` | Duplicate compiler entry or command dispatcher |
| `K2B024` | Missing required verification implementation |
| `K2B025` | Unclassified source or native bridge file |

Core graph logic:

```python
def permitted_edge(source, target):
    if source.name == target.name:
        return True

    if target.role == "test" and source.role != "test":
        return False

    if target.layer > source.layer:
        return False

    if target.layer == source.layer:
        return target.name in source.same_layer

    allowed = source.lower_packages

    if allowed != "*" and target.name not in allowed:
        return False

    return not violates_mandatory_inversion(source, target)
```

Run Tarjan SCC analysis on the **package graph**, excluding intra-package self edges.

An import with an unknown target is an error. An ambiguous target is an error. Missing files cannot silently disappear from the graph.

### Structural and semantic checks

The Python scanner enforces lexical and import-level rules. Forwarding detection identifies packages containing only imports, aliases, or argument-preserving calls into another package.

The compiler's semantic audit additionally resolves aliased calls, method dispatch, transitive forwarding and global mutability. A lexical scanner alone cannot soundly establish all these properties.

### JSON result

```json
{
  "schema_version": 2,
  "ok": false,
  "root_files": 0,
  "package_count": 52,
  "violations": [
    {
      "rule": "K2B012",
      "file": "compiler/kova/query/runtime/db.kova",
      "line": 17,
      "source": "kova.query.runtime",
      "target": "kova.sema",
      "message": "Query runtime imports a semantic provider"
    }
  ],
  "cycles": [],
  "unclassified_files": [],
  "entrypoint_closures": {}
}
```

`package_count` is computed from the manifest. The example value is illustrative.

## 5.3 Upgrade `scripts/check_arch_ratchet.py`

Current ceilings are defined at `scripts/check_arch_ratchet.py:21–32`. Current counting logic is at lines 200–230.

Replace migration-sensitive ceilings with:

```python
MAX_COMPILER_ROOT_KOVA_FILES = 0
MAX_LEGACY_STAGE1_IMPORTS = 0
MAX_COMPILER_HOST_SETENV = 0
MAX_COMPILER_HOST_SET_ARGS = 0
MAX_AMBIENT_ENV_READS_OUTSIDE_PLATFORM = 0
MAX_MUTABLE_COMPILER_GLOBALS = 0
MAX_LEGACY_DRIVER_FACADES = 0
MAX_UNMANAGED_PROCESS_LAUNCHES = 0
MAX_UNMANAGED_WORKER_SPAWNS = 0
MAX_UNCLASSIFIED_COMPILER_FILES = 0
```

Preserve existing forbidden architecture tokens and native-layout restrictions.

The existing `.destroy()` ceiling must remain non-increasing until each use is classified. Shared managers such as `TaskMgr` still require explicit owner-controlled destruction. Blanket removal of `.destroy()` would introduce leaks.

## 5.4 Upgrade `cmake/KovaBootstrapSources.cmake`

Current behavior:

- Lines 8–18 recursively glob compiler sources and select `compiler/kova_s1.kova`.
- Lines 23–36 collect Tier-0 standard-library sources.
- Lines 40–52 include the ISA allowlist and source manifest.
- Lines 218–251 calculate source membership hashes and depfile inputs.
- Lines 259–264 narrow exact-depfile prerequisites.

Target behavior:

1. Read the same package manifest as the audit.
2. Generate a deterministic build-directory source manifest.
3. Calculate the import closure independently for each executable.
4. Fail configuration for missing sources, unknown packages, illegal edges, or native group violations.
5. Exclude all test and isolated-worker sources from the compiler executable's source closure.
6. Preserve source membership hashing and depfile rewriting.

Proposed CMake structure:

```cmake
set(KOVA_COMPILER_PACKAGE_MANIFEST
    "${CMAKE_CURRENT_SOURCE_DIR}/contracts/compiler_packages_v2.json")

set(KOVA_COMPILER_ENTRY
    "${CMAKE_CURRENT_SOURCE_DIR}/compiler/kova/compiler/main.kova")

set(KOVA_OBSD_ENTRY
    "${CMAKE_CURRENT_SOURCE_DIR}/compiler/kova/host/obsd/obsd_main.kova")

set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
    "${KOVA_COMPILER_PACKAGE_MANIFEST}")

file(GLOB_RECURSE KOVA_DISCOVERED_COMPILER_SOURCES
    CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_SOURCE_DIR}/compiler/*.kova")

execute_process(
    COMMAND "${Python3_EXECUTABLE}"
            "${CMAKE_CURRENT_SOURCE_DIR}/scripts/audit_stage1_boundaries.py"
            --root "${CMAKE_CURRENT_SOURCE_DIR}"
            --manifest "${KOVA_COMPILER_PACKAGE_MANIFEST}"
            --emit-cmake
            "${CMAKE_CURRENT_BINARY_DIR}/compiler_packages_v2.cmake"
    RESULT_VARIABLE KOVA_BOUNDARY_STATUS
)

if(NOT KOVA_BOUNDARY_STATUS EQUAL 0)
    message(FATAL_ERROR "Compiler v2 package boundary audit failed")
endif()

include("${CMAKE_CURRENT_BINARY_DIR}/compiler_packages_v2.cmake")
include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/KovaIsaBootstrapSources.cmake")

set(_keel_stage1_entry "${KOVA_COMPILER_ENTRY}")
set(_keel_obsd_entry "${KOVA_OBSD_ENTRY}")
set(_keel_stage1_sources ${KOVA_COMPILER_CLOSURE})

list(SORT _keel_stage1_sources)
list(REMOVE_DUPLICATES _keel_stage1_sources)
```

The generated CMake manifest defines:

```text
KOVA_COMPILER_CLOSURE
KOVA_OBSD_CLOSURE
KOVA_LLVM_WORKER_CLOSURE
KOVA_LLD_WORKER_CLOSURE
KOVA_CT_WORKER_CLOSURE
KOVA_RUNNER_CLOSURE
KOVA_TEST_ONLY_SOURCES
KOVA_REQUIRED_VERIFICATION_SOURCES
KOVA_NATIVE_PLATFORM_SOURCES
KOVA_NATIVE_CODEGEN_SOURCES
KOVA_NATIVE_LLD_SOURCES
KOVA_NATIVE_RUNNER_SOURCES
```

The glob detects filesystem membership changes. The validated manifest determines executable composition.

Both exact-depfile mode and ordinary mode depend on the package manifest, audit tool, generated source list, required verification modules and membership hash.

Relocate generated query fingerprints from the old location identified at `cmake/KovaBootstrapSources.cmake:168–169` to:

```text
<build>/query-sources/compiler/kova/build/query_fingerprints.kova
```

Exactly one generated or checked-in fingerprint implementation enters each compilation.

### ISA closure

Preserve all seven files at `cmake/KovaIsaBootstrapSources.cmake:13–21`.

```text
types.kova
aarch64_types.kova
x86_64_types.kova
aarch64_enc.kova
x86_64_enc.kova
fixup.kova
metadata_types.kova
```

No L2 vector-backed ISA emitter or L3 executable-memory/linker module may enter the compiler closure.

---

# 6. CompilerHost and immutable session configuration

## 6.1 API conventions

The following Kova declarations use pinned language conventions.

- `x: T` is a borrowed argument.
- `mut x: T` is a mutable borrow.
- `move x: T` transfers ownership.
- `@unique` identifies a move-only resource.
- `impl Drop` performs deterministic cleanup.
- `[]T` is a borrowed slice.
- `Result[T, E]` represents recoverable failure.
- `@no_suspend` applies to lock-held transition kernels.
- `@no_alloc` applies only to operations with a verified allocation-free implementation.

Kova declaration blocks below specify public signatures and layouts. Method signatures without bodies are interface specifications for their named implementation files. New compiler-owned types and methods are distinguished from existing standard-library APIs.

## 6.2 Fundamental identifiers

**File:** `compiler/kova/core/identity.kova`

```kova
package kova.core

@derive(Eq, Hash)
pub struct RequestId {
    pub host: u64,
    pub sequence: u64,
}

@derive(Eq, Hash)
pub struct WorkspaceId {
    pub value: u64,
}

@derive(Eq, Hash)
pub struct RevisionId {
    pub workspace: WorkspaceId,
    pub sequence: u64,
}

@derive(Eq, Hash)
pub struct OperationId {
    pub request: RequestId,
    pub sequence: u64,
}

@derive(Eq, Hash)
pub struct SlotKey {
    pub pool: u64,
    pub index: u32,
    pub generation: u64,
}

@derive(Eq, Hash)
pub struct ProcessKey {
    pub host: u64,
    pub index: u32,
    pub generation: u64,
}

pub enum ModuleState {
    Init,
    Ready,
    Quiesce,
    Teardown,
}
```

All sequences begin at one. Zero is reserved for invalid or uninitialized wire input.

Checked overflow retires the owning identity domain. Identifiers never wrap.

## 6.3 Command ADT

The existing `Command` at `compiler/driver_cli.kova:22–63` is a name enumeration. `DriverCommandPlan` at lines 146–166 subsequently repeats command information as strings.

Replace both with a payload-bearing ADT.

**File:** `compiler/kova/core/command.kova`

```kova
package kova.core

import std.collections.{Vec}

pub enum OutputFormat {
    Human,
    Json,
    Agent,
}

pub enum BackendMode {
    Auto,
    Direct,
    DirectStrict,
    Llvm,
}

pub enum Optimization {
    O0,
    O1,
    O2,
    O3,
    Size,
}

pub enum CoroMode {
    Auto,
    Stackless,
}

pub enum BuildKind {
    Executable,
    Object,
    StaticLibrary,
    SharedLibrary,
    Header,
    Analysis,
}

pub enum CacheMode {
    Enabled,
    ReadOnly,
    Disabled,
}

pub enum ObsMode {
    Off,
    Lite,
    Train,
}

pub enum ToolOperation {
    Bench,
    Bindgen,
    Debug,
    Obs,
    Pgo,
    Profile,
    Wasm,
    Resources,
    External,
}

pub enum PackageOperation {
    Init,
    Update,
    Fetch,
    Add,
    Install,
    Tidy,
}

pub enum InspectionKind {
    Source,
    Hir,
    Task,
    Progress,
    PublicApi,
    Iteration,
    Permissions,
    Captures,
    ApiSurface,
    WireShape,
    AiContext,
}

pub enum DaemonOperation {
    Start,
    Serve,
    Stop,
    Status,
    Register,
    Unregister,
}

pub enum SysrootOperation {
    Build,
    Verify,
    Path,
}

pub enum OptionValue {
    Flag(bool),
    Integer(i64),
    Unsigned(u64),
    Text(String),
    Path(String),
}

pub struct TypedOption {
    pub key: u16,
    pub value: OptionValue,
    pub argument_index: u32,
}

pub struct CompileCommand {
    pub inputs: Vec[String],
    pub output: Option[String],
    pub kind: BuildKind,
    pub workspace: bool,
    pub all_targets: bool,
    pub packages: Vec[String],
    pub defines: Vec[String],
    pub link_inputs: Vec[String],
    pub emit_cbpir: Option[String],
    pub emit_depfile: Option[String],
    pub emit_analysis: Option[String],
    pub syntax_only: bool,
}

pub struct RunCommand {
    pub compile: CompileCommand,
    pub arguments: Vec[String],
    pub hot_reload: bool,
}

pub struct TestCommand {
    pub compile: CompileCommand,
    pub discover: bool,
    pub filters: Vec[String],
    pub arguments: Vec[String],
    pub affected: bool,
    pub verify_rts: bool,
    pub dry_run: bool,
    pub execution_timeout_ms: Option[i64],
    pub command_deadline_ms: Option[i64],
    pub shard_index: u32,
    pub shard_count: u32,
}

pub struct VerifyCommand {
    pub inputs: Vec[String],
    pub solver: Option[String],
    pub timeout_ms: i64,
    pub function_filter: Option[String],
    pub require_proof: bool,
    pub emit_facts: Option[String],
    pub reconcile: bool,
}

pub struct SourceCommand {
    pub inputs: Vec[String],
    pub check_only: bool,
    pub apply: bool,
}

pub struct QueryCommand {
    pub symbol: String,
    pub workspace: Option[String],
    pub reindex: bool,
    pub update_fingerprints: bool,
}

pub struct InspectCommand {
    pub kind: InspectionKind,
    pub input: String,
    pub comparison: Option[String],
}

pub struct PackageCommand {
    pub operation: PackageOperation,
    pub root: String,
    pub packages: Vec[String],
    pub offline: bool,
    pub locked: bool,
}

pub struct ToolCommand {
    pub operation: ToolOperation,
    pub executable: Option[String],
    pub inputs: Vec[String],
    pub arguments: Vec[String],
}

pub struct DaemonCommand {
    pub operation: DaemonOperation,
    pub socket: String,
    pub idle_seconds: i64,
    pub session: Option[String],
}

pub struct SysrootCommand {
    pub operation: SysrootOperation,
    pub path: Option[String],
}

pub enum Command {
    Check(CompileCommand),
    Build(CompileCommand),
    Run(RunCommand),
    Test(TestCommand),
    Verify(VerifyCommand),
    EmitHeader(CompileCommand),
    PrintLinkArgs(CompileCommand),
    Fmt(SourceCommand),
    Lint(SourceCommand),
    Fix(SourceCommand),
    Doc(SourceCommand),
    Patch(SourceCommand),
    Holes(SourceCommand),
    Dev(RunCommand),
    Query(QueryCommand),
    Inspect(InspectCommand),
    Explain(InspectCommand),
    Diff(InspectCommand),
    ApiDiff(InspectCommand),
    Package(PackageCommand),
    Sysroot(SysrootCommand),
    Daemon(DaemonCommand),
    Lsp,
    Std(SourceCommand),
    Cache(ToolCommand),
    Tool(ToolCommand),
    Help(Option[String]),
    Version,
}

@unique
pub struct Invocation {
    pub command: Command,
    pub options: Vec[TypedOption],
    pub cwd: String,
    pub format: OutputFormat,
    pub workspace: WorkspaceId,
    pub input_revision: Option[RevisionId],
}
```

`TypedOption` holds validated domain-specific options that do not merit dedicated fields in the top-level command payload. Its key is a generated closed schema identifier. Unknown keys are rejected.

Each key definition includes its allowed commands, canonical spelling, accepted payload type, multiplicity, semantic classification and normalization function.

For example, repeated `--link-lib` preserves order. Equivalent `--target value` and `--target=value` normalize identically.

Only `RunCommand.arguments`, `TestCommand.arguments` and explicitly external `ToolCommand.arguments` retain raw child-program arguments after `--`.

No core service accepts `argv`, `DriverCommandPlan`, `command: String` or `action: String`.

## 6.4 Immutable session configuration

**File:** `compiler/kova/core/config.kova`

```kova
package kova.core

import std.collections.{Vec}

pub enum TargetLibc {
    System,
    Musl,
    Gnu,
}

pub enum TargetCrt {
    Platform,
    Static,
    SystemUcrt,
}

pub enum AllocatorMode {
    Auto,
    System,
    Mimalloc,
}

pub enum WasmBridge {
    Full,
    None,
}

pub enum PartitionMode {
    Auto,
    Fixed(u32),
}

pub struct ToolchainPaths {
    pub executable: String,
    pub source_root: String,
    pub installed_root: String,
    pub std_dir: String,
    pub runtime_dir: String,
    pub std_sysroot: String,
    pub sysroot_dir: String,
    pub backend_rsp: String,
    pub runtime_archive: String,
    pub runtime_dylib: String,
    pub wasm_runtime_dir: String,
    pub llvm_tools_dir: String,
    pub sanitizer_runtime_dir: String,
    pub static_sysroot: String,
    pub ndk: Option[String],
    pub system_include_dirs: Vec[String],
    pub system_library_dirs: Vec[String],
}

pub struct TargetConfig {
    pub triple: String,
    pub cpu: String,
    pub cpu_features: Vec[String],
    pub libc: TargetLibc,
    pub crt: TargetCrt,
    pub allocator: AllocatorMode,
    pub pointer_bits: u16,
    pub little_endian: bool,
    pub abi_digest: String,
}

pub struct SemanticConfig {
    pub coro_mode: CoroMode,
    pub require_type_openness: bool,
    pub share_generics: bool,
    pub prune_reachable: bool,
    pub std_prune: bool,
    pub cleanup_verify: bool,
    pub verify_required: bool,
    pub proof_policy_digest: String,
    pub comptime_policy_digest: String,
    pub comptime_fuel: u64,
    pub unsafe_policy_digest: String,
    pub feature_digest: String,
}

pub struct CodegenConfig {
    pub backend: BackendMode,
    pub optimization: Optimization,
    pub partition: PartitionMode,
    pub cgu_mode: String,
    pub wasm_bridge: WasmBridge,
    pub thin_lto: bool,
    pub merge_functions: bool,
    pub icf: bool,
    pub static_toolchain: bool,
    pub debug_static_runtime: bool,
    pub compact_runtime: bool,
    pub debug_symbols: bool,
    pub sanitize_mask: u32,
    pub pgo_profile: Option[String],
    pub pgo_digest: Option[String],
    pub opt_remarks: Option[String],
    pub emit_llvm_dir: Option[String],
    pub codegen_policy_digest: String,
}

pub struct CacheConfig {
    pub mode: CacheMode,
    pub local_dir: String,
    pub global_dir: String,
    pub toolchain_dir: String,
    pub cgu_enabled: bool,
    pub noop_enabled: bool,
    pub max_bytes: u64,
    pub gc_interval_seconds: u64,
    pub prune_now: bool,
}

pub struct TraceConfig {
    pub cgu_timings: bool,
    pub direct_trace: bool,
    pub llvm_ir_trace: bool,
    pub cache_trace: bool,
    pub wasm_cache_trace: bool,
    pub memory_trace: bool,
    pub debug_e0204: bool,
    pub obs_debug: bool,
    pub format: OutputFormat,
}

pub struct ExecutionConfig {
    pub query_workers: u32,
    pub cgu_workers: u32,
    pub test_workers: u32,
    pub max_queue_items: u32,
    pub max_queue_bytes: u64,
    pub deadline_ms: Option[i64],
    pub cleanup_reserve_bytes: u64,
    pub runner_enabled: bool,
    pub ct_native_enabled: bool,
    pub temporary_root: String,
    pub crash_output: Option[String],
    pub daemon_socket: Option[String],
    pub daemon_rss_limit_bytes: u64,
}

pub struct ObservationConfig {
    pub mode: ObsMode,
    pub runtime_dir: Option[String],
    pub symbol_index: Option[String],
    pub symbol_store: Option[String],
    pub test_capture_ids: Vec[String],
    pub hotpatch_symbol: Option[String],
    pub hotpatch_slot: Option[u32],
}

pub struct GovernanceConfig {
    pub base: Option[String],
    pub evidence: Option[String],
    pub acknowledgements: Vec[String],
}

@unique
pub struct CompileSessionConfig {
    pub schema_version: u32,
    pub compiler_digest: String,
    pub toolchain_digest: String,
    pub workspace: WorkspaceId,
    pub cwd: String,
    pub paths: ToolchainPaths,
    pub target: TargetConfig,
    pub semantic: SemanticConfig,
    pub codegen: CodegenConfig,
    pub cache: CacheConfig,
    pub trace: TraceConfig,
    pub execution: ExecutionConfig,
    pub observation: ObservationConfig,
    pub governance: GovernanceConfig,
    pub semantic_key: String,
    pub codegen_key: String,
}
```

The resolver constructs the complete value in one operation. After construction, the value is passed only by immutable borrow or explicit ownership transfer.

No `populated`, `from_daemon`, `resolve_if_empty`, default-configuration fallback or environment callback remains.

### Configuration precedence

Highest precedence first:

1. Explicit typed invocation option.
2. Explicit workspace or manifest field.
3. Captured allowed environment entry.
4. Host policy default.
5. Target-independent compiler default.

A host policy may impose resource ceilings or reject a forbidden capability. It cannot silently change a requested semantic option.

Resolve `cpu=native` into an actual target CPU feature description before fingerprinting. Reject persistent cache publication when its effective feature identity is unavailable.

### Existing environment-setting categories

| Existing configuration | Destination |
|---|---|
| `session_config.kova:12–26` | `ToolchainPaths`, `TargetConfig` |
| `session_config.kova:28–42` | `CodegenConfig`, `ExecutionConfig` |
| `session_config.kova:44–53` | `TraceConfig` |
| `session_config.kova:55–69` | `CacheConfig`, `SemanticConfig`, `ExecutionConfig` |
| `session_config.kova:71–82` | `CacheConfig`, `ExecutionConfig` |
| `session_config.kova:84–95` | `ObservationConfig`, `GovernanceConfig` |
| Bootstrap-only flags | Build-system inputs, excluded from ordinary request configuration |
| Tool update version | Typed `PackageCommand` option |
| Obsolete KIR and legacy compatibility switches | Deleted |

## 6.5 Environment elimination

The current implementation has several distinct ambient-state mechanisms.

| Existing anchor | Replacement |
|---|---|
| `driver_environment.kova:13–24,53–67` | Startup snapshot and validated RPC environment input |
| `session_config.kova:190–201` | Delete process fallback |
| `compile_session.kova:53–73,125–168` | Single resolver |
| `daemon_worker.kova:80–81` | Delete process argv mutation |
| `kova_s1_driver.kova:279–280` | Delete environment mutation |
| `kova_query_build.kova:4403–4416` | Explicit effective optimization remarks |
| `kova_query_build.kova:5773,5915,6196–6198` | Immutable cache, LTO and temporary-directory settings |
| `kova_query_scan.kova:1737–1752,1854` | Explicit source/search-root settings |
| `kova_query_graph.kova:254–255,422` | Injected SDK roots |
| `kova_hir_resolve.kova:31,320,2323,4214` | Immutable semantic and trace policy |
| `kova_query_model.kova:998` | `SemanticConfig.cleanup_verify` |
| `driver_msvc_discovery.kova:542–545` | Child-only `LIB` and `INCLUDE` environment |
| `driver_daemon_query.kova:293–308` | Host policy and memory-domain configuration |
| `driver_lsp.kova:1414` | Explicit replay input |
| `llvm_lower_link.kova:429–430` | Explicit supervisor execution policy |

Environment variables are read only during platform bootstrap or decoded from the request's bounded environment snapshot.

```kova
pub struct EnvironmentEntry {
    pub name: String,
    pub value: String,
}

@unique
pub struct EnvironmentSnapshot {
    pub entries: Vec[EnvironmentEntry],
}

impl EnvironmentSnapshot {
    pub fn lookup(self, name: String) -> Option[String]
}
```

Environment input is sorted, duplicate-free, case-normalized according to the target host, and filtered against the shared option schema.

The daemon must never inherit an omitted semantic option from its own startup environment. Its startup snapshot supplies service policy and machine capabilities. Request options originate from the request.

### Fingerprint partitions

```text
SemanticKey
    compiler identity
    normalized source and dependency identity
    target ABI
    semantic options
    effect and ownership policy
    comptime policy and read sets
    proof environment
    applicable defines and features

CodegenKey
    SemanticKey
    effective backend
    actual CPU features
    optimization
    ABI and runtime identity
    sanitizers
    PGO and LTO inputs
    semantic CGU partition policy
    link inputs

ExecutionPolicy
    worker counts
    deadlines
    queue depth
    admission grants
    scheduling priority
    cache placement
    tracing
    daemon transport
```

`ExecutionPolicy` is excluded from semantic and codegen fingerprints.

The existing resource-invariance precedent is `compiler/arg_governor/g00_baseline_contract.kova:132–148`.

---

# 7. Host capabilities and lifecycle

## 7.1 Capability interfaces

Platform implementations reside in L9. Lower packages receive only the narrow contracts they need.

**File:** `compiler/kova/resource/capabilities.kova`

```kova
package kova.resource

import std.collections.{Vec}
import std.time.{Deadline}

pub enum HostError {
    InvalidConfiguration,
    InvalidPath,
    Unsupported,
    PermissionDenied,
    NotFound,
    OutOfMemory,
    Io(i64),
    InvalidHandle,
    Shutdown,
    Internal(u32),
}

pub struct FileStamp {
    pub identity_hi: u64,
    pub identity_lo: u64,
    pub size: u64,
    pub modified_ns: i64,
    pub changed_ns: i64,
}

pub struct PlatformContext {
    pub handle: i64,
    pub generation: u64,
}

pub struct ClockCapabilities {
    pub context: PlatformContext,
    pub monotonic_ns: @no_suspend fn(PlatformContext) -> i64,
    pub wall_ns: @no_suspend fn(PlatformContext) -> i64,
}

pub struct FileCapabilities {
    pub context: PlatformContext,
    pub canonical: fn(PlatformContext, String) -> Result[String, HostError],
    pub stat: fn(PlatformContext, String) -> Result[FileStamp, HostError],
    pub read: fn(PlatformContext, String, i64) -> Result[Vec[u8], HostError],
    pub write_atomic: fn(PlatformContext, String, []u8) -> Result[void, HostError],
    pub rename: fn(PlatformContext, String, String) -> Result[void, HostError],
    pub remove: fn(PlatformContext, String) -> Result[void, HostError],
    pub list: fn(PlatformContext, String) -> Result[Vec[String], HostError],
}

pub struct OutputCapabilities {
    pub context: PlatformContext,
    pub write_stdout: fn(PlatformContext, []u8) -> Result[void, HostError],
    pub write_stderr: fn(PlatformContext, []u8) -> Result[void, HostError],
    pub flush: fn(PlatformContext) -> Result[void, HostError],
}

pub struct ResourceSample {
    pub cpu_milli: i64,
    pub memory_bytes: i64,
    pub rss_bytes: i64,
    pub available_memory_bytes: i64,
    pub sampled_ns: i64,
}

pub struct ResourceCapabilities {
    pub context: PlatformContext,
    pub sample: fn(PlatformContext) -> Result[ResourceSample, HostError],
    pub try_test_lock: fn(PlatformContext, String, u32) -> Result[Option[i64], HostError],
    pub unlock_test: @no_suspend fn(PlatformContext, i64) -> void,
}

pub struct WakePort {
    pub context: PlatformContext,
    pub signal: @no_suspend fn(PlatformContext, u64) -> void,
    pub wait: fn(PlatformContext, Deadline) -> Result[u64, HostError],
}
```

`PlatformContext` is a non-owning, generation-checked capability. Its backing storage belongs to the host. A handle cannot resolve against another host's registry.

The `WakePort` implementation is a proposed platform API. It uses a monotonic notification sequence and a level-triggered wake mechanism. It cannot lose a wake occurring between the coordinator's final state check and sleep.

The platform process and native batch capabilities are specified in §§10–11.

## 7.2 `HostCapabilities`

**File:** `compiler/kova/compiler/capabilities.kova`

```kova
package kova.compiler

import std.collections.{Vec}
import kova.resource.{
    ClockCapabilities,
    FileCapabilities,
    OutputCapabilities,
    ResourceCapabilities,
    ProcessCapabilities,
    NativeCapabilities,
    WakePort,
}

pub struct HostLimits {
    pub max_requests: u32,
    pub max_workers: u32,
    pub max_external_processes: u32,
    pub max_queue_items: u32,
    pub max_queue_bytes: u64,
    pub root_soft_bytes: u64,
    pub root_hard_bytes: u64,
    pub max_snapshot_bytes: u64,
    pub cleanup_bytes_per_request: u64,
    pub cleanup_records_per_request: u32,
    pub cleanup_grace_ms: i64,
    pub termination_grace_ms: i64,
}

pub struct HostIdentity {
    pub incarnation: u64,
    pub compiler_digest: String,
    pub compiler_version: String,
    pub target_triple: String,
    pub executable: String,
}

@unique
pub struct HostCapabilities {
    pub identity: HostIdentity,
    pub limits: HostLimits,
    pub clock: ClockCapabilities,
    pub files: FileCapabilities,
    pub output: OutputCapabilities,
    pub resources: ResourceCapabilities,
    pub processes: ProcessCapabilities,
    pub natives: NativeCapabilities,
    pub wake: WakePort,
    pub startup_environment: EnvironmentSnapshot,
    pub allowed_environment: Vec[String],
    pub trusted_tool_roots: Vec[String],
    pub allow_ct_native: bool,
    pub allow_runner: bool,
}
```

The composition root constructs production capabilities. Tests inject deterministic fake clocks, filesystems, resource samples, process handles and native executors.

`HostCapabilities` does not expose a general-purpose process-global `getenv` callback.

## 7.3 `CompilerHost`

**File:** `compiler/kova/compiler/host.kova`

```kova
package kova.compiler

import std.collections.{Vec}
import std.mem.ledger.{MemLedger}
import std.task.{TaskMgr, DrainErr}
import std.time.{Deadline}

pub enum HostInitError {
    Configuration(HostError),
    Memory(LedgerErr),
    MissingProvider(u16),
    DuplicateProvider(u16),
    InvalidTopology,
    GovernorUnavailable,
    WorkerUnavailable,
    Platform(HostError),
}

pub enum ShutdownError {
    StillDraining(u32),
    PendingProcesses(u32),
    PendingLeases(u32),
    PendingSlots(u32),
    LedgerNotEmpty(i64),
    Manager(DrainErr),
    InvalidState,
}

pub enum ShutdownProgress {
    Pending,
    Complete,
}

@unique
pub struct MemoryDomains {
    pub root: MemLedger,
    pub control: MemLedger,
    pub intern: MemLedger,
    pub artifacts: MemLedger,
    pub execution: MemLedger,
    pub workers: MemLedger,
}

@unique
pub struct CompilerHost {
    state: ModuleState,
    identity: HostIdentity,
    caps: HostCapabilities,
    domains: MemoryDomains,
    orchestration: TaskMgr,
    supervision: TaskMgr,
    providers: ProviderRegistry,
    workspaces: WorkspaceRegistry,
    artifacts: ArtifactStore,
    governor: ResourceGovernor,
    workers: WorkerPool,
    processes: ProcessSupervisor,
    requests: RequestRegistry,
    flights: FlightRegistry,
    drains: DrainRegistry,
    next_request: u64,
    next_operation: u64,
    accepting: bool,
    managers_destroyed: bool,
}
```

`ProviderRegistry`, `WorkspaceRegistry`, `ArtifactStore` and the domain-specific query result types are interfaces owned by the corresponding SDD workstreams. SDD-01 specifies their ownership and lifecycle requirements below.

### Host methods

```kova
impl CompilerHost {
    pub fn create(
        move capabilities: HostCapabilities
    ) -> Result[CompilerHost, HostInitError]

    pub fn submit(
        mut self,
        move invocation: Invocation,
        move environment: EnvironmentSnapshot
    ) -> Result[RequestId, RequestError]

    pub fn cancel(
        mut self,
        id: RequestId,
        reason: CancelReason
    ) -> CancelOutcome

    pub fn drive(
        mut self,
        limit: Deadline
    ) -> Result[HostProgress, HostError]

    pub fn take_result(
        mut self,
        id: RequestId
    ) -> Result[Option[RequestResult], RequestError]

    pub fn begin_quiesce(mut self) -> void

    pub fn drain_until(
        mut self,
        limit: Deadline
    ) -> Result[ShutdownProgress, ShutdownError]

    pub fn teardown(
        mut self
    ) -> Result[void, ShutdownError]
}

pub struct HostProgress {
    pub admitted: u32,
    pub completed: u32,
    pub cancelled: u32,
    pub draining: u32,
    pub retired_slots: u32,
}
```

`CompilerHost` has exactly one coordinator mutation authority. Concurrent callers enter through a bounded inbound mailbox. They cannot obtain a mutable host reference.

The public API returns `RequestId`, never a movable live `RequestScope`.

A one-shot CLI constructs a host, submits one invocation, drives it to completion, obtains an independently owned output, and tears down the host.

The daemon and LSP retain the host while accepting multiple invocations.

### Drop contract

```kova
impl Drop for CompilerHost {
    fn drop(move self) -> void {
        assert(self.state == ModuleState.Teardown)
        assert(self.managers_destroyed)
        assert(self.domains.root.used_bytes() == 0)
    }
}
```

The implementation must retain normal ownership cleanup for all contained unique fields when implementing this destructor. The assertions express the preconditions for final destruction.

A live host must never be allowed to fall out of its owner loop. `Drop` is the final invariant checker. Asynchronous shutdown is driven explicitly before destruction.

### Standard-library qualification

The pinned `TaskMgr.isolated()` asserts on creation failure at `std/task/task.kova:404–407`, and `TaskScope.new()` asserts at lines 603–606.

For recoverable host initialization and request admission, introduce these fallible standard-library constructors:

```kova
impl TaskMgr {
    pub fn try_isolated(
        workers: i64,
        max_tasks: i64
    ) -> Result[TaskMgr, SpawnErr]
}

impl TaskScope {
    pub fn try_new(
        mgr: TaskMgr,
        limit: Deadline
    ) -> Result[TaskScope, SpawnErr]
}
```

These are new APIs required by this design. They are absent in the pinned source.

## 7.4 Module lifecycle

```text
Init ────────► Ready ────────► Quiesce ────────► Teardown
  │                                ▲
  └──── partial initialization ────┘
```

| State | Allowed actions | Forbidden actions |
|---|---|---|
| Init | Allocate domains, initialize services, register providers | Admit user requests |
| Ready | Admit, execute, publish, evict, maintain | Mutate provider registration |
| Quiesce | Cancel, finish accepted commits, drain, reclaim | New user admission |
| Teardown | Release final owners and validate accounting | Spawn, publish or reopen |

### Initialization order

1. Validate host identity, limits and injected capabilities.
2. Create the root ledger and five child domains.
3. Allocate bounded request, worker, process and completion registries.
4. Initialize governor ledgers and cleanup reserves.
5. Create orchestration and supervision managers.
6. Initialize immutable artifact storage and workspace registries.
7. Initialize worker slots.
8. Register query, semantic, proof, PIR and backend providers.
9. Validate complete provider coverage.
10. Seal the registry.
11. Transition atomically to `Ready`.

Failure unwinds already initialized components in reverse order. The partially initialized host is never published.

### Quiescence order

1. Close service admission.
2. Reject new request submissions.
3. Stop periodic maintenance admission.
4. Cancel queued and running requests according to shutdown policy.
5. Preserve operations already linearized as committed.
6. Drain shared flights.
7. Resolve outstanding task permits.
8. Join request scopes.
9. Establish external quiescence.
10. Release request-owned pins, outputs and accounting.
11. Retire reusable worker slots.
12. Close snapshot publication.
13. Wait for outstanding snapshot and artifact leases.
14. Release workspace and artifact owners.
15. Close task managers.
16. Observe terminal cleanup results.
17. Destroy task managers from their external owner.
18. Flush worker quotas and release memory domains.

### Teardown gate

```text
active_requests                == 0
pending_requests               == 0
active_flights                 == 0
active_native_batches          == 0
external_operations            == 0
outstanding_task_permits       == 0
live_snapshot_leases           == 0
live_artifact_leases           == 0
reserved_worker_slots          == 0
running_worker_slots           == 0
draining_worker_slots          == 0
governor_outstanding           == 0
governor_retired_outstanding   == 0
T0.used_bytes()                == 0
T1.used_bytes()                == 0
T2.used_bytes()                == 0
T3.used_bytes()                == 0
T4.used_bytes()                == 0
root.used_bytes()              == 0
```

A timeout returns `ShutdownProgress.Pending`. The owner retains the host.

The pinned distinction between cleanup timeout and retirement is explicit at `std/task/task.kova:509–554`.

---

# 8. RequestScope and ProgressBudget

## 8.1 Request-owned state

**File:** `compiler/kova/compiler/request.kova`

```kova
package kova.compiler

import std.collections.{Vec}
import std.mem.{FrozenIsland}
import std.mem.frozen_version_slot.{FrozenLease, VersionSlotErr}
import std.mem.ledger.{MemLedger, LedgerErr}
import std.task.{TaskScope, SpawnErr}
import std.time.{Deadline}

pub enum RequestState {
    Received,
    Admitted,
    Pinned,
    Running,
    Committing,
    Cancelling,
    Draining,
    Finished,
}

pub enum CancelReason {
    ClientRequest,
    ClientDisconnected,
    DeadlineExceeded,
    Superseded(RevisionId),
    ParentCancelled,
    HostQuiescing,
    ResourcePressure,
    WorkerFailure(SlotKey),
    ExternalFailure(ProcessKey),
    InternalFailure(u32),
}

pub enum CancelOutcome {
    Accepted,
    AlreadyRequested,
    TooLate,
    UnknownRequest,
}

pub enum AdmissionError {
    HostClosed,
    InvalidProfile,
    InvalidDeadline,
    DeadlineExpired,
    CpuUnavailable(i64),
    WorkerUnavailable(u32),
    MemoryUnavailable(i64),
    Ledger(LedgerErr),
    QueueItemsExhausted,
    QueueBytesExhausted,
    CleanupReserveExhausted,
    TimerUnavailable,
    GroupBusy(i64),
    SharedSlotUnavailable,
    SharedSlotIo(HostError),
    ProfileTooLarge,
    ParentOverlapDeadlock,
    StaleGovernorEpoch,
    TaskScopeUnavailable(SpawnErr),
    AccountingUnavailable,
    ArithmeticOverflow,
    Cancelled(CancelReason),
}

pub enum RequestError {
    InvalidInvocation(u32),
    Configuration(HostError),
    Admission(AdmissionError),
    Snapshot(VersionSlotErr),
    StaleRevision(RevisionId),
    Query(QueryError),
    Spawn(SpawnErr),
    Worker(WorkerError),
    External(ProcessError),
    Publication(PublicationError),
    Cancelled(CancelReason),
    CleanupFailed(u32),
    InvalidTransition,
    InternalInvariant(u32),
}

pub enum CompletionKind {
    Success,
    CompilationFailure,
    Cancelled,
    InfrastructureFailure,
}

@unique
pub struct RequestResult {
    pub id: RequestId,
    pub kind: CompletionKind,
    pub exit_code: i64,
    pub revision: Option[RevisionId],
    pub diagnostics: Vec[DiagnosticFact],
    pub artifacts: Vec[ArtifactId],
    pub error: Option[RequestError],
}
```

A source compilation producing valid compiler diagnostics is a completed compiler operation with `CompilationFailure`. It is distinct from scheduler failure and cancellation.

### Snapshot representation

```kova
pub struct Snapshot {
    pub workspace: WorkspaceId,
    pub revision: RevisionId,
    pub source_table: u64,
    pub package_graph: u64,
    pub intern_generation: u64,
    pub sysroot_generation: u64,
    pub semantic_digest: String,
}

@unique
pub struct SnapshotLease {
    pub revision: RevisionId,
    pub lease: FrozenLease[FrozenIsland[Snapshot]],
}
```

`Snapshot` is an island-compatible immutable root. Its strings and referenced tables must be island-backed or independently owned through explicitly retained host records.

The lifetime requirement follows `std/mem/mem.kova:348–354,497–501`. Island destruction does not invoke a root destructor.

### Cancellation identity

```kova
pub struct CancellationToken {
    pub request: RequestId,
    pub generation: u64,
    pub cell: i64,
}

pub enum StopState {
    Active,
    CancelRequested,
    ChildStopped,
    ExternalQuiesced,
    OwnershipReclaimed,
    StorageReusable,
}
```

`cell` refers to a preallocated host-owned cancellation cell. The cell has:

```text
atomic requested             u64
atomic reason_code           u64
atomic reason_payload        u64
atomic generation            u64
atomic borrower_count        u64
```

Cancellation publishes the reason before release-publishing `requested`. Readers acquire-load `requested` before inspecting the reason.

Only the coordinator claims the first cancellation reason. Later callers receive `AlreadyRequested` and may contribute secondary telemetry.

### RequestScope layout

```kova
@unique
pub struct RequestScope {
    id: RequestId,
    parent: Option[RequestId],
    workspace: WorkspaceId,
    state: RequestState,
    stop: StopState,

    invocation: Invocation,
    config: CompileSessionConfig,

    received_ns: i64,
    admitted_ns: Option[i64],
    started_ns: Option[i64],
    committed_ns: Option[i64],
    finished_ns: Option[i64],

    token: CancellationToken,
    cancel_reason: Option[CancelReason],
    terminal_error: Option[RequestError],

    budget: Option[ProgressBudget],
    snapshot: Option[SnapshotLease],
    children: Option[TaskScope],

    native_batches: Vec[BatchKey],
    external_operations: Vec[ProcessKey],
    worker_slots: Vec[SlotKey],

    pending_permits: u32,
    pending_children: u32,
    pending_native: u32,
    pending_external: u32,

    transaction: PublicationTransaction,
    diagnostics: DiagnosticSink,
    result: Option[RequestResult],

    commit_linearized: bool,
    response_emitted: bool,
    cleanup_complete: bool,
}
```

### Lifecycle interface

```kova
impl RequestScope {
    pub fn receive(
        id: RequestId,
        parent: Option[RequestId],
        move invocation: Invocation,
        move config: CompileSessionConfig,
        token: CancellationToken,
        now_ns: i64
    ) -> RequestScope

    pub fn admit(
        mut self,
        mut governor: ResourceGovernor,
        domains: MemoryDomains,
        manager: TaskMgr
    ) -> Result[void, AdmissionError]

    pub fn pin(
        mut self,
        workspace: WorkspaceState
    ) -> Result[void, RequestError]

    pub fn start(
        mut self,
        now_ns: i64
    ) -> Result[void, RequestError]

    pub fn request_cancel(
        mut self,
        reason: CancelReason
    ) -> CancelOutcome

    pub fn prepare_commit(
        mut self
    ) -> Result[void, RequestError]

    pub fn commit(
        mut self,
        mut publisher: PublicationCoordinator
    ) -> Result[void, RequestError]

    pub fn drive_drain(
        mut self,
        mut services: DrainServices
    ) -> Result[DrainProgress, RequestError]

    pub fn finish(
        mut self,
        now_ns: i64
    ) -> Result[void, RequestError]

    pub fn take_result(
        mut self
    ) -> Result[RequestResult, RequestError]
}

impl Drop for RequestScope {
    fn drop(move self) -> void {
        assert(self.state == RequestState.Finished)
        assert(self.cleanup_complete)
        assert(self.pending_permits == 0)
        assert(self.pending_children == 0)
        assert(self.pending_native == 0)
        assert(self.pending_external == 0)
    }
}
```

A request is created directly inside a pre-reserved host registry location. Early returns record a terminal outcome and transfer control to the drain driver. Arbitrary removal of live registry records is forbidden.

The implementation must use consuming extraction for unique `Option` fields during cleanup. It must never manually invoke `.drop()` on a borrowed unique field.

## 8.2 ProgressBudget layout

**File:** `compiler/kova/resource/budget.kova`

```kova
package kova.resource

import std.mem.ledger.{MemLedger}
import std.task.combined_budget.{CombinedBudget, CombinedLease}
import std.task.debt_ticket.{DebtLedger, UnitV1}
import std.time.{Deadline}

pub enum Lane {
    Interactive,
    Diagnostics,
    Build,
    Verify,
    Test,
    Maintenance,
}

pub struct BudgetSpec {
    pub lane: Lane,
    pub cpu_milli: i64,
    pub workers: u32,
    pub memory_bytes: i64,
    pub fixed_bytes: i64,
    pub queue_items: u32,
    pub queue_bytes: u64,
    pub cleanup_bytes: i64,
    pub cleanup_records: u32,
    pub absolute_deadline_ns: i64,
    pub group_id: i64,
    pub external_memory_bytes: i64,
}

pub struct LedgerDimensionIds {
    pub cpu: u64,
    pub workers: u64,
    pub memory: u64,
    pub timer: u64,
    pub queue_items: u64,
    pub queue_bytes: u64,
    pub cleanup_bytes: u64,
    pub cleanup_records: u64,
}

pub struct TimerKey {
    pub index: u32,
    pub generation: u64,
}

pub struct QueueGrant {
    pub index: u32,
    pub generation: u64,
    pub items: u32,
    pub bytes: u64,
}

pub struct CleanupGrant {
    pub index: u32,
    pub generation: u64,
    pub bytes: i64,
    pub records: u32,
}

pub enum GrantState {
    Provisional,
    Active,
    Parking,
    Parked,
    Draining,
    Quarantined,
    Released,
}

@unique
pub struct ProgressBudget {
    pub request: RequestId,
    pub profile_id: i64,
    pub broker_epoch: i64,
    pub grant_revision: i64,
    pub state: GrantState,

    pub cpu_milli: i64,
    pub workers: u32,
    pub memory_limit: i64,
    pub fixed_charge: i64,
    pub external_memory: i64,

    pub execution: MemLedger,
    pub deadline: Deadline,
    pub timer: Option[TimerKey],
    pub queue: QueueGrant,
    pub cleanup: CleanupGrant,

    pub group_id: i64,
    pub shared_test_lock: Option[i64],

    pub combined: CombinedLease,
    pub dimensions: LedgerDimensionIds,
}
```

The five admission dimensions have multiple physical accounting counters where required.

| Dimension | Physical accounting |
|---|---|
| CPU/worker | CPU milliunits and worker permits |
| Memory | Governor tree memory, execution-domain reservation and actual `MemLedger` charges |
| Deadline | Monotonic deadline and timer record |
| Queue | Item count and byte capacity |
| Cleanup reserve | Dedicated bytes and completion records |

Cleanup capacity is unavailable to ordinary execution.

## 8.3 Governor structure

```kova
@unique
pub struct AdmissionLedgers {
    pub cpu: DebtLedger,
    pub workers: DebtLedger,
    pub memory: DebtLedger,
    pub timer: DebtLedger,
    pub queue_items: DebtLedger,
    pub queue_bytes: DebtLedger,
    pub cleanup_bytes: DebtLedger,
    pub cleanup_records: DebtLedger,
}

@unique
pub struct ResourceGovernor {
    pub state: ModuleState,
    pub epoch: i64,
    pub revision: i64,
    pub figures: SixFigureLedger,
    pub ledgers: AdmissionLedgers,
    pub groups: Vec[GroupOwnership],
    pub pending: Vec[AdmissionWaiter],
    pub timers: TimerRegistry,
    pub cleanup_pool: CleanupPool,
    pub queue_pool: QueuePool,
    pub worker_limit: u32,
}

pub struct GroupOwnership {
    pub group: i64,
    pub owner: RequestId,
    pub generation: u64,
}

pub struct AdmissionWaiter {
    pub request: RequestId,
    pub lane: Lane,
    pub arrival_ns: i64,
    pub deadline_ns: i64,
    pub priority: u16,
    pub sequence: u64,
    pub wake_generation: u64,
}
```

Normalize governor resource IDs into a strictly ordered namespace.

| ID | Resource |
|---:|---|
| 1 | CPU milliunits |
| 2 | Native worker permits |
| 3 | Execution memory bytes |
| 4 | Timer records |
| 5 | Queue items |
| 6 | Queue bytes |
| 7 | Cleanup bytes |
| 8 | Cleanup records |

Additional per-lane ledgers use `100 + lane_index * 16 + resource_id`.

A single resource ID cannot occur twice in a reservation plan.

`DebtLedger.new()` requires valid capacity, hard limit, reserve and target relationships at `std/task/debt_ticket.kova:191–203`. All ledger constructors must satisfy those relationships before initialization.

## 8.4 Atomic admission algorithm

The pinned `CombinedBudget` provides atomic acquisition across multiple `DebtLedger` instances:

- `std/task/combined_budget.kova:44–61` sorts dimensions and rejects aliases and zero amounts.
- Lines 63–82 hold all debt guards through preflight and issuance.
- Lines 85–108 support dimension settlement and reverse-order release.
- Lines 118–120 retire remaining debt when a lease is dropped.

It does not directly reserve `MemLedger` capacity, OS file locks or deadline records. SDD-01 therefore introduces one host-owned admission transaction.

### Transaction ownership

All admissions, governor target changes, group ownership changes and grant releases are serialized by the host admission coordinator.

The coordinator may prepare allocation-backed structures outside its critical section. The commit phase contains no suspending I/O.

No execution object becomes visible before the final admission commit.

```kova
@unique
struct AdmissionTransaction {
    request: RequestId,
    spec: BudgetSpec,
    expected_epoch: i64,
    expected_revision: i64,

    combined: Option[CombinedLease],
    execution: Option[MemLedger],
    fixed_charge: i64,

    timer: Option[TimerKey],
    queue: Option[QueueGrant],
    cleanup: Option[CleanupGrant],
    group_reserved: bool,
    lock: Option[i64],
    scope: Option[TaskScope],

    committed: bool,
}
```

### Phase A — Validate

Reject the request before accessing shared state when:

```text
cpu_milli <= 0
workers == 0
workers > host.max_workers
memory_bytes <= 0
fixed_bytes < 0
fixed_bytes > memory_bytes
queue_items == 0
queue_bytes == 0
cleanup_bytes <= 0
cleanup_records == 0
absolute_deadline_ns < 0
any required arithmetic overflows
```

`absolute_deadline_ns == 0` means no explicit deadline, consistent with `Deadline.none()` at `std/time/time.kova:79–86`.

For a bounded request:

```text
effective_deadline =
    minimum_nonzero(
        invocation_deadline,
        parent_deadline,
        host_policy_deadline
    )
```

At every admission check:

```text
now_ns >= effective_deadline_ns → DeadlineExpired
```

All conversions from milliseconds to nanoseconds use checked multiplication.

### Phase B — Select a whole profile

Use existing ARG concepts from:

- `compiler/arg_governor/g00_baseline_contract.kova:44–85,122–148`
- `compiler/arg_governor/g04_whole_profile_ledger.kova:58–145`
- `compiler/arg_governor/g07_compiler_pipeline_adapter.kova:38–75`

For each candidate profile:

```text
free_cpu =
    max(0,
        desired_cpu
        - committed_cpu
        - draining_cpu
        - quarantined_cpu
        - observed_overrun_debt_cpu)

free_memory =
    max(0,
        desired_memory
        - committed_memory
        - draining_memory
        - quarantined_memory)
```

Evaluate `g04_try_admit_whole_profile` using checked arithmetic and the current held-group set.

Eligibility requires:

```text
profile.cpu_milli <= free_cpu
profile.mem_peak_bytes <= free_memory
requested_group is free
requested_workers <= available_workers
```

`g07_workers_from_grant_cpu_milli()` determines the maximum runnable logical workers.

A smaller profile may be selected only when the caller supplied a separately valid fallback profile. Individual dimensions are never truncated independently.

### Phase C — Prepare non-visible resources

Before acquiring a combined lease:

1. Allocate a bounded request registry record.
2. Create a T3 child `MemLedger` with a hard limit equal to `memory_bytes`.
3. Prepare the timer descriptor.
4. Prepare queue storage and cleanup records from preallocated pools.
5. Prepare a fallible request `TaskScope`.
6. For test admission, perform one nonblocking attempt to acquire the external shared slot.

The prepared timer and queue descriptors remain invisible. A prepared scope contains no children.

If an external test lock is acquired and local admission fails, release it immediately. No waiter may sleep while owning a partially admitted profile.

### Phase D — Reserve the five dimensions

Build the combined plan.

```kova
fn build_plan(
    ledgers: AdmissionLedgers,
    spec: BudgetSpec
) -> Result[CombinedBudget, AdmissionError] {
    let mut plan = CombinedBudget.new()

    if !plan.add(ledgers.cpu, builtin.to[u64](spec.cpu_milli)) {
        return Err(AdmissionError.InvalidProfile)
    }

    if !plan.add(ledgers.workers, builtin.to[u64](spec.workers)) {
        return Err(AdmissionError.InvalidProfile)
    }

    if !plan.add(ledgers.memory, builtin.to[u64](spec.memory_bytes)) {
        return Err(AdmissionError.InvalidProfile)
    }

    if spec.absolute_deadline_ns != 0 {
        if !plan.add(ledgers.timer, 1) {
            return Err(AdmissionError.InvalidProfile)
        }
    }

    if !plan.add(ledgers.queue_items, builtin.to[u64](spec.queue_items)) {
        return Err(AdmissionError.InvalidProfile)
    }

    if !plan.add(ledgers.queue_bytes, spec.queue_bytes) {
        return Err(AdmissionError.InvalidProfile)
    }

    if !plan.add(ledgers.cleanup_bytes, builtin.to[u64](spec.cleanup_bytes)) {
        return Err(AdmissionError.InvalidProfile)
    }

    if !plan.add(
        ledgers.cleanup_records,
        builtin.to[u64](spec.cleanup_records)
    ) {
        return Err(AdmissionError.InvalidProfile)
    }

    return Ok(move plan)
}
```

The complete plan includes corresponding per-lane dimensions when that lane has a reserved capacity.

For end-to-end recoverable allocation failure, add a fallible capacity constructor for `CombinedBudget`, or construct its backing storage from a preallocated plan pool. The current `add()` uses `Vec.push()` at `std/task/combined_budget.kova:53`.

Reserve:

```kova
let Some(lease) = plan.try_reserve() else {
    return Err(AdmissionError.AccountingUnavailable)
}
```

The coordinator takes a precise capacity snapshot before this call to classify known shortages. A failed `try_reserve()` after successful capacity checks remains an accounting or allocation failure.

After successful combined acquisition:

1. Charge `fixed_bytes` to the request's T3 child ledger.
2. Reserve the timer record when applicable.
3. Reserve queue storage.
4. Reserve cleanup storage.
5. Install provisional group ownership.
6. Revalidate governor epoch, deadline, cancellation and host admission state.
7. Commit the governor figures and request registry record in one coordinator transition.

### Memory accounting invariant

The memory `DebtLedger` reserves the admitted execution envelope. `MemLedger` measures actual backing consumption.

```text
sum(active execution memory envelopes)
    <= T3 hard limit

request.execution.used_bytes()
    <= request.memory_limit

T3.used_bytes()
    <= sum(live execution envelopes)
```

The T3 domain is used exclusively by admitted execution.

Do not precharge the complete request memory envelope into a `MemLedger` and then allocate automatically ledger-charged arenas against the same envelope. That would count the same physical capacity twice.

`fixed_charge` covers backing that bypasses automatic ledger accounting, including explicitly allocated control buffers. Ledger-aware `ScopeArena` construction charges its actual backing separately.

The implementation uses existing:

- `MemLedger.child()` at `std/mem/ledger.kova:768`.
- `try_charge()` at lines 884–899.
- `uncharge()` at lines 901–907.
- `with_scope()` at lines 1005–1013.
- `used_bytes()` at line 1050.

T3 request ledgers have no reentrant admission callback registered as a reclaim hook.

### Phase E — Linearization

The successful transition is:

```text
AdmissionTransaction.Provisional
    → install complete ProgressBudget
    → transfer TaskScope
    → install active governor grant
    → request.state = Admitted
```

`Admitted` is the linearization point.

No task, worker, queue consumer or snapshot publisher may observe a provisional grant.

## 8.5 Reverse-order rollback

Rollback runs on every failure before the admission linearization point.

| Reverse step | Operation |
|---:|---|
| 1 | Remove provisional group ownership. |
| 2 | Return cleanup records and bytes. |
| 3 | Return queue descriptor and capacity. |
| 4 | Disarm and return timer descriptor. |
| 5 | Uncharge actual fixed backing from the request ledger. |
| 6 | Consume `CombinedLease.release()` to settle all issued debt in reverse order. |
| 7 | Release any shared external test-slot lock. |
| 8 | Close and join the empty prepared `TaskScope`. |
| 9 | Destroy unused prepared descriptors and buffers. |
| 10 | Verify request `MemLedger.used_bytes() == 0` and release the ledger owner. |
| 11 | Return the provisional request registry location. |

A transaction tracks each acquisition explicitly. A step executes only if the corresponding resource is present.

The original admission error remains the primary error. A rollback failure additionally marks the governor unhealthy and closes affected admission authority.

`CombinedLease.release()` is required on ordinary rollback and completion. Dropping the lease relies on retirement/reconciliation, which is an emergency cleanup mechanism.

## 8.6 Waiting admission

`Received` requests reside in a bounded ingress mailbox. This mailbox has independent host control capacity allocated at initialization.

A request awaiting admission owns:

- Request identity.
- Immutable invocation input.
- Deadline.
- Cancellation registration.
- Mailbox storage.

It owns no CPU grant, worker slot, execution ledger grant, group lock, transaction output or pinned workspace revision.

Wake conditions are:

```text
grant released
worker slot freed
queue capacity returned
governor target increased
group released
shared test slot available
request cancelled
deadline reached
host quiescing
```

The admission coordinator uses the existing fairness policy concepts from `g04_whole_profile_ledger.kova:151–197`. Equal-priority waiters are ordered by arrival sequence.

No admission waiter performs periodic busy polling.

---

# 9. Request state machine

## 9.1 Normative transitions

```text
Received
   │
   ├── rejected ───────────────────────────────┐
   │                                           │
   ▼                                           │
Admitted ───── pin failure ─────┐              │
   │                            │              │
   ▼                            ▼              │
Pinned ───────────────────► Cancelling         │
   │                            │              │
   ▼                            │              │
Running ────────────────────────┤              │
   │                            │              │
   ▼                            │              │
Committing ── precommit abort ──┘              │
   │                            │              │
   └──────────────┬─────────────┘              │
                  ▼                            │
               Draining ◄──────────────────────┘
                  │
                  ▼
               Finished
```

| From | Event | Guard and action | To |
|---|---|---|---|
| Received | Admission succeeds | Complete five-dimensional grant installed | Admitted |
| Received | Admission rejected | No acquired resources remain, record terminal error | Draining |
| Received | Cancelled while queued | Remove ingress registration | Cancelling |
| Admitted | Pin succeeds | Lease revision matches requested revision | Pinned |
| Admitted | Pin fails | Record error, cancel empty scope | Cancelling |
| Pinned | Execution starts | Snapshot and budget valid | Running |
| Pinned | Superseded | Stop new work before dispatch | Cancelling |
| Running | All results prepared | No unresolved dependencies or outstanding computation | Committing |
| Running | Cancellation or failure | Seal child admission and signal children | Cancelling |
| Committing | Validation succeeds | Atomically install result manifest | Draining |
| Committing | Cancellation wins before commit | Discard candidates | Cancelling |
| Committing | Publication fails | Record failure and discard uncommitted candidates | Cancelling |
| Cancelling | Cancellation propagated | Register all outstanding obligations | Draining |
| Draining | Quiescence incomplete | Retain owners and await notifications | Draining |
| Draining | All invariants discharged | Seal independent result | Finished |

Every other transition returns `RequestError.InvalidTransition`.

A request may take the rejection path directly into `Draining` after a fully rolled-back admission. This makes final result handling uniform.

## 9.2 Pure transition kernel

```kova
@pure
@no_alloc
@no_suspend
pub fn request_transition_allowed(
    from: RequestState,
    to: RequestState
) -> bool {
    match from {
        .Received => return to == .Admitted ||
                            to == .Cancelling ||
                            to == .Draining,

        .Admitted => return to == .Pinned ||
                            to == .Cancelling,

        .Pinned => return to == .Running ||
                          to == .Cancelling,

        .Running => return to == .Committing ||
                           to == .Cancelling,

        .Committing => return to == .Draining ||
                              to == .Cancelling,

        .Cancelling => return to == .Draining,

        .Draining => return to == .Finished,

        .Finished => return false,
    }
}
```

Remaining in `Draining` while waiting is an observation of the existing state. It creates no transition event.

## 9.3 Pinning and snapshot backpressure

Use the existing `FrozenVersionSlot[FrozenIsland[Snapshot]]`.

The current standard-library implementation supports:

- Independent leases at `std/mem/frozen_version_slot.kova:199–205`.
- Retained reader values at lines 374–379.
- Closing at lines 212–223.
- Bounded retired-generation accounting at lines 262–285.

The publication API consumes the candidate even on rejection, documented at lines 287–315.

Required algorithm:

1. Read the requested workspace and revision.
2. Acquire a version lease.
3. Check the snapshot's actual revision.
4. If the revision differs, release the lease and retry only when the requested revision is still pending publication.
5. Return `StaleRevision` if a newer revision has superseded it.
6. Store the lease in the request before exposing the request as `Pinned`.

On `BudgetBackpressure`:

1. Preserve the newest pending source edit.
2. Coalesce obsolete pending edits.
3. Cancel superseded diagnostic operations.
4. Wait on the release notification for the oldest retained version.
5. Rebuild a candidate from the pending immutable input.
6. Retry publication.

A rejected candidate cannot be reused.

Every `FrozenLease.get()` produces an independent retained reference. Its owner must be registered and released before the associated backing charge is retireable.

## 9.4 Publication transaction

```kova
pub enum PublicationState {
    Open,
    Prepared,
    Committed,
    Aborted,
}

pub enum PublicationError {
    Cancelled,
    StaleRevision,
    InvalidOwner,
    InvalidRange,
    InvalidDependency,
    InvalidProof,
    DigestMismatch,
    Backpressure,
    StorageFailure,
    AlreadyClosed,
}

@unique
pub struct PublicationTransaction {
    pub request: RequestId,
    pub revision: Option[RevisionId],
    pub state: PublicationState,
    pub candidates: Vec[ArtifactId],
    pub dependency_digest: String,
    pub semantic_key: String,
    pub codegen_key: String,
    pub manifest_generation: u64,
}
```

The publication coordinator validates the following before committing:

- Candidate memory ownership.
- Offset and range integrity.
- Dependency revision.
- Snapshot freshness.
- Semantic and codegen key consistency.
- Artifact digest.
- Required proof authority.
- Cancellation state.
- Publication generation.

Large byte writes, hashing and validation occur before acquiring publication authority.

The final commit is a short `@no_suspend` manifest or version-pointer replacement. Readers observe the old or new complete generation.

Persistent outputs use private staged files, durable immutable object writes where required, and a final manifest installation. File I/O cannot run inside the in-memory publication lock.

Cancellation and commit compete at one coordinator-controlled linearization point.

```text
cancel wins    → abort transaction, no result publication
commit wins    → cancellation returns TooLate
```

Once committed, client disconnection may suppress delivery. It cannot revoke an already published semantic result.

---

# 10. Structured concurrency

## 10.1 Execution model

Use three execution mechanisms.

| Mechanism | Work |
|---|---|
| `TaskScope` | Request orchestration, dependency coordination, bounded asynchronous waits, RPC work and cancellation propagation |
| `native_workers` | Finite non-suspending CPU batches |
| `ProcessSupervisor` | Z3, LLD, isolated LLVM, CT execution, Runner and external tool processes |

The existing `native_workers` implementation explicitly describes finite, independent work at `std/task/native.kova:1–3,71–77`.

The existing `TaskScope` is `@unique` at `std/task/task.kova:578–584`. Its non-owning cancellation handle is defined at lines 586–598.

Ambient `with (task: ...)` is rejected by the compiler at `compiler/kova_hir_check_expr.kova:2449–2454`.

Every task operation receives its scope explicitly.

## 10.2 Task manager arrangement

Create two long-lived task managers:

| Manager | Ownership | Duties |
|---|---|---|
| Orchestration | `CompilerHost` | Request children, coordination, dependency work |
| Supervision | `CompilerHost` | Process drains, native completion observation, cleanup progression |

The supervision manager receives reserved capacity independent of business-task admission.

Blocking native batch invocation runs on bounded host-owned blocking carriers. It must never occupy the only carrier needed to process its own completion.

A request owns a `TaskScope` under the orchestration manager. Resource-intensive children receive the request's grant or an explicitly transferred child grant.

## 10.3 Owned task submission

Use `TaskScope.try_spawn_permit[Payload]()` before moving the payload.

The pinned contract at `std/task/task.kova:636–643` guarantees that reservation failure leaves payload ownership with the caller. `SpawnPermit.spawn_with_permit()` at lines 129–145 consumes its callable, including cancellation before execution.

```kova
@unique
pub struct ChildPayload {
    pub request: RequestId,
    pub operation: OperationId,
    pub token: CancellationToken,
    pub completion: CompletionKey,
    pub input: ArtifactLease,
}

pub struct CompletionKey {
    pub index: u32,
    pub generation: u64,
}

pub enum ChildOutcome {
    Completed,
    Cancelled,
    Failed(RequestError),
    CancelledBeforeStart,
}
```

Submission protocol:

```text
1. Reserve a completion cell.
2. Construct the owned payload.
3. Reserve a TaskScope spawn permit.
4. Arm payload cleanup.
5. Transfer payload ownership to the once closure.
6. Commit the spawn permit.
7. Child executes or its rejected callable releases the payload.
8. Exactly one terminal completion is recorded.
9. Parent joins the scope.
```

The payload owns a completion guard whose destructor performs an allocation-free terminal notification when cancellation prevents entry into the child body.

The reservation and dispatch paths must never both release the same payload.

### Joining

The pinned APIs require special attention.

| API | Required interpretation |
|---|---|
| `TaskScope.active()` | Momentary count. Zero does not establish join. |
| `TaskScope.close_and_poll()` | Permanently closes admission and observes drain status. |
| `TaskScope.join()` | Establishes the terminal scope result. |
| `SpawnErr.UnresolvedPermit` | Resolve all outstanding permits and retry. |
| `JoinHandle.drop()` | Requests cancellation and releases result ownership. |
| `TaskMgr.drain_until()` | `Pending` retains manager ownership and outstanding loans. |

Evidence:

- `std/task/task.kova:653–701`
- `std/task/join.kova:635–651,719–733`
- `std/task/task.kova:523–545`

The coordinator must not call `close_and_poll()` while dynamic demand discovery may still submit children.

For event-driven drain, add a scope completion subscription to the standard library:

```kova
impl TaskScope {
    pub fn notify_drained(
        self,
        context: i64,
        notify: @no_suspend fn(i64) -> void
    ) -> Result[void, SpawnErr]
}
```

This is a proposed new API. Registration either arms one terminal notification or immediately signals if the closed scope has already drained. The registration retains its notification target until notification or explicit teardown.

The drain coordinator still calls `join()` after observing completion.

## 10.4 Query DAG replacement

### Existing behavior to remove

`compiler/kova_query_dag.kova:1643–1678`:

- Attempts backend work.
- Attempts frontend work.
- Checks a global completion counter.
- Performs 256 polling iterations.
- Sleeps for one millisecond.
- Repeats.

The invocation at `compiler/kova_query_dag.kova:2400–2413` keeps logical workers inside this dynamic loop.

This contradicts the finite-batch execution contract of `std/task/native.kova`.

### Target coordinator

**File:** `compiler/kova/query/runtime/ready.kova`

```kova
pub enum DemandState {
    Unseen,
    Waiting,
    Ready,
    Dispatched,
    Completed,
    Failed,
    Cancelled,
}

pub enum DemandClass {
    Source,
    Syntax,
    Semantic,
    Proof,
    Pir,
    Backend,
}

pub struct DemandNode {
    pub key: QueryKey,
    pub state: DemandState,
    pub class: DemandClass,
    pub pending_dependencies: u32,
    pub dependents_start: u32,
    pub dependents_count: u32,
    pub stable_order: u64,
    pub generation: u64,
}

pub struct ReadyItem {
    pub node: u32,
    pub generation: u64,
    pub stable_order: u64,
    pub class: DemandClass,
}

@unique
pub struct DemandCoordinator {
    pub request: RequestId,
    pub nodes: Vec[DemandNode],
    pub dependents: Vec[u32],
    pub frontend_ready: Vec[ReadyItem],
    pub backend_ready: Vec[ReadyItem],
    pub in_flight: Vec[BatchKey],
    pub completed: u32,
    pub failed: u32,
    pub queued_ir_bytes: u64,
    pub max_queued_ir_bytes: u64,
    pub accepting: bool,
}
```

### Coordinator algorithm

```text
while unresolved demand exists:

    consume completion events

    for each completion:
        verify request and generation
        validate output owner
        mark node terminal
        decrement dependent counters
        enqueue newly ready nodes

    if cancellation is requested:
        seal ready queues
        cancel outstanding child work
        enter draining

    while worker permits exist and ready work exists:
        select a finite deterministic batch
        reserve worker slots
        submit native batch

    if unresolved nodes remain and no work is runnable:
        if in_flight == 0:
            diagnose dependency cycle or missing producer
        else:
            park until completion, cancellation or deadline
```

A worker never waits for new graph dependencies.

Ready queues use stable ordering within each class. Backend work receives sufficient priority to bound queued IR. The governor's safe-point decision at `compiler/arg_governor/g07_compiler_pipeline_adapter.kova:47–65` determines when frontend dispatch must stop.

### Native batch contract

**File:** `compiler/kova/resource/native.kova`

```kova
pub struct BatchKey {
    pub request: RequestId,
    pub sequence: u64,
}

pub enum BatchState {
    Prepared,
    Submitted,
    Running,
    Returned,
    Reclaimed,
}

pub enum BatchOutcome {
    Completed,
    Cancelled,
    DispatchFailed,
    WorkerFailed(u32),
}

pub struct NativeJob {
    pub node: u32,
    pub generation: u64,
    pub input: ValueId,
    pub output_index: u32,
}

@unique
pub struct NativeBatch {
    pub key: BatchKey,
    pub state: BatchState,
    pub token: CancellationToken,
    pub slots: Vec[SlotKey],
    pub jobs: Vec[NativeJob],
    pub results: Vec[NativeResult],
    pub completion: CompletionKey,
    pub active_callbacks: u32,
}

pub enum NativeResult {
    Unclaimed,
    Running,
    Completed(ValueId),
    Failed(QueryError),
    Cancelled,
}
```

`NativeBatch` is installed in stable storage before crossing the native ABI. No `Vec` reallocation may invalidate native-visible addresses.

### Native worker execution

Use the current signature:

```kova
pub fn native_workers() ->
    extern "C" fn(
        i64,
        i64,
        i64,
        extern "C" fn(*mut void) -> void
    ) -> bool
```

The actual implementation is at `std/task/native.kova:77–112`.

The batch invokes:

```text
count  = number of immutable NativeJob records
limit  = min(granted workers, reserved slots, count)
shared = stable batch context address
entry  = native compiler job callback
```

Each callback:

1. Reads its `WorkerScope`.
2. Obtains the slot associated with `scope.index`.
3. Checks cancellation.
4. Claims tickets through `work_next()`.
5. Checks the ticket's generation.
6. Installs its own memory scope.
7. Executes one finite provider kernel.
8. Freezes or promotes the result.
9. Writes the unique result index.
10. Continues until exhaustion or cancellation.
11. Returns without retaining any batch address.

The callback can issue `work_cancel()` on its live queue when observing cancellation. The host cancellation path sets the shared token and does not dereference a queue after the native batch returns.

Already claimed tickets must finish or produce a terminal cancellation result.

The native executor owns its internal ticket queue, as shown at `std/task/native.kova:84–87`. Compiler code must not destroy that internal queue.

### Native failure distinction

`std/task/native.kova:71–76` guarantees:

```text
native_workers returns false
    → no callback ran

native_workers returns true
    → inspect every result
```

OS thread-start failure may execute a callback inline at lines 98–101.

Consequently:

- A callback cannot wait for another logical worker to start.
- A false return permits deterministic redispatch of the untouched batch after resetting reservation state.
- A true return never permits wholesale replay without inspecting completed tickets.
- Nested batches must remain correct under sequential inline execution.

## 10.5 Scratch-memory discipline

For each native callback:

```kova
let result = ledger.with_scope(
    |scope_ledger: LedgerRef| {
        let mut scratch = ScopeArena.with_policy(
            "compiler.worker",
            ByteSize.b(65536),
            ByteSize.b(scratch_limit),
            RetainPolicy.FirstChunkOnly
        )?

        return scratch.step(|| {
            return evaluate_and_freeze(input)
        })
    }
)
```

The production implementation must use a result type independent of `scratch`.

`ScopeArena.new()` selects adaptive retention through `with_bounds()` at `std/mem/scope_arena.kova:395–419`. The design therefore selects `FirstChunkOnly` explicitly.

`ScopeArena.step()` provides reset and unwind handling at lines 454–463.

Each nested semantic demand receives a separate scratch frame. A provider cannot hold a scratch slice across a suspension boundary.

### Eight-worker reference budget

Adopt the memory architecture in Part 1, lines 60–68.

| Tier | Soft | Hard |
|---|---:|---:|
| T0 | 32 MiB | 48 MiB |
| T1 | 64 MiB | 96 MiB |
| T2 | 160 MiB | 224 MiB |
| T3 | 64 MiB | 96 MiB |
| T4 | 32 MiB | 48 MiB |
| Aggregate tier limits | 352 MiB | 512 MiB |
| Root | 384 MiB | 512 MiB |

The root soft limit leaves 32 MiB of aggregate soft headroom. Hard limits exactly cover the reference root.

At eight workers, ordinary T3 scratch targets 8 MiB per worker and permits up to 12 MiB when fully budgeted.

A larger individual function requires an explicit temporary grant, obtained before starting its additional allocation.

External-process memory belongs to governor process-tree accounting. It is separate from the in-process 512 MiB compiler heap reference budget.

---

# 11. ProcessSupervisor

## 11.1 Ownership requirements

The following current execution paths move under one supervisor.

| Existing implementation | Target |
|---|---|
| `compiler/verify/z3_runner.kova:247–297,463–487` | Z3 process operation |
| `compiler/verify/z3_scheduler.kova:221,273–289` | Request-owned obligation scopes |
| `compiler/llvm_worker.kova:114–137,274–296,401` | LLVM and LLD worker protocols |
| `compiler/llvm_lower_link.kova:395–445` | LLD operation |
| `compiler/llvm_jit_bridge.kova:39,73` | Isolated Runner operation |
| `compiler/ct_jit/protocol.kova:27–49,105–156` | Typed CT invocation protocol |
| `compiler/driver_test_discover.kova:740–796` | Supervised test child |
| `compiler/host_test_runner.kova:93–137` | Supervised test batch |

The pinned `std.process.Child` supports process-group signaling and polling at `std/process/process.kova:770–866`. Its `spawn()` inherits the current environment at lines 783–795.

A v2 process launcher therefore requires explicit environment and cwd support. This is an implementation dependency for daemon isolation.

## 11.2 Process contracts

**File:** `compiler/kova/resource/process.kova`

```kova
pub enum ProcessKind {
    Z3,
    Llvm,
    Lld,
    CtWorker,
    Runner,
    Test,
    ExternalTool,
}

pub enum ProcessState {
    Prepared,
    Admitted,
    Starting,
    Running,
    CancelRequested,
    Terminating,
    Killing,
    Reaping,
    Reaped,
    Validating,
    Completed,
    Quarantined,
}

pub enum ProcessError {
    InvalidSpec,
    Unavailable,
    UnsupportedIsolation,
    SpawnFailed(i64),
    IoFailed(i64),
    DeadlineExceeded,
    OutputLimit,
    ProtocolViolation,
    WrongGeneration,
    SignalFailed(i64),
    WaitFailed(i64),
    AbnormalExit(i64),
    Cancelled,
    Unresponsive,
    InvalidResult,
}

pub struct ProcessLimits {
    pub deadline_ns: i64,
    pub terminate_grace_ns: i64,
    pub kill_grace_ns: i64,
    pub max_output_bytes: i64,
    pub memory_bytes: i64,
    pub cpu_milli: i64,
    pub threads: u32,
    pub max_operations: u32,
}

pub enum IsolationPolicy {
    Tool,
    PrivateProcessGroup,
    ConfinedComptime,
    ConfinedRunner,
}

@unique
pub struct ProcessSpec {
    pub kind: ProcessKind,
    pub executable: String,
    pub arguments: Vec[String],
    pub environment: Vec[EnvironmentEntry],
    pub cwd: String,
    pub input: Vec[u8],
    pub limits: ProcessLimits,
    pub isolation: IsolationPolicy,
    pub protocol_version: u32,
    pub nonce: u64,
}

pub struct OsProcessHandle {
    pub native_handle: i64,
    pub birth_identity: u64,
    pub process_group: i64,
    pub generation: u64,
}

pub enum ProcessSignal {
    Terminate,
    Kill,
}

pub struct ProcessExit {
    pub exit_code: i64,
    pub signal: i64,
    pub tree_cpu_ns: i64,
    pub peak_rss_bytes: i64,
}

pub struct ProcessCapabilities {
    pub context: PlatformContext,

    pub spawn: fn(
        PlatformContext,
        ProcessSpec
    ) -> Result[OsProcessHandle, ProcessError],

    pub signal_tree: fn(
        PlatformContext,
        OsProcessHandle,
        ProcessSignal
    ) -> Result[void, ProcessError],

    pub try_reap: fn(
        PlatformContext,
        OsProcessHandle
    ) -> Result[Option[ProcessExit], ProcessError],

    pub close_input: fn(
        PlatformContext,
        OsProcessHandle
    ) -> Result[void, ProcessError],

    pub close_pipes: fn(
        PlatformContext,
        OsProcessHandle
    ) -> Result[void, ProcessError],

    pub tree_quiescent: fn(
        PlatformContext,
        OsProcessHandle
    ) -> Result[bool, ProcessError],
}
```

The platform implementation also supplies bounded asynchronous stdout/stderr and protocol-frame events through the host event registry.

`OsProcessHandle` is a borrowed platform identity. The unique `ProcessOperation` owns release authority.

```kova
@unique
pub struct ProcessOperation {
    pub key: ProcessKey,
    pub operation: OperationId,
    pub request: RequestId,
    pub state: ProcessState,
    pub spec: ProcessSpec,
    pub handle: Option[OsProcessHandle],
    pub launched_ns: i64,
    pub cancel_ns: Option[i64],
    pub exit: Option[ProcessExit],
    pub stdout_bytes: i64,
    pub stderr_bytes: i64,
    pub stdout_closed: bool,
    pub stderr_closed: bool,
    pub input_closed: bool,
    pub tree_stopped: bool,
    pub reaped: bool,
    pub completion: CompletionKey,
}

@unique
pub struct ProcessSupervisor {
    pub state: ModuleState,
    pub operations: Vec[ProcessOperation],
    pub capacity: u32,
    pub active: u32,
    pub quarantined: u32,
    pub next_generation: u64,
}

impl ProcessSupervisor {
    pub fn start(
        mut self,
        request: RequestId,
        operation: OperationId,
        move spec: ProcessSpec
    ) -> Result[ProcessKey, ProcessError]

    pub fn cancel(
        mut self,
        key: ProcessKey,
        reason: CancelReason,
        now_ns: i64
    ) -> Result[void, ProcessError]

    pub fn advance(
        mut self,
        key: ProcessKey,
        now_ns: i64
    ) -> Result[ProcessState, ProcessError]

    pub fn reclaim(
        mut self,
        key: ProcessKey
    ) -> Result[ProcessResult, ProcessError]
}

@unique
pub struct ProcessResult {
    pub key: ProcessKey,
    pub exit: ProcessExit,
    pub stdout: Vec[u8],
    pub stderr: Vec[u8],
}
```

## 11.3 Termination protocol

```text
Running
  │
  ├── normal exit ──────────────────────┐
  │                                    │
  └── CancelRequested                  │
          │                            │
          ▼                            │
      close input                      │
          │                            │
          ▼                            │
      Terminating                      │
          │ grace expires              │
          ▼                            │
       Killing                         │
          │                            │
          └────────────┬───────────────┘
                       ▼
                    Reaping
                       │
             drain stdout/stderr
                       │
             verify process tree
                       │
                       ▼
                     Reaped
                       │
                   Validating
                       │
                    Completed
```

Default proposed policy:

| Parameter | Default |
|---|---:|
| Grace before graceful termination | Immediate on cancellation |
| Grace between terminate and kill | 250 ms |
| Initial kill-to-reap observation window | 2 seconds |
| Cleanup escalation threshold | 5 seconds |
| Z3 combined output limit | 4 MiB |
| CT invocation scratch | 8 MiB |
| CT worker code cache | 32 MiB |

The grace periods are scheduling policy defaults chosen for this design. The Z3 and CT memory bounds derive from the existing implementation and blueprint.

A missed reap observation window marks the operation `Quarantined`. The request remains `Draining`. All retained memory, process handles and accounting remain charged.

An exited PID alone is insufficient evidence of tree quiescence. The supervisor also requires closure of retained output endpoints, completion of outstanding pipe operations and absence of surviving process-group or job-object members under its contract.

## 11.4 Service-specific behavior

### Z3

Use bounded, one-shot supervised execution.

Preserve existing solver deadline and combined output checks from `compiler/verify/z3_runner.kova:282–297`.

A solution may authorize proof consumption only after:

1. Process completion.
2. Output bounds validation.
3. Protocol parsing.
4. Solver and environment identity validation.
5. Operation-specific proof authorization.

Timeout, truncated output, `unknown`, failed model extraction or cancellation cannot authorize an optimization that requires proof.

### LLD

`LinkTarget` contains target identity, object format, ABI family and linker flavor. It does not require `LilCgu`.

Use `g07_plan_external_linker_threads()` at `compiler/arg_governor/g07_compiler_pipeline_adapter.kova:68–75`.

A persistent isolated LLD process may accept another request only after a successful request boundary, validated reentry status and memory-limit check.

Any protocol corruption, failed reset, abnormal exit or cancellation retires that worker generation.

### LLVM

An LLVM operation owns its CGU context, module, builder, diagnostics and temporary artifacts.

Use the lifecycle contracts currently introduced in `compiler/compile_baseline/r1_llvm_cgu_lifecycle.kova:1–15`.

All four exits must reclaim the CGU-local owners:

```text
success
cache hit
cancellation
failure
```

A worker process may retain explicitly budgeted target-machine cache entries. Their ownership belongs to the worker generation.

### CT-JIT

The host and ordinary compiler workers execute no user-generated native code.

CT execution requires a verified confined child. A failed confinement check rejects native execution and selects an allowed deterministic interpreter path when available.

CT worker lifecycle:

```text
Absent
 → Starting
 → Confined
 → Ready
 → Busy
 → Scrubbing
 → Ready | Dead
 → Respawn
```

Use `CtArena.reset_scrubbed()` at `compiler/ct_jit/arena.kova:69–72`, which invokes the actual `BoundedArena.reset(true)` API.

The underlying standard-library API is `std/mem/bounded_arena.kova:142–155`.

No process-local address enters the semantic cache, artifact store or query database.

### Runner

An ordinary `run` or `test` consumes a clean, previously unexecuted Runner generation.

A dirty Runner cannot be returned to the clean pool.

Only an explicit hot-reload operation may patch an existing live application generation. Hot reload must validate ABI, global layout, runtime and active coroutine compatibility before committing a generation switch.

---

# 12. Daemon, LSP and test integration

## 12.1 Daemon RPC scopes and follower-safe singleflight

### Existing evidence

- `compiler/daemon_scheduler.kova:167–195` represents followers using sentinel PID values.
- Lines 547–584 preserve work when a leader disconnects while followers remain.
- `compiler/daemon_singleflight.kova:120–170` calculates a check-specific key.
- `compiler/driver_daemon.kova:287–309` treats query-check and execution as separate execution paths.
- `compiler/driver_daemon_query.kova:51–103` retains worker-backed arenas because `QueryDb` references their contents.

The v2 daemon has one request execution path and independently owned shared work.

```kova
pub enum FlightState {
    Creating,
    Running,
    Publishing,
    Completed,
    Cancelling,
    Draining,
}

@derive(Eq, Hash)
pub struct FlightKey {
    pub compiler_digest: String,
    pub workspace: WorkspaceId,
    pub revision: RevisionId,
    pub semantic_key: String,
    pub demand_digest: String,
    pub result_schema: u32,
}

pub struct Subscriber {
    pub request: RequestId,
    pub connection: u64,
    pub deadline_ns: i64,
    pub generation: u64,
    pub attached: bool,
    pub replied: bool,
}

@unique
pub struct SharedFlight {
    pub key: FlightKey,
    pub generation: u64,
    pub state: FlightState,
    pub owner: RequestId,
    pub subscribers: Vec[Subscriber],
    pub live_subscribers: u32,
    pub result: Option[ArtifactLease],
    pub accepting_followers: bool,
}

@unique
pub struct FlightRegistry {
    pub entries: Vec[SharedFlight],
    pub next_generation: u64,
}
```

### Authority model

Every RPC has an individual `RequestScope`. A coalesced computation has a separate host-owned operation scope.

The first RPC is an ordinary subscriber. It has no special release authority over the shared work.

A subscriber receives control and delivery capacity. The shared operation receives the CPU and artifact-producing grant.

### Join protocol

1. Validate invocation and normalize immutable settings.
2. Pin the requested revision.
3. Compute the canonical `FlightKey`.
4. Look up a live flight under the coordinator.
5. Attach a new subscriber when the generation matches and admission remains open.
6. Otherwise create a new independently owned flight.
7. Reserve the shared execution resources exactly once.
8. Begin execution outside the flight registry critical section.

Restrict coalescing to idempotent, read-only operations with equivalent semantic demand and output contracts.

Do not singleflight arbitrary `run`, test execution, package mutation, source rewriting or output-producing operations with independent side effects.

### Cancellation algorithm

```text
cancel(subscriber):

    if subscriber already detached:
        return AlreadyRequested

    detach exactly once
    decrement live_subscribers
    release subscriber response ownership

    if live_subscribers > 0:
        preserve shared operation

    else if flight.state precedes publication:
        disable new subscribers
        cancel shared execution
        transfer flight into Draining
```

A subscriber's deadline cannot cancel work required by a longer-lived subscriber.

A new subscriber racing the last detachment either attaches before the detachment linearizes or receives a new flight generation.

### Completion

The flight publishes one immutable result. Each remaining subscriber receives an independent output lease or a rendered owned response.

A slow subscriber cannot retain shared worker scratch. A disconnected client cannot retain the flight indefinitely.

## 12.2 LSP foreground and diagnostics lanes

Current bounded queues and lane logic are visible at:

- `compiler/driver_lsp.kova:1087–1116`
- `compiler/driver_lsp.kova:1191–1226`
- `compiler/driver_lsp.kova:1293–1328`
- `compiler/driver_lsp.kova:1391–1454`

Preserve the useful existing policy of separate foreground and diagnostic execution.

```kova
pub enum LspLaneKind {
    Foreground,
    Diagnostics,
}

pub struct LspLaneBudget {
    pub kind: LspLaneKind,
    pub reserved_cpu_milli: i64,
    pub max_cpu_milli: i64,
    pub reserved_workers: u32,
    pub queue_items: u32,
    pub queue_bytes: u64,
    pub scratch_bytes: i64,
    pub max_inflight: u32,
}

pub struct LspRequest {
    pub id: RequestId,
    pub rpc_id: String,
    pub workspace: WorkspaceId,
    pub revision: RevisionId,
    pub document_version: i64,
    pub uri: String,
    pub lane: LspLaneKind,
}

@unique
pub struct LspSchedule {
    pub foreground: LspLaneBudget,
    pub diagnostics: LspLaneBudget,
    pub queued: Vec[LspRequest],
    pub current_revision: RevisionId,
    pub active_diagnostic_streak: u32,
    pub next_background_index: u32,
    pub pending_sweep: bool,
    pub shutting_down: bool,
}
```

### Reference admission policy

| Resource | Foreground | Diagnostics |
|---|---:|---:|
| Reserved CPU where host has at least two logical CPUs | 1,000 milliunits | 1,000 milliunits |
| Minimum reserved runnable workers | 1 | 1 |
| Maximum simultaneous top-level requests | 4 | 1 |
| Pending explicit request records | 24 | 8 |
| Pending bytes | 96 MiB | 32 MiB |
| Default scratch per active worker | 8 MiB | 8 MiB |

These proposed caps preserve the existing aggregate 32-request and 128 MiB queue limits from `driver_lsp.kova:1089–1090`.

On a one-worker host, use one execution permit and priority-aware serialized dispatch. The diagnostics lane yields at safe points when foreground work is pending.

### Revision superseding

For `didOpen`, `didChange`, `didSave` or `didClose`:

1. Construct the next immutable overlay.
2. Advance the workspace revision.
3. Publish the overlay subject to snapshot backpressure.
4. Cancel stale diagnostic requests.
5. Remove obsolete pending diagnostic work.
6. Schedule one coalesced diagnostic sweep.
7. Request foreground semantic recomputation where required.

Foreground navigation results that depend on the old document version are suppressed and receive the appropriate cancellation or content-modified response.

Diagnostics are transmitted only when:

```text
job.revision == workspace.current_revision
job.document_version == document.current_version
job.token is active
job.generation matches current lane assignment
```

Check these conditions immediately before the coordinator writes stdout, preserving the intent of `driver_lsp.kova:1327–1334`.

### Fairness

Retain the active-document diagnostic streak limit of three at `driver_lsp.kova:1304–1310`.

After three active-document diagnostic jobs, dispatch one waiting background analysis or workspace request when available.

Foreground dispatch never consumes reserved diagnostic accounting credits.

The transport coordinator is the sole writer of LSP frames.

## 12.3 Test discovery and cancellable slot acquisition

The current implementation can sleep indefinitely and fail open when the lock directory is unwritable at `compiler/driver_test_discover.kova:696–715`.

Replace it with:

```kova
pub enum TestSlotError {
    Cancelled,
    DeadlineExpired,
    DirectoryUnavailable,
    PermissionDenied,
    LockFailed(i64),
    StaleGeneration,
}

@unique
pub struct TestSlotLease {
    pub slot: u32,
    pub generation: u64,
    pub handle: i64,
    pub owner: RequestId,
    pub platform: ResourceCapabilities,
}

pub enum TestAdmission {
    Waiting,
    Admitted,
    ExpiredUnrun,
    CancelledUnrun,
    Rejected(AdmissionError),
}

pub struct TestClocks {
    pub queued_ns: i64,
    pub admitted_ns: Option[i64],
    pub started_ns: Option[i64],
    pub completed_ns: Option[i64],
    pub command_deadline_ns: i64,
    pub execution_timeout_ns: i64,
}

pub fn try_acquire_test_slot(
    caps: ResourceCapabilities,
    directory: String,
    slots: u32,
    request: RequestId,
    token: CancellationToken,
    deadline: Deadline
) -> Result[Option[TestSlotLease], TestSlotError]
```

The function performs at most one scan of the available lock indices.

`Ok(None)` causes the admission coordinator to park the request. A cross-process lock-release notification is preferred. On platforms without such notification, schedule a bounded exponential retry timer with immediate cancellation wakeup.

Proposed fallback intervals:

```text
2 ms → 4 ms → 8 ms → 16 ms → 32 ms → 50 ms maximum
```

No worker thread sleeps while awaiting a test slot.

### G08 integration

Use the contracts in `compiler/arg_governor/g08_test_runner_adapter.kova:20–28,46–75,77–130`.

Refactor the current mutation of `held_groups` at lines 68–70 into the shared admission transaction's final commit.

A suite is admitted only when all of the following are simultaneously available:

```text
CPU grant
tree memory grant
worker capacity
scoped group ownership
external shared test slot
queue and cleanup reserve
valid command deadline
```

A waiting suite must hold none of those execution resources.

The existing `g08_test_worker_budget()` returns a minimum of one worker even when the estimated memory permits zero. Treat that value as a requested scheduling width. The admission coordinator must still reject or wait when the complete profile is infeasible.

Preserve the existing 2 GiB default test process-tree profile at line 21 unless a validated project rule overrides it. This is an external tree budget.

### Separate clocks

```text
queue_wait_ms =
    admitted_ns - queued_ns

execution_wall_ms =
    completed_ns - started_ns

command_elapsed_ms =
    now_ns - queued_ns
```

All expressions convert nanoseconds to milliseconds after subtraction.

| Condition | Outcome |
|---|---|
| Command deadline expires before process start | `TEST_STATUS_DEADLINE_EXPIRED_UNRUN` |
| Client cancels before start | `CancelledUnrun` |
| Per-test execution timeout expires | `TEST_STATUS_EXEC_TIMEOUT_FAILED` |
| Process exits with assertion failure | `TEST_STATUS_ASSERTION_FAILED` |
| Validated successful exit | `TEST_STATUS_PASSED` |

Queue delay never consumes the per-test execution timeout.

Overrun debt, retained fixture memory and detached child gaps remain accounted for using the existing `TestExecutionAudit`.

---

# 13. Five-step cancellation and quiescence protocol

## 13.1 Protocol

```text
CancelRequested
       │
       ▼
ChildStopped
       │
       ▼
ExternalQuiesced
       │
       ▼
OwnershipReclaimed
       │
       ▼
StorageReusable
```

Cancellation completion and physical storage reuse are separate events.

| Step | Required evidence | Resources still retained |
|---|---|---|
| CancelRequested | Cancellation token published, admission sealed | All live owners and accounting |
| ChildStopped | All task permits resolved, scope drained, terminal join observed | Native and process resources still active |
| ExternalQuiesced | Native batch returned, callbacks ended, supervised processes terminal or acknowledged clean reset, associated external writes ended | Result owners, leases, storage, accounting |
| OwnershipReclaimed | Candidates committed or aborted, owned handles released, pins released, per-ticket cleanup complete | Storage and remaining cleanup authority |
| StorageReusable | Scratch reset, storage validation passed, final accounting settled, generation advanced | New generation only |

Successful execution enters the equivalent barrier at `ChildStopped` without fabricating a cancellation request.

## 13.2 Drain record

```kova
pub enum DrainProgress {
    WaitingForPermits,
    WaitingForChildren,
    WaitingForNative,
    WaitingForExternal,
    Reclaiming,
    Complete,
}

pub struct DrainRecord {
    pub request: RequestId,
    pub stop: StopState,
    pub entered_ns: i64,
    pub last_progress_ns: i64,

    pub unresolved_permits: u32,
    pub live_children: u32,
    pub live_native_batches: u32,
    pub live_external_operations: u32,

    pub external_write_pins: u32,
    pub snapshot_leases: u32,
    pub artifact_leases: u32,

    pub child_join_observed: bool,
    pub transaction_closed: bool,
    pub accounting_settled: bool,
    pub quarantined: bool,
}

@unique
pub struct DrainRegistry {
    pub records: Vec[DrainRecord],
    pub capacity: u32,
}
```

The drain record references the existing host-owned request. It does not create a second owner of the request.

## 13.3 Unresponsive native calls

An unresponsive native operation cannot be forcibly unwound safely through the ordinary compiler worker API.

Required behavior:

1. Publish cancellation.
2. Prevent further ticket acquisition.
3. Mark the worker and its batch `Draining`.
4. Move governor accounting from committed to draining.
5. Retain the batch context, slot storage, callback state, input leases, scratch and execution grant.
6. Allow the RPC transport to report cancellation or timeout independently.
7. Continue supervised observation.
8. Escalate to quarantine after the configured grace period.
9. Reclaim only after the native executor returns and all callback borrowers terminate.

A quarantined worker reduces usable capacity.

When no usable capacity remains, fail further admission with a typed overload or service-unavailable error.

For operations requiring a hard execution-time guarantee, use a supervised process boundary from the outset.

### Hosting invariant

```text
draining_cpu + committed_cpu + quarantined_cpu
    remain visible to governor admission

draining_memory + committed_memory + quarantined_memory
    remain visible to governor admission
```

A timeout cannot move accounting directly to released.

This is consistent with the ARG accounting at `compiler/arg_governor/g04_whole_profile_ledger.kova:58–73` and the nonpreemptible action at `g07_compiler_pipeline_adapter.kova:58–64`.

---

# 14. WorkerSlot generation and Manager lifecycle

## 14.1 Slot model

The current daemon retains four exclusive arenas with a minimum 2 GiB configured slot limit and a 512 MiB headroom floor at `compiler/driver_daemon_query.kova:51–94`.

The design removes the dependency between QueryDb lifetime and worker scratch.

**File:** `compiler/kova/resource/worker_slot.kova`

```kova
package kova.resource

import std.mem.ledger.{MemLedger, LedgerQuota}
import std.mem.scope_arena.{ScopeArena}
import std.mem.{BoundedArena}

pub enum SlotState {
    Free(u64),
    Reserved(u64),
    Running(u64),
    Draining(u64),
    Retired,
}

pub enum WorkerError {
    InvalidIndex,
    WrongPool,
    WrongOwner,
    StaleGeneration,
    NotFree,
    NotReserved,
    NotRunning,
    NotDraining,
    AlreadyRetired,
    InvalidTransition,
    ReservationFailed,
    DispatchFailed,
    OutstandingBorrow,
    OutstandingExternalWrite,
    UnresolvedCleanup,
    GenerationExhausted,
    StorageCorrupt,
}

pub enum SlotExit {
    Success,
    ProviderError,
    ReserveFailed,
    DispatchFailed,
    CancelBeforeStart,
    CancelRunning,
    NativeFailure,
    Shutdown,
}

pub enum ReleaseAuthority {
    None,
    Source,
    Transaction,
    Worker,
    DrainOwner,
}

pub struct SlotControl {
    pub pool: u64,
    pub index: u32,
    pub state: SlotState,
    pub owner: Option[RequestId],
    pub batch: Option[BatchKey],
    pub operation: Option[OperationId],
    pub authority: ReleaseAuthority,
    pub borrowers: u32,
    pub external_writers: u32,
    pub initialized_fields: u64,
    pub completion_record: Option[CompletionKey],
    pub dispatch_committed: bool,
    pub cleanup_armed: bool,
    pub child_stopped: bool,
    pub external_quiesced: bool,
    pub ownership_reclaimed: bool,
    pub storage_reset: bool,
    pub accounting_released: bool,
    pub retirement_requested: bool,
}

@unique
pub struct WorkerStorage {
    pub ledger: MemLedger,
    pub quota: LedgerQuota,
    pub scratch: ScopeArena,
    pub bounded: BoundedArena,
    pub retained_bytes: i64,
    pub maximum_retained_bytes: i64,
}

@unique
pub struct WorkerSlot {
    pub control: SlotControl,
    pub storage: WorkerStorage,
}

@unique
pub struct WorkerPool {
    pub incarnation: u64,
    pub slots: Vec[WorkerSlot],
    pub free_count: u32,
    pub reserved_count: u32,
    pub running_count: u32,
    pub draining_count: u32,
    pub retired_count: u32,
    pub accepting: bool,
}
```

`WorkerStorage` owns T4 reusable storage. T3 request-specific scratch allocations use the request execution ledger. A retained worker frame may expose reusable typed buffers, but a completed query cannot retain references into those buffers.

Worker storage is allocated before the pool becomes visible. The slot array has fixed capacity for an active pool incarnation.

## 14.2 Reservation and running guards

```kova
@unique
pub struct SlotReservation {
    pub key: SlotKey,
    pub request: RequestId,
    pub operation: OperationId,
    pub completion: CompletionKey,
}

@unique
pub struct RunningSlot {
    pub key: SlotKey,
    pub request: RequestId,
    pub batch: BatchKey,
    pub completion: CompletionKey,
}

@unique
pub struct DrainingSlot {
    pub key: SlotKey,
    pub request: RequestId,
    pub exit: SlotExit,
    pub entered_ns: i64,
}
```

These guards are linear authority tokens. Internal constructors are private to the worker-pool package.

A copied `SlotKey` identifies a slot. It cannot claim ownership or release it.

### Public worker manager API

```kova
impl WorkerPool {
    pub fn create(
        incarnation: u64,
        count: u32,
        ledger: MemLedger,
        retained_limit: i64
    ) -> Result[WorkerPool, WorkerError]

    pub fn reserve(
        mut self,
        request: RequestId,
        operation: OperationId,
        completion: CompletionKey
    ) -> Result[SlotReservation, WorkerError]

    pub fn dispatch(
        mut self,
        move reservation: SlotReservation,
        batch: BatchKey
    ) -> Result[RunningSlot, WorkerError]

    pub fn abort_reservation(
        mut self,
        move reservation: SlotReservation,
        exit: SlotExit
    ) -> Result[DrainingSlot, WorkerError]

    pub fn begin_drain(
        mut self,
        move running: RunningSlot,
        exit: SlotExit,
        now_ns: i64
    ) -> Result[DrainingSlot, WorkerError]

    pub fn reclaim(
        mut self,
        move draining: DrainingSlot,
        evidence: QuiescenceEvidence
    ) -> Result[Option[SlotKey], WorkerError]

    pub fn request_retirement(
        mut self,
        key: SlotKey
    ) -> Result[void, WorkerError]
}
```

`dispatch()` is the authority transfer after successful preparation. If the actual executor can reject a submission, its acceptance result must be established by the dispatch transaction described in §14.5.

## 14.3 Mechanical state transitions

```text
                         reserve fails
                  ┌─────────────────────┐
                  │                     │
                  ▼                     │
               Free(g) ─────────────────┘
                  │ reserve succeeds
                  ▼
              Reserved(g)
                  │
                  ├── dispatch rejected ─────┐
                  │                          │
                  ▼                          │
              Running(g)                     │
                  │                          │
                  └──────────┬───────────────┘
                             ▼
                         Draining(g)
                             │
                  all barriers satisfied
                             │
                  ┌──────────┴──────────┐
                  ▼                     ▼
              Free(g + 1)            Retired
```

| Current state | Event | Next state | Generation |
|---|---|---|---|
| `Free(g)` | Reservation failure before acquisition | `Free(g)` | Unchanged |
| `Free(g)` | Successful reservation | `Reserved(g)` | Unchanged |
| `Reserved(g)` | Dispatch commit | `Running(g)` | Unchanged |
| `Reserved(g)` | Dispatch rejection or cancellation | `Draining(g)` | Unchanged |
| `Running(g)` | Completion, error, cancellation or shutdown | `Draining(g)` | Unchanged |
| `Draining(g)` | Complete reclaim | `Free(g+1)` | Increment exactly once |
| `Draining(g)` | Generation exhausted or retirement requested | `Retired` | No wrap |
| `Free(g)` | Pool shutdown | `Retired` | No new reservation |
| `Retired` | Any ordinary operation | Rejected | Immutable |

A slot transitions through `Draining` even on the successful path. This keeps successful and cancelled cleanup governed by one release protocol.

## 14.4 Allocation-free transition kernels

The following kernels operate on `SlotControl` only. They run under the coordinator's exclusive mutation authority or a dedicated slot synchronization guard.

```kova
@pure
@no_alloc
@no_suspend
pub fn valid_generation(
    state: SlotState,
    expected: u64
) -> bool {
    match state {
        .Free(g) => return g == expected,
        .Reserved(g) => return g == expected,
        .Running(g) => return g == expected,
        .Draining(g) => return g == expected,
        .Retired => return false,
    }
}
```

```kova
@no_alloc
@no_suspend
@manager_exit_lemma(kind: "reserve", owner: "slot", writes: "slot")
pub fn reserve_control(
    mut slot: SlotControl,
    expected: SlotKey,
    request: RequestId,
    operation: OperationId,
    completion: CompletionKey
) -> Result[void, WorkerError] {
    if slot.pool != expected.pool {
        return Err(WorkerError.WrongPool)
    }

    if slot.index != expected.index {
        return Err(WorkerError.InvalidIndex)
    }

    match slot.state {
        .Free(g) => {
            if g != expected.generation {
                return Err(WorkerError.StaleGeneration)
            }

            slot.owner = Some(request)
            slot.operation = Some(operation)
            slot.completion_record = Some(completion)
            slot.authority = ReleaseAuthority.Transaction
            slot.cleanup_armed = true
            slot.dispatch_committed = false
            slot.initialized_fields = 0
            slot.state = SlotState.Reserved(g)

            return Ok(void)
        },

        .Retired => return Err(WorkerError.AlreadyRetired),

        _ => return Err(WorkerError.NotFree),
    }
}
```

```kova
@no_alloc
@no_suspend
@manager_exit_lemma(kind: "submit", owner: "slot", writes: "slot")
pub fn commit_dispatch_control(
    mut slot: SlotControl,
    key: SlotKey,
    request: RequestId,
    batch: BatchKey
) -> Result[void, WorkerError] {
    if slot.pool != key.pool {
        return Err(WorkerError.WrongPool)
    }

    if slot.index != key.index {
        return Err(WorkerError.InvalidIndex)
    }

    if !valid_generation(slot.state, key.generation) {
        return Err(WorkerError.StaleGeneration)
    }

    if slot.owner != Some(request) {
        return Err(WorkerError.WrongOwner)
    }

    match slot.state {
        .Reserved(g) => {
            if !slot.cleanup_armed || slot.dispatch_committed {
                return Err(WorkerError.InvalidTransition)
            }

            slot.batch = Some(batch)
            slot.dispatch_committed = true
            slot.cleanup_armed = false
            slot.authority = ReleaseAuthority.Worker
            slot.state = SlotState.Running(g)

            return Ok(void)
        },

        _ => return Err(WorkerError.NotReserved),
    }
}
```

```kova
pub struct QuiescenceEvidence {
    pub request: RequestId,
    pub slot: SlotKey,
    pub child_stopped: bool,
    pub batch_returned: bool,
    pub external_quiesced: bool,
    pub ownership_reclaimed: bool,
    pub storage_reset: bool,
    pub accounting_released: bool,
    pub active_borrowers: u32,
    pub external_writers: u32,
}
```

```kova
@pure
@no_alloc
@no_suspend
pub fn reusable(
    evidence: QuiescenceEvidence
) -> bool {
    return evidence.child_stopped &&
           evidence.batch_returned &&
           evidence.external_quiesced &&
           evidence.ownership_reclaimed &&
           evidence.storage_reset &&
           evidence.accounting_released &&
           evidence.active_borrowers == 0 &&
           evidence.external_writers == 0
}
```

```kova
@no_alloc
@no_suspend
@manager_exit_lemma(kind: "release", owner: "slot", writes: "slot")
pub fn release_control(
    mut slot: SlotControl,
    evidence: QuiescenceEvidence
) -> Result[Option[SlotKey], WorkerError] {
    let key = evidence.slot

    if slot.pool != key.pool {
        return Err(WorkerError.WrongPool)
    }

    if slot.index != key.index {
        return Err(WorkerError.InvalidIndex)
    }

    if slot.owner != Some(evidence.request) {
        return Err(WorkerError.WrongOwner)
    }

    match slot.state {
        .Draining(g) => {
            if g != key.generation {
                return Err(WorkerError.StaleGeneration)
            }

            if slot.borrowers != 0 {
                return Err(WorkerError.OutstandingBorrow)
            }

            if slot.external_writers != 0 {
                return Err(WorkerError.OutstandingExternalWrite)
            }

            if !reusable(evidence) {
                return Err(WorkerError.UnresolvedCleanup)
            }

            if !slot.child_stopped ||
               !slot.external_quiesced ||
               !slot.ownership_reclaimed ||
               !slot.storage_reset ||
               !slot.accounting_released {
                return Err(WorkerError.UnresolvedCleanup)
            }

            slot.owner = None
            slot.operation = None
            slot.batch = None
            slot.completion_record = None
            slot.cleanup_armed = false
            slot.dispatch_committed = false
            slot.initialized_fields = 0
            slot.authority = ReleaseAuthority.None

            if slot.retirement_requested ||
               g == 18446744073709551615 {
                slot.state = SlotState.Retired
                return Ok(None)
            }

            let next = g + 1
            slot.state = SlotState.Free(next)

            return Ok(Some(SlotKey {
                pool: slot.pool,
                index: slot.index,
                generation: next,
            }))
        },

        _ => return Err(WorkerError.NotDraining),
    }
}
```

The release transition must also clear all previous-generation barrier flags before the next successful reservation. A production implementation should centralize that reset in a private control-record initializer.

`QuiescenceEvidence` is constructed exclusively from manager-owned records. User code and ordinary providers cannot manufacture release authority by passing Boolean fields.

The recognized Manager operations include `reserve`, `submit`, `cancel`, `complete`, `drain`, `release` and `destroy` at `compiler/kova_hir_manager_contracts.kova:13–31`.

Annotations must be attached to concrete implementation bodies. The compiler rejects missing or invalid Manager contract implementations at lines 164–169.

## 14.5 Reserve failure and dispatch failure

These paths have different cleanup authorities.

### Path A — Reservation fails

```text
Source owns payload
    ↓
attempt reservation
    ↓
ReservationFailed
    ↓
Source still owns payload
```

Required actions:

- Return the reservation error.
- Release provisional admission resources.
- Return the unused completion record.
- Leave the existing slot unchanged.
- Do not increment generation.
- Do not invoke worker cleanup.
- Do not release a nonexistent worker lease.

The existing verifier explicitly returns `Authority.Source` for a sole `ReservationFailed` event at `compiler/verify/manager_transfer.kova:48–56`.

### Path B — Reservation succeeds, dispatch fails before ownership transfer

```text
Reserve
 → ArmCleanup
 → Move
 → dispatch rejected before publication
 → Rollback
```

Required actions:

1. Preserve transaction ownership until the rollback decision.
2. Return the original payload to the source when the API promises recoverable ownership.
3. Abort only the initialized fields of the slot.
4. Transition the slot to `Draining(g)`.
5. Establish that no callback started.
6. Reclaim its completion and accounting records.
7. Reset storage.
8. Return `Free(g+1)` or retire.

If the implementation uses a consuming failure contract, `ConsumeOnFailure` is allowed only for an API that explicitly declares it.

### Path C — Dispatch committed, body never starts

This case is independently necessary because `SpawnPermit.spawn_with_permit()` consumes the closure even if cancellation wins immediately.

```text
Reserve
 → ArmCleanup
 → Move
 → Initialize
 → Commit
 → CancelWorker
 → ReleaseAccounting
```

The worker-side callable cleanup owns the payload after commit.

The submitter must not execute its rollback path.

### Path D — Dispatch committed and native work started

```text
Running(g)
 → cancellation or completion
 → Draining(g)
 → callback returns
 → native batch joins
 → external writes terminate
 → output ownership resolves
 → scratch reset
 → accounting release
 → Free(g+1)
```

### Dispatch linearization

The dispatch transaction has two distinct mechanisms.

For task permits, the permit's commit establishes callable ownership. The completion guard reports cancellation before body entry.

For native batches, a preallocated batch dispatch record is accepted by the blocking-carrier executor. Acceptance establishes batch ownership. The subsequent `native_workers()` result distinguishes zero callback execution from actual native execution.

A native invocation returning false after carrier acceptance is a committed operation with a no-callback result. It cannot retroactively transfer the carrier-owned payload back to the original submitter.

## 14.6 Slot invariants

For an active pool:

```text
free_count
+ reserved_count
+ running_count
+ draining_count
+ retired_count
== slots.len()
```

For each slot:

```text
Free(g):
    owner                == None
    borrowers            == 0
    external_writers     == 0
    authority            == None
    cleanup_armed        == false

Reserved(g):
    owner                != None
    authority            == Transaction
    cleanup_armed        == true
    dispatch_committed   == false

Running(g):
    owner                != None
    authority            == Worker
    dispatch_committed   == true
    cleanup_armed        == false

Draining(g):
    owner                != None
    authority            == DrainOwner
    storage cannot be assigned to another request

Retired:
    no future reservation is legal
```

Additional invariants:

- A live slot has exactly one release authority.
- A generation can produce at most one terminal completion.
- A stale completion cannot mutate a newer generation.
- A worker cannot release accounting while another borrower retains its storage.
- A reserved slot is invisible to worker consumers until dispatch commit.
- No suspension, allocation, logging, process wait, callback execution or user code occurs inside a slot transition.
- No `ScopeArena.reset()`, `BoundedArena.reset()` or quota flush occurs before the relevant quiescence barrier.
- Storage reset failure retires the slot.
- Generation overflow retires the slot.
- A pool incarnation never reuses the identity of an older destroyed pool.

---

# 15. Manager lifecycle witnesses

## 15.1 Existing verification machinery

Use the existing handoff checker directly.

`compiler/verify/manager_transfer.kova:12–37` defines:

```text
Route
Authority
Step
Handoff
```

`check_handoff()` at lines 48–99 validates:

- Sole release ownership.
- Outstanding leases.
- Valid generations.
- Cleanup arming before transfer.
- Initialization before commit.
- Disjoint pool backing.
- Rollback authority.
- Task accounting resolution.

The lifecycle trace checker at `compiler/hir_facts/drop_quiescence.kova:278–281` validates object generations, place identity, storage identity, pin ownership, drop and quiescence.

## 15.2 Positive handoff witnesses

Use a valid base handoff with:

```text
source             = 1
destination        = 2
release_owners     = 1
leases             = 0
move_and_drop_known = true
owned_transferable = true
valid_generation   = true
payload            = 17
receiver_payload   = 17
backing            = 100
receiver_backing   = 100
```

For pool transfers, set disjoint backing ranges:

```text
source_start       = 4096
receiver_start     = 8192
size               = 256
receiver_backing   = 200
```

| Test | Route | Trace | Expected authority |
|---|---|---|---|
| `slot_reserve_failed` | SpawnPermit | `ReservationFailed` | `Source` |
| `slot_abort_before_move` | SpawnPermit | `Reserve, ArmCleanup, Rollback` | `Source` |
| `slot_dispatch_rollback` | SpawnPermit | `Reserve, ArmCleanup, Move, Rollback` | `Source` |
| `slot_dispatch_complete` | SpawnPermit | `Reserve, ArmCleanup, Move, Initialize, Commit, Release, ReleaseAccounting` | `Released` |
| `slot_cancel_before_body` | SpawnPermit | `Reserve, ArmCleanup, Move, Initialize, Commit, CancelWorker, ReleaseAccounting` | `Released` |
| `slot_pool_publish` | OwnedToPool | `Reserve, ArmCleanup, Move, Initialize, Commit` | `Destination` |
| `slot_pool_extract` | PoolToOwned | `Reserve, ArmCleanup, Move, Recycle, Commit` | `Destination` |
| `slot_consuming_failure` | OwnedToPool | `Reserve, ArmCleanup, Move, ConsumeOnFailure` | `Released`, with consuming failure explicitly enabled |

## 15.3 Negative handoff witnesses

Every following case must return `None`.

| Test | Invalid trace or precondition |
|---|---|
| `slot_move_without_cleanup` | `Reserve, Move, Initialize, Commit` |
| `slot_publication_before_init` | `Reserve, ArmCleanup, Move, Commit` on `OwnedToPool` |
| `slot_double_commit` | Two `Commit` events |
| `slot_rollback_after_commit` | `Rollback` after `Commit` |
| `slot_release_twice` | Two terminal `Release` events |
| `slot_cancel_missing_accounting` | Task cancellation without `ReleaseAccounting` |
| `slot_accounting_before_release` | `ReleaseAccounting` before `Release` |
| `slot_task_consuming_failure` | `ConsumeOnFailure` on SpawnPermit route |
| `slot_stale_generation` | Invalid generation on a pool route |
| `slot_alias_backing` | Overlapping source and destination pool ranges |
| `slot_two_release_owners` | `release_owners = 2` |
| `slot_live_lease_transfer` | `leases = 1` |
| `slot_payload_substitution` | Receiver payload differs from source payload |

## 15.4 Object-generation witness

The lifecycle event vocabulary is defined at `compiler/hir_facts/drop_quiescence.kova:26–71`.

A valid cancellation trace for a pool-backed object uses:

```text
object A:
    object_id       = 101
    generation      = 1
    place_id        = 10
    storage_domain  = STORAGE_DOMAIN_POOL_SLOT
    storage_id      = 7
    owner_id        = 1

object B:
    object_id       = 102
    generation      = 2
    place_id        = 10
    storage_domain  = STORAGE_DOMAIN_POOL_SLOT
    storage_id      = 7
    owner_id        = 1
```

Positive trace:

```text
LC_ALLOCATE(A)
LC_COMMIT(A)
LC_PIN_ACQUIRE(A, pin=51, external_write=true)
LC_PIN_HANDOFF(A, pin=51, owner=1, recipient=2)
LC_EARLY_RETURN(A, is_cancel=true)
LC_LATE_COMPLETION(A, pin=51)
LC_PIN_RELEASE(A, pin=51, owner=2)
LC_QUIESCE(A)
LC_DROP(A, is_cancel=true)
LC_REUSE(B)
LC_COMMIT(B)
LC_DROP(B)
LC_DEALLOC(B)
```

Expected:

```text
ok                       == true
early_return_witness     == 4
late_completion_witness  == 5
quiescence_witness       == 7
unpin_count              == 1
drop_count               == 2
reclaim_count            == 2
active_pins_remaining    == 0
unsettled_obligations    == 0
```

A partially initialized reservation uses `LC_ABORT_PARTIAL`, as implemented at `compiler/hir_facts/drop_quiescence.kova:630–651`. It must not emit a whole-object `LC_DROP`.

### Negative object witnesses

| Mutation | Expected code |
|---|---|
| Release pin before late completion | `LC_ERR_PREMATURE_UNPIN` |
| Drop while externally pinned | `LC_ERR_DROP_WHILE_PINNED` |
| Quiesce while external writer remains | `LC_ERR_NOT_QUIESCENT` |
| Reuse without explicit quiescence | `LC_ERR_REUSE_WHILE_NON_QUIESCENT` |
| Reuse before drop | `LC_ERR_REUSE_BEFORE_DROP` |
| Reuse with prior generation | `LC_ERR_STALE_GENERATION` |
| Drop an uncommitted reservation | `LC_ERR_DROP_UNCOMMITTED` |
| Drop twice | `LC_ERR_DOUBLE_DROP` |
| Wrong receiver releases pin | `LC_ERR_WRONG_OWNER` |
| Same pin released twice | `LC_ERR_UNKNOWN_PIN` |
| Deallocate twice | `LC_ERR_DOUBLE_FREE` |
| Reuse a deallocated storage slot | `LC_ERR_USE_AFTER_FREE` |

For reuse-order tests, use a distinct destination place when necessary to isolate the targeted storage error from earlier place-occupancy validation.

The corresponding checks are implemented at:

- `compiler/hir_facts/drop_quiescence.kova:297–341`
- `compiler/hir_facts/drop_quiescence.kova:508–549`
- `compiler/hir_facts/drop_quiescence.kova:729–775`

---

# 16. Memory ownership and retirement

## 16.1 Publication ownership

The architectural invariant from Part 1, line 58, is mandatory.

```text
scratch-owned mutable result
    ↓
validate structure and referenced ranges
    ↓
promote into independently owned artifact domain
    ↓
freeze
    ↓
publish immutable owner
    ↓
release producer scratch
```

The following values may leave a worker:

- Dense IDs with a verified owning generation.
- Independently retained immutable handles.
- Owned immutable artifact bytes.
- Frozen island references.
- Structured diagnostic facts whose backing arguments have been retained.

The following values may never leave worker lifetime:

- Scratch slices.
- Raw temporary arena addresses.
- Unretained `DomainVec` storage.
- Mutable `TypedHir` tables.
- Worker stack pointers.
- Native callback scope addresses.
- CT executable addresses.

## 16.2 Artifact promotion

Each T2 candidate is allocated under a bounded artifact-construction owner.

```kova
pub enum ArtifactState {
    Constructing,
    Validated,
    Frozen,
    Published,
    Retired,
    Released,
}

pub struct ArtifactId {
    pub domain: u32,
    pub slot: u32,
    pub generation: u64,
}

@unique
pub struct ArtifactLease {
    pub id: ArtifactId,
    pub bytes: i64,
    pub owner: u64,
}
```

The implementation uses `MutIsland.freeze()` at `std/mem/mem.kova:436` and `FrozenIsland.retain()` at line 483.

When an existing exclusively owned memory charge is eligible for migration, use `MemLedger.transfer_to()` at `std/mem/ledger.kova:876–882`.

A transfer is valid only when the backing ownership actually moves.

Do not transfer a charge for a borrowed subrange of another live allocation.

## 16.3 Worker quota retirement

The existing `LedgerQuota` supports:

- `try_acquire()` at `std/mem/ledger.kova:1178`.
- `transfer_out()` at line 1197.
- `release()` at line 1211.
- `flush_unused()` at line 1232.
- `release_all()` at line 1245.

At worker retirement:

1. Verify zero active borrowers.
2. Verify zero active external writers.
3. Settle all outstanding native completions.
4. Destroy or reset scratch.
5. Explicitly release bounded backing.
6. Flush unused quota.
7. Release any remaining exclusively owned quota.
8. Verify the worker ledger reaches zero.
9. Mark the slot retired.

The worker pool must never count a retained quota as free memory.

---

# 17. Bootstrap floor — the only retained N−1 constraint

The clean target architecture has no compatibility layer.

There is one irreducible self-hosting dependency. The previous accepted compiler must understand the syntax, ownership rules, standard-library ABI and package lookup required to compile the new compiler.

## 17.1 Existing constraints

The pinned bootstrap adapter at `cmake/prepare_stage0_std.py:375–410`:

- Rewrites newer callable forms for older seeds.
- Adjusts explicit ownership behavior.
- Removes `join.kova`, `join_set.kova`, `race.kova` and `supervisor.kova` from legacy seed preparation.

The standard-library Tier-0 manifest includes `std/mem` and `std/task` at `cmake/std_bootstrap_tier0.txt:23,33`.

A directory being included in Tier-0 does not prove that every API in that directory is usable by the accepted seed.

## 17.2 Required capability probes

| Probe | Required behavior |
|---|---|
| `B01` | Fully qualified `kova.*` package resolution with multi-file packages |
| `B02` | Nested `@unique` structs and enum payload ownership |
| `B03` | Explicit `move` through `Result`, `Option` and cleanup paths |
| `B04` | `impl Drop` on linear capability guards |
| `B05` | `@no_suspend`, `@no_alloc`, `@pure` on state kernels |
| `B06` | `MemLedger`, `LedgerQuota`, `ScopeArena.with_policy()` |
| `B07` | `FrozenIsland`, `FrozenVersionSlot`, `FrozenLease` |
| `B08` | Explicit `TaskScope`, spawn permits and terminal join |
| `B09` | `CombinedBudget`, `DebtLedger` and consuming lease release |
| `B10` | Native finite worker batches |
| `B11` | Manager exit annotations and verifier contract resolution |
| `B12` | Fallible host/task initialization and completion registration APIs used by v2 |

If the accepted seed cannot compile the required closure, promote a capable seed before adopting the dependent compiler sources.

No source-level legacy driver, forwarding module, bootstrap stub or duplicate host implementation may be added to compensate.

## 17.3 Qualification gates

| Gate | Required evidence |
|---|---|
| B0 | Recorded accepted seed, source revision, standard-library revision and platform matrix |
| B1 | Feature probes pass on required seed lanes |
| B2 | Offline Stage-0 → Stage-1 compilation succeeds |
| B3 | Stage-2 and Stage-3 fixed point, plus `verify_stage2_no_stage0.py` |
| B4 | Differential compiler, CLI, daemon, lifecycle and determinism suites |
| B5 | Human-reviewed seed promotion and removal of obsolete adaptation logic |

The build must remain capable of offline bootstrap without CT-JIT, Runner, Z3 installation or executable-memory entitlement.

---

# 18. Acceptance and regression test plan

All tests in this section are proposed acceptance tests. None were run during this read-only design inspection.

## 18.1 Test layout

```text
compiler/kova/tests/
    host_lifecycle/
    request_state/
    admission/
    cancellation/
    worker_slot/
    manager_witness/
    process_supervisor/
    query_coordinator/
    daemon_singleflight/
    lsp_revision/
    test_admission/
    deterministic_execution/

tests/tooling/
    test_compiler_v2_boundaries.py
    test_compiler_v2_manifest.py
    test_compiler_v2_bootstrap_closure.py

tests/cli/
    test_compiler_v2_cli_daemon_parity.py
    test_compiler_v2_cancellation.py
    test_compiler_v2_worker_determinism.py
```

## 18.2 Host lifecycle tests

| ID | Scenario | Acceptance |
|---|---|---|
| H01 | Normal construction and teardown | Root and all five domains reach zero |
| H02 | Failure after each initialization stage | Already constructed owners unwind exactly once |
| H03 | Submit during initialization | Rejected |
| H04 | Submit after quiescence begins | Rejected |
| H05 | Repeated quiescence request | Idempotent |
| H06 | Outstanding snapshot lease during teardown | Typed pending-lease failure |
| H07 | Unresponsive native batch during shutdown | Host remains live and draining |
| H08 | Task cleanup failure | Observable terminal cleanup error |
| H09 | Duplicate provider registration | Initialization fails |
| H10 | Host destruction from its own manager worker | Rejected by execution-owner checks |
| H11 | Two independent hosts in one process | No environment, request, cache-generation or cancellation crossover |
| H12 | Repeated initialize/teardown cycle | 1,000 cycles, zero retained host resources |

## 18.3 Atomic admission fault injection

Inject failure after every provisional operation.

| Failure point | Required outcome |
|---|---|
| Invalid CPU profile | No debt issued |
| Insufficient workers | No CPU grant retained |
| Child ledger creation | No provisional owner retained |
| Combined CPU dimension | No debt issued |
| Combined worker dimension | Earlier dimensions unchanged |
| Combined memory dimension | Earlier dimensions unchanged |
| Combined timer dimension | No timer or debt retained |
| Combined queue dimension | No queue capacity retained |
| Combined cleanup dimension | No ordinary grant retained |
| Actual fixed memory charge | Combined lease completely released |
| Timer installation | Actual charge and combined lease released |
| Queue installation | Timer and earlier resources released |
| Cleanup installation | Queue and earlier resources released |
| Group installation | Cleanup and earlier resources released |
| Shared test lock unavailable | Request waits without holding local execution resources |
| Scope creation failure | No visible admitted request |
| Cancellation immediately before commit | All provisional resources released |
| Governor epoch changes before commit | Retry or typed stale-epoch rejection |
| Deadline reached during admission | Fully rolled-back expiration |

For every injected failure:

```text
post.cpu_outstanding       == pre.cpu_outstanding
post.worker_outstanding    == pre.worker_outstanding
post.memory_outstanding    == pre.memory_outstanding
post.queue_items           == pre.queue_items
post.queue_bytes           == pre.queue_bytes
post.cleanup_bytes         == pre.cleanup_bytes
post.cleanup_records       == pre.cleanup_records
post.live_groups           == pre.live_groups
post.live_timer_records    == pre.live_timer_records
post.live_shared_locks     == pre.live_shared_locks
post.execution_used_bytes  == pre.execution_used_bytes
```

For a failed `CombinedBudget.try_reserve()` preflight, verify that ticket sequences remain unchanged, matching `std/task/combined_budget.kova:63–82`.

For rollback following successful debt issuance, allow ticket sequences to advance. Outstanding debt must still return to its baseline.

## 18.4 Request-state coverage

Exercise every allowed edge and every forbidden edge of the eight-state machine.

At minimum:

```text
8 × 8 = 64 ordered state-pair checks
```

Additional race cases:

- Cancellation immediately before acquisition.
- Cancellation immediately after acquisition.
- Cancellation during snapshot publication.
- Cancellation between child permit reservation and commit.
- Cancellation before and after publication linearization.
- Double cancellation.
- Repeated terminal result retrieval.
- Shutdown during cleanup.
- Superseding revision during commit validation.
- Completion arriving after client disconnection.

Every accepted request has exactly one terminal outcome.

## 18.5 Structured concurrency stress

| ID | Workload | Gate |
|---|---|---|
| C01 | 10,000 immediately cancelled queries | Zero leaked leases, frames, slots or task permits |
| C02 | 10,000 cancellations after permit reservation | Zero double-release or missing accounting |
| C03 | 10,000 cancellations after permit commit | Every payload reaches one terminal cleanup |
| C04 | Native callback blocks for a controlled interval | Slot remains draining until callback returns |
| C05 | All OS native worker starts fail and execute inline | Correct result without peer-start deadlock |
| C06 | Native executor returns false before entry | No job marked executed |
| C07 | Randomized dependency completions | No lost wakeups or indefinitely waiting ready nodes |
| C08 | Scope join returns `UnresolvedPermit` | Resolve permits and retry join |
| C09 | Cleanup under exhausted business capacity | Reserved cleanup execution still makes progress |
| C10 | 1,000 alternating workspace revisions | Steady-state memory growth ≤32 MiB after warmup |

The cancellation and steady-state gates follow Part 1, `compiler-v2-query-mem-blueprint.md:107–108`.

## 18.6 WorkerSlot regression suite

| ID | Scenario | Expected |
|---|---|---|
| W01 | `Free(1)` → reserve → dispatch → complete | `Free(2)` |
| W02 | Reserve failure | `Free(1)` |
| W03 | Dispatch rejection after reserve | `Free(2)` after rollback |
| W04 | Cancellation after dispatch | Draining until terminal evidence |
| W05 | Stale generation completion | Rejected without mutation |
| W06 | Duplicate completion | Rejected |
| W07 | Wrong request releases slot | `WrongOwner` |
| W08 | Wrong pool identity | `WrongPool` |
| W09 | Reset with active borrower | Rejected |
| W10 | External write remains active | Rejected |
| W11 | Cleanup accounting unresolved | Rejected |
| W12 | Generation reaches maximum | Retired |
| W13 | Pool shutdown with reserved slots | Explicit abort and drain |
| W14 | Storage reset fails | Retired |
| W15 | 1,000,000 reserve/dispatch/reclaim cycles | Monotonic generations, balanced counts |
| W16 | Forced stale event from previous pool incarnation | Rejected |
| W17 | Callback cancelled before body entry | Exactly one callable cleanup |
| W18 | Delayed native completion after response timeout | No access to reused storage |

Run all positive and negative Manager witnesses in §15 as independent tests.

## 18.7 Determinism matrix

Run every workload with exactly:

```text
1 worker
4 workers
8 workers
16 workers
```

For each worker count, run:

```text
cold
warm no-op
single-leaf edit
public signature edit
layout edit
generic body edit
effect-only edit
borrow-return-provenance edit
contract edit
negative dependency introduced
negative dependency removed
```

Repeat each scenario with deterministic scheduler seeds and randomized completion delays.

Compare:

| Output | Required equivalence |
|---|---|
| Exit status | Exact |
| Normalized diagnostics | Exact ordering and content |
| Semantic query projection digests | Byte-identical |
| Export index bytes | Byte-identical |
| PIR bytes | Byte-identical |
| CGU summary bytes | Byte-identical |
| Action keys | Byte-identical |
| Artifact content digests | Byte-identical |
| Proof consumption decisions | Identical under identical proof environment |
| Final executable | Byte-identical for reproducible target configurations |
| Test discovery ordering | Identical |
| Observation semantic identifiers | Identical |

Exclude timing, worker identity, transport IDs, transient process IDs and resource counters from deterministic comparisons.

For targets containing unavoidable platform-generated nondeterminism, compare normalized executable sections using a documented, narrowly scoped normalization rule.

Resource pressure may change execution time or produce a typed admission failure. Any successful execution must produce the same semantic output.

## 18.8 CLI versus daemon parity

Use identical source trees, invocation options, environment snapshots, target descriptions and compiler identities.

| Case | CLI and daemon expectation |
|---|---|
| `check` | Identical diagnostics and semantic keys |
| `build` | Identical output identity |
| `run` | Identical program arguments and exit status |
| `test` | Identical selection, ordering and outcomes |
| `verify` | Identical proof classifications under the same solver environment |
| `fmt` | Identical output bytes |
| `lint` | Identical facts and fixes |
| `query` | Identical schema and result |
| Relative input paths | Resolve against request cwd |
| Explicit target | Overrides environment identically |
| Explicit CPU | Overrides manifest identically |
| Missing environment variable | Uses the same documented default |
| Differing daemon startup environment | No semantic crossover |
| Concurrent contradictory configurations | No cross-request mutation |
| Invalid option | Identical error code and argument location |
| Compiler digest mismatch | Daemon rejects before execution |
| Cache disabled | No persistent result publication |

Include a regression involving simultaneous requests with different:

```text
KOVA_TARGET
KOVA_STD_DIR
KOVA_REQUIRE_TYPE_OPENNESS
KOVA_CORO_MODE
KOVA_OPT_REMARKS
KOVA_THINLTO
KOVA_CGU_COUNT
KOVA_GLOBAL_CACHE_DIR
```

Start at least 100 pairs of conflicting requests under concurrent execution. No request may observe another request's values.

## 18.9 Daemon singleflight tests

| ID | Arrangement | Expected result |
|---|---|---|
| F01 | 32 equivalent checks | One producer execution, 32 independent responses |
| F02 | First subscriber disconnects | Remaining subscribers complete |
| F03 | One follower cancels | Producer remains active |
| F04 | Last subscriber cancels | Producer cancellation initiated |
| F05 | Last cancellation races new subscriber | One valid linearization, no orphan producer |
| F06 | Different semantic configuration | Independent flights |
| F07 | Different revision | Independent flights |
| F08 | Different presentation format with equivalent semantic demand | Share semantic computation, render independently |
| F09 | Slow response subscriber | Other responses complete independently |
| F10 | Producer failure | All attached subscribers receive equivalent failure |
| F11 | Cancelled flight receives stale completion | No subsequent flight mutation |
| F12 | All subscribers disconnect during blocking native work | Flight remains charged until quiescent |

## 18.10 LSP revision tests

- Queue 32 explicit requests and reject the 33rd according to the configured overload policy.
- Independently test the 128 MiB aggregate queue ceiling.
- Submit 1,000 rapid document revisions.
- Delay the earliest revision until after the latest diagnostic completion.
- Assert that no stale diagnostic is written.
- Submit continuous foreground traffic while background analysis remains pending.
- Verify the three-active-diagnostic fairness rule.
- Cancel a running foreground request through `$/cancelRequest`.
- Verify exactly one cancellation response.
- Force `FrozenVersionSlot.publish()` to return `BudgetBackpressure`.
- Verify coalescing, cancellation and retry without leaked versions.
- Run a one-worker configuration and verify eventual diagnostic progress.

## 18.11 External process tests

| Test | Required evidence |
|---|---|
| Z3 exits normally | Exactly one reap and validated verdict |
| Z3 exceeds 4 MiB | Typed output-limit error, no proof authority |
| Z3 ignores graceful termination | Kill escalation and confirmed reap |
| Child inherits a pipe into a descendant | No premature quiescence |
| LLD loses protocol synchronization | Worker generation retired |
| LLD exceeds RSS threshold | Worker recycled |
| LLVM fails after partial output | Staged output removed, previous manifest preserved |
| CT sandbox unavailable | No native user execution |
| CT invocation cancellation | Scrub acknowledgment or worker retirement |
| CT stale generation | Result rejected |
| Runner executes twice | Distinct clean process generations |
| Runner remains alive after client timeout | Request remains supervised and charged |
| OS process ID reused | Birth identity prevents stale operation |
| Child spawn failure | No phantom process or grant retained |

## 18.12 Boundary audit fixtures

Create temporary test repositories representing the following cases.

| Fixture | Expected |
|---|---|
| `L0 core → L9 compiler` | `K2B005` |
| `query.runtime → sema` | `K2B012` |
| `query.runtime → backend.llvm` | `K2B012` |
| `sema → ctjit` | `K2B013` |
| `pir → verify` | `K2B014` |
| `verify → pir` | `K2B014` |
| `syntax → diag.render` | `K2B015` |
| `backend.aarch64 → backend.x86_64` | `K2B006` |
| Unknown package | `K2B004` |
| Unauthorized package directory | `K2B002` |
| Root `.kova` file | `K2B001` |
| `import stage1.storage.vec` | `K2B009` |
| Old `kova_s1.kova` entry | `K2B001`, `K2B023` |
| Import-only facade | `K2B010` |
| Argument-preserving compatibility wrapper | `K2B011` |
| Aliased ambient environment access | `K2B016` |
| `keel_rt_set_env` mutation | `K2B017` |
| `keel_rt_host_set_args` mutation | `K2B017` |
| Mutable process-global compiler state | `K2B018` |
| External process spawn in semantic provider | `K2B019` |
| Production import of tests | `K2B020` |
| Compiler links JIT bridge | `K2B021` |
| ISA `exec_mem` imported by compiler | `K2B022` |
| Missing required verification module | `K2B024` |
| Dependency cycle involving three packages | `K2B007` |
| Fake imports embedded in comments or literals | Accepted |
| Multiline selective import | Correctly resolved |
| `pub import` or lazy import | Subject to the same checks |
| Unknown manually added bridge file | `K2B025` |
| Manifest membership changes under depfile mode | Membership hash changes |

Every rejection contains the rule ID, source path, source line, importer and target when applicable.

---

# 19. Implementation decomposition and release gates

The implementation should be reviewed as narrow checkpoints on the breaking-upgrade branch. Intermediate checkpoints may require companion changes before the branch builds. The integrated target contains only the new architecture.

| Checkpoint | Implementation scope | Required review evidence |
|---|---|---|
| SDD01-01 | Package manifest, exact resolver and audit rules | Complete inventory reconciliation and negative fixtures |
| SDD01-02 | Physical package extraction and deletion of forwarding modules | Zero root files and zero legacy imports |
| SDD01-03 | CMake executable closures and native bridge separation | Exact source membership and entry-point audit |
| SDD01-04 | Core identities, immutable configuration and typed commands | Parser normalization and configuration precedence tests |
| SDD01-05 | Capability injection and CompilerHost lifecycle | Initialization fault injection and root-zero destruction |
| SDD01-06 | Governor and atomic budget transactions | Every admission rollback fault point |
| SDD01-07 | RequestScope, snapshot pins and publication transaction | Full state-transition and commit-race coverage |
| SDD01-08 | WorkerSlot state kernels and Manager witnesses | Positive and negative authority traces |
| SDD01-09 | Finite native batches and query coordinator | No polling worker loop and deterministic result ordering |
| SDD01-10 | ProcessSupervisor and isolated workers | Reap, reset, timeout and confinement evidence |
| SDD01-11 | Daemon RPC scopes and shared flights | Independent subscriber cancellation |
| SDD01-12 | LSP lanes and superseding | No stale publication and bounded queues |
| SDD01-13 | Test admission and G08 integration | Cancellable acquisition and separate clocks |
| SDD01-14 | Bootstrap and differential qualification | B0–B5 and complete regression evidence |

Each checkpoint receives a narrowly scoped Conventional Commit. No implementation checkpoint introduces a forwarding compatibility package.

## 19.1 Final acceptance checklist

SDD-01 is implemented only when all of the following hold.

### Physical architecture

- [ ] All 228 original root files have exactly one migration disposition.
- [ ] All 26 original directories have been classified.
- [ ] Zero root-level `compiler/*.kova` files remain.
- [ ] Zero legacy compiler package declarations remain.
- [ ] Zero forwarding facades remain.
- [ ] Exactly one compiler command dispatcher exists.
- [ ] All package edges satisfy the matrix and four inversions.
- [ ] All executable source closures are explicit and validated.

### Host and request lifecycle

- [ ] One immutable configuration resolver serves CLI, daemon and LSP.
- [ ] No compiler request mutates the process environment, argv or cwd.
- [ ] Every accepted command owns a RequestScope.
- [ ] Every admission dimension participates in the transaction.
- [ ] Every admission failure releases all provisional resources.
- [ ] Every request reaches one terminal outcome.
- [ ] Every retiring memory domain reaches zero.

### Concurrency and cancellation

- [ ] No dynamic DAG worker sleep loop remains.
- [ ] No native callback depends on a peer starting.
- [ ] No scope finishes with unresolved permits.
- [ ] Every external process has a unique supervision owner.
- [ ] No timeout is treated as proof of quiescence.
- [ ] No stale LSP diagnostic is emitted.
- [ ] No follower cancellation incorrectly aborts shared work.

### Worker ownership

- [ ] Reservation failure and dispatch failure have distinct witnesses.
- [ ] No stale-generation completion mutates a live generation.
- [ ] No storage reset occurs while a borrower or external writer remains.
- [ ] All slot transitions are allocation-free and non-suspending.
- [ ] Generation exhaustion retires the slot.
- [ ] Existing Manager handoff and drop-quiescence checkers accept all positive traces and reject all negative traces.

### Regression qualification

- [ ] Determinism passes at 1, 4, 8 and 16 workers.
- [ ] CLI and daemon semantic parity passes.
- [ ] 10,000 cancelled requests leak zero leases, permits and frames.
- [ ] 1,000 alternating edits remain within the specified steady-state growth limit.
- [ ] Offline bootstrap passes.
- [ ] Stage-2/Stage-3 fixed point passes.
- [ ] No JIT capability enters the compiler executable.

---

# 20. Final design decision

**Kova Compiler v2 has one composition root, one immutable invocation model, one admission transaction, one request lifecycle, and one generation-checked worker release protocol.**

The central release condition is:

```text
StorageReusable(request, slot, generation)
    ⇔
       task_admission_closed
    ∧  unresolved_permits == 0
    ∧  child_join_observed
    ∧  native_batch_returned
    ∧  external_operations_quiescent
    ∧  external_write_pins == 0
    ∧  active_borrowers == 0
    ∧  publication_transaction_closed
    ∧  result_ownership_resolved
    ∧  scratch_reset
    ∧  accounting_settled
    ∧  generation_matches
```

No timeout, cancellation notification, worker completion message, expired deadline or client disconnection independently satisfies this condition.

The principal new runtime dependencies are fallible task-manager and task-scope construction, event-driven scope-drain notification, allocation-fallible combined reservation planning, explicit child-process environments, and process-tree quiescence reporting. These are proposed additions identified during inspection and require implementation and bootstrap qualification.

The repository remains unchanged.