# Kova Compiler v2 — Query Engine, `MemManager` & Native Build Pipeline Blueprint (Part 1)

- **Status**: Approved Architectural Direction (`0.5.3 P0` → `0.5.4 Core` → `0.5.5 Full`)
- **Baseline HEAD**: `feat/0.5.3-integration @ 966db69f2` (`compiler/` 399,692 LOC; `std/mem/` 8,891 LOC)
- **Scope**: Core performance, incremental query architecture, `std/mem` tiered memory ownership, indexed package metadata (`PkgExportIndex`), summary-driven backend planning (`CguPlanSummary`), and staged linker evolution.
- **Companion Document**: Part 2 (`docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md`, in design) covers the full-compiler module topology, remaining subsystems (Driver/Daemon/LSP, Frontend, Semantic Engine, Mid-End IR, Verify/Z3, Diagnostics/Obs, Unified Backend, Pkg/Workspace, Bootstrap Ratchet), Module/Feature/Object lifecycles, and Kova language-feature dogfooding.

---

## 1. Executive Verdict

Kova does **not** need a greenfield frontend rewrite: its indexed `AstArena`, `TypedHir`, ownership/borrow/effect models, `QueryDb` red-green foundation, `CBPIR v1`, and `Direct Native` backends are strong assets.

The root architectural flaw is **pipeline-layering and ownership mismatch**:
- Kova implemented package-level incremental caching, yet **memory ownership**, **cross-package export materialization**, **semantic body execution**, and **pre-cache backend planning** still behave like a whole-program batch compiler.
- On the 20-package B10 benchmark (Apple M2 Max, baseline before U8), Kova spent **243.0 ms even with 0 CGUs compiled** (60.8% of the 400.0 ms Direct cold build): `73.3 ms` in pre-cache CGU/ABI/reachability prep, `58.8 ms` in native linking, and `~111 ms` in startup/executable hashing/cache hydration.
- Meanwhile, `Direct Native` already compiles CGUs **2.8× faster than LLVM `-O0`** (~7.5 ms vs ~21 ms per CGU), proving that backend codegen speed is masked by architectural orchestration overhead.

### Two Core Architectural Axes (Jointly Required)
1. **Demand-Driven Query Engine (`QueryDb v2`)**: Evolve from 5 coarse file/package queries to a hybrid engine (package index + `DefId` definition queries + SCC effect fixed-point + CGU summary queries) with 13 independent Early-Cutoff semantic projections. Keep tight local passes (lexing, unification, regalloc, isel) as zero-query data-oriented loops.
2. **Kova-Native `MemManager` Tiered Memory Architecture**: Strictly separate **published immutable query results** from **ephemeral execution scratch** using `std/mem` (`MemLedger`, `FrozenVersionSlot`, `BudgetArenaMgr`, `MutIsland → FrozenIsland`, `ScopeArena`, `BoundedArena`, `ObjectPool`, `LedgerQuota`). Never force geometrically resizing mutable containers into bump arenas.

---

## 2. Source-Verified Root Causes (Baseline `966db69f2`)

1. **Per-invocation compiler executable full-read hashing**: `compiler/kova_query_build.kova:5919-5927` reads and hashes the entire ~45 MB `kova` binary before top-level no-op lookup. *(Addressed in Track U8 via racy-clean guarded stamp cache.)*
2. **Pre-cache whole-program CGU preparation (73.3 ms at 22/22 hits)**: `compiler/kova_query_build.kova:3853-4155`, `compiler/pir/abi_consistency_gate.kova:146-181`, and `compiler/pir/cbpir_cgu.kova:982-1015` validate CBPIR, compute whole-program reachability, owner digests, partitions, ABI opcode scans, and shard digests **before** probing the object CAS.
3. **Eager transitive export copying & $O(P^2)$ lookup initialization**: `compiler/kova_query_dag.kova:1281-1336`, `compiler/kova_hir_pool.kova:2635-2722`, and `compiler/kova_hir_resolve_exports.kova:3794-3895` allocate `shared.pkg_count`-sized HIR lookup vectors per recomputed package (`502,002` entries at 500 packages) and eagerly merge/hydrate all transitive ancestor `PkgExports` (`7,683` consumer-ancestor pairs, `245,856` public function records at 500 packages — **83.5×** growth from 20 packages).
4. **Telemetry-only function-level recheck**: `compiler/kova_query_dag.kova:1153-1167` sets `rechecked_fns` from `body_changed_fns` *after* lowering the whole package into `TypedHir` and walking all bodies in `kova_hir_check.kova` and `kova_hir_borrow.kova`.
5. **Direct Native still initializes LLVM `TargetMachine` & spawns subprocess LLD on link**: `compiler/kova_query_build.kova:2925-2931` calls `lil_cgu_open` even when all CGUs came from Direct, and `compiler/llvm_lower_link.kova:395-445` / `compiler/llvm_worker.kova:114-135` spawn `__internal_llvm_worker` by default, reloading the bridge library in a fresh process.
6. **Arena geometric-growth retention & serialize-to-detach workaround**: `runtime/native/rt_collections.c:139-180` leaves superseded buffers inside `ArenaMgr` on geometric doubling (up to 2–4× live payload); `compiler/kova_query_dag.kova:1395-1426` clones, encodes to bytes, and decodes `PkgExports` into a new arena solely to detach HIR lifetime; `compiler/driver_daemon_query.kova:59-96` cannot reset worker arenas while `QueryDb` holds worker-backed AST/HIR/exports.
7. **Byte-at-a-time emission & repeated Direct instruction decoding**: `cbpir_append_u32` (`compiler/pir/cbpir_format.kova:893-915`), `arm64_isa.kova:222-234`, and `arm64_obj.kova:36-55` emit 4-byte words byte-by-byte through FFI; Direct decodes each function's CBPIR instruction stream across 6 separate passes.
8. **Distorted phase telemetry**: `compiler/kova_query_build.kova:6185-6188, 6280-6309` assigns the same capped `bounded_frontend` value to both `parse_collect_us` and `sema_emit_kir_us`, and runs `hydrate_db_from_cache()` before starting the DAG timer.

---

## 3. Comparative Synthesis: Rust, Zig, Go & Kova

| Axis | Rust (`rustc` / Salsa) | Zig (Stage 2) | Go (`cmd/compile` / `cmd/go` / `cmd/link`) | Kova Target (`Compiler v2`) |
|---|---|---|---|---|
| **IR & Layout** | `TyCtxt`, interned types, HIR/MIR, arena refs | `ZIR`/`AIR`, `MultiArrayList` SoA, `u32` indices, `InternPool` | Unified IR, typed IR, SSA | Compact immutable def records, structural hash-consed `InternPool`, function-level in-memory PIR |
| **Memory Lifetimes** | `TypedArena<'tcx>`, `DroplessArena`, worker arenas | Explicit allocator ownership, disposable per-fn `AIR` | GC heap + reusable `ssa.Cache` | 5-tier `std/mem` (`MemLedger`, `FrozenIsland`, `ScopeArena`, `BoundedArena`, `ObjectPool`) |
| **Incrementality** | Demand-driven `DefId` providers, `DepGraph` Red-Green + Early Cutoff | Analysis-unit deps, ZIR hashing, explicit negative deps | Package action IDs + `$GOCACHE` | Hybrid `QueryDb v2` (`PkgExportIndex` + `DefId` queries + 13 independent semantic projections + negative deps) |
| **Export Metadata** | Lazy `.rmeta` offset tables | Source/`ZIR` + `InternPool` | **`pkgbits`** indexed binary elements + relocations | **`PkgExportIndex`** (Indexed KQEX with relocations & lazy per-item decoding) |
| **Semantics** | Borrowck, coherence, monomorphization | Comptime specialization | Simple typecheck + generic shapes/dicts | Ownership, borrow projections, 5D effect SCCs, coherence, CT-JIT comptime, Z3 contracts/PCO |
| **Backend & Linker** | LLVM (+ Cranelift opt-in), `lld`/`mold`/`wild` | Fast native Debug backend + LLVM Release; format-specific incremental linkers | Multi-pass native SSA + `cmd/link` (internal/external) | Direct Native default for eligible Debug + LLVM Release; persistent `libkova_lld_bridge` (0.5.4) → gated pure-Kova incremental linker (0.5.5+) |

- **Steal from Rust**: `DefId` demand-driven providers, ordered dynamic dependency recording, `verified_at`/`changed_at` backdating, projection-level early cutoff, lazy metadata. *Avoid*: session-wide arena lifetimes in a daemon, using unstable `u32` IDs as persistent keys, queries inside tight inner loops.
- **Steal from Zig**: Structural `InternPool` (no String-keyed type maps), short-lived per-function analyzed IR, explicit negative/namespace dependencies, fast native Debug backend, incremental linker atom/relocation model. *Avoid*: unbounded single global pool in daemon, redundant IR layers, gating compiler releases on immature 3-platform custom linkers.
- **Steal from Go**: `pkgbits` randomly-accessible indexed binary export format with relocations, strict Action-Key vs Content-Digest separation, worker-local reusable caches, internal/external dual-mode linker fallback. *Avoid*: package-only semantic granularity, GC-managed compiler heap, assuming signatures capture all caller-visible semantics.

---

## 4. Target Architecture: Kova Compiler v2

### 4.1 Fundamental Invariant
> **Every published query result must have an explicit, immutable owner whose lifetime is completely independent of the worker and scratch arena that computed it.**

### 4.2 Five-Tier `MemManager` Architecture (8-Worker Debug Reference Budget: 384 MiB Soft / 512 MiB Hard)

| Tier | Scope | `std/mem` Primitives | Ownership & Reclamation Policy | Soft / Hard |
|---|---|---|---|---:|
| **T0** | Process / Daemon Root | `MemLedger.root_with_soft()`, `FrozenVersionSlot`, selective `EpochDomain` | Process-owned root; bounded snapshot publication with backpressure (coalesce/cancel/wait); transitive `EpochDomain` payloads charged explicitly | 32 / 48 MiB |
| **T1** | Shared Structural `InternPool` | `BudgetArenaMgr` (1–4 MiB immutable byte/row segments) + owned reclaimable hash tables + `PagePool` (evictable metadata) | Separate immutable segments from mutable hash indices; local inference vars & manager evidence stay out of global pool; generation rotation in daemon | 64 / 96 MiB |
| **T2** | Immutable Package Artifacts & Facts | `MutIsland` → `FrozenIsland` (freeze-on-publish) + immutable owned bytes | Exclusive construction → range/ownership validation → freeze to refcounted read-only island (**zero in-process encode/decode detachment**); charge backing explicitly to `MemLedger`; external RAII owners for `Drop`/FD resources | 160 / 224 MiB |
| **T3** | Per-Function / Per-Query Scratch | `std.mem.ScopeArena` (`RetainPolicy.FirstChunkOnly` via `MemLedger.with_scope()`) + `BoundedArena` (Direct / CT-JIT) | Constant-time ordinary cursor reset after compact result promotion; oversized functions receive explicit temporary grant | 64 / 96 MiB (8–12 MiB/worker) |
| **T4** | Worker-Local Reusable State | `ObjectPool[T]`, `LedgerQuota`, reusable typed arrays & `ScopeArena` frames | Distinct scratch frame per nested query; never hold scratch pointers across suspension; pressure-driven retention (`Normal` / `Soft` / `High` / `Hard`) | 32 / 48 MiB |

- **Container Strategy (fixing `rt_collections.c` arena growth retention)**:
  1. Known final size → single `DomainVec.with_capacity(n)`.
  2. Unknown append-only size → segmented chunked builder + optional single compact freeze.
  3. Long-lived mutable/resizable tables → owned RAII containers outside bump arenas.
- **Unifying `stage1.storage.region.ScopeArena` and `std.mem.ScopeArena`**: Retain `compiler/storage/region.kova` as the policy facade (preserving `check_compiler_mem_hygiene.py`, `check_arch_ratchet.py`, and bootstrap compatibility) and route new scratch providers to `std.mem.ScopeArena.step()` / `BoundedArena` by `CompilerRegionKind`.

### 4.3 `QueryDb v2` & Kova Semantic Soundness Protocol
- **Two-Stage Package Publication** (prevents `pkg_export_index ↔ def_sig ↔ def_facts` cycles):
  1. `pkg_export_index(PkgId)` publishes names, visibility, declared shapes, generics, bounds, and unresolved references.
  2. Semantic records (`def_facts`, inferred effects, borrow projections, layouts, templates) are addressed lazily by element index.
- **Stable Persistent Keys**: Separate session `u32` IDs (`DefId`, `SymId`, `TypeId`) from durable body-free `StablePkgKey`, `StableDefKey`, and `InstanceKey`.
- **13 Independent Early-Cutoff Projections**: `NameSetDigest`, `SignatureDigest`, `LayoutDigest`, `OwnershipDigest`, `BorrowDigest`, `EffectDigest`, `TemplateDigest`, `ImplSetDigest`, `ContractDigest`, `ProofDigest`, `BodyDigest`, `CodegenDigest`, `DebugDigest`.
- **Six Kova-Specific Soundness Rules**:
  1. **Inferred Effects**: Recompute affected recursive call SCCs from fresh seeds (never monotonically OR-ing onto stale effect bits when edges are removed).
  2. **Borrow Projections & Drop Quiescence**: Track return provenance, keepalive, invalidation, suspension constraints, and normal/error/cancel cleanup obligations in `BorrowProjection` so body edits changing returned-view provenance always invalidate callers.
  3. **Generics**: `instantiate(StableDefKey, TypeArgs, ComptimeArgs, EffectArgs, ImplEvidence)` tracks template body, layouts, impl evidence, and shared-instance ownership.
  4. **Coherence & Negative Dependencies**: Bucket by `(TraitKey, ReceiverHead)` and record negative lookup edges so adding a previously missing method/impl invalidates fallback/error queries.
  5. **Comptime & CT-JIT**: Reuse `compiler/comptime/{execution,result_cache,read_set}.kova` (with negative read sets) as a query provider; preserve `BoundedArena` scrubbed reset and never leak process-local JIT addresses into keys.
  6. **Contracts & Z3 PCO**: Bind `pco_plan` to full proof environment (compiler/solver version, layout, trusted FFI, policy); fail closed (retain runtime checks or emit required diagnostic) on any missing/stale/corrupt proof.

### 4.4 `PkgExportIndex` & `CguPlanSummary`
- **`PkgExportIndex` (Indexed KQEX)**: Versioned header + `SectionDirectory` + `ElementEndOffsets` + `NameLookupIndex` + element-local relocations across strings, nominals, types, signatures, constants, layout/ownership/borrow/effect facts, traits/impls, templates, comptime, contracts, and codegen refs. Preserves provenance checks (`verified_std_mem` is never self-declared by serialized artifacts) and upgrades `KSYS1` sysroot modules to lazy decode.
- **`CguPlanSummary`**: Persisted per-package summary of definitions, symbol table, code digests, all Kova reachability roots/edges (entry, tests, exports, obs descriptors, vtable targets, TLS destructors, coroutine helpers, address-taken/closure/spawn), ABI fingerprints, shared monomorphization ownership, proof consumption digests, and object content refs. Incremental builds run reachability and CGU key computation on summaries → probe object CAS first → materialize PIR only for misses.

### 4.5 Backend & Linker Strategy
- **Direct Native**: Fuse the 6 per-function CBPIR scans into one reusable analysis pass, replace byte-at-a-time writers with checked bulk word writers, borrow validated string-table views, move `arm64_regalloc` state to fixed structs, and advance toward Direct-by-default for eligible Debug builds after parity qualification.
- **Linker**:
  1. **0.5.4 (Options A + B)**: Extract lightweight `LinkTarget` (eliminating `lil_cgu_open` / LLVM `TargetMachine` creation during native linking), split `libkova_lld_bridge` from `libkova_llvm_codegen_bridge`, and run a bounded persistent isolated LLD worker (with `lldMain` reentry checks and RSS/error recycling).
  2. **0.5.5+ (Option C, Gated)**: Build a constrained pure-Kova incremental development linker (reusing `opt/elf64_direct_writer.kova`, `opt/coff_x86_64_writer.kova`, `dev_cache/macho_adhoc_codesign.kova`, and Stage-1-safe `kova_isa` L1 fixups — keeping L3 `x/isa/linker.kova` outside Stage-1) with per-platform enablement gates (macOS ARM64 → ELF64 → COFF/PE) and 100% fallback to LLD on any unsupported edit.

---

## 5. Staged Evolution Roadmap & Hard Gates

| Phase | Effort | Key Deliverables | Hard Acceptance Gates |
|---|---:|---|---|
| **0.5.3 P0** | 4–8 eng-wks | Accurate timing attribution + real execution counters (`body_typecheck_executions`, `export_rows_copied`, `reachability_instruction_visits`, `llvm_target_machines_created`); pre-size hot merge tables; U8 portable Final-Binary CAS + stamp-cached digests; checked bulk word writers (CBPIR / AArch64 / Mach-O); link subphase instrumentation | Zero redundant compiler/archive/object rehashes; zero LLVM bridge load on portable final restores; Direct CGU median `≤ 4–5 ms`; B10 ABI-sensitive root-layout oracle + process-tree RSS measurement added |
| **0.5.4 Core** | 70–114 eng-wks (`M1–M12`) | `MemLedger` facade + worker scratch + segmented builders; structural `InternPool` + stable keys; `FrozenIsland` zero-serialize publication; `PkgExportIndex` (zero `merge_from`); `QueryDb v2` + `DefId` semantic providers + 6 Kova soundness protocols; function PIR + `CguPlanSummary`; Direct fast path (`2–3 ms`/CGU); `libkova_lld_bridge` + persistent LLD worker | **20-pkg B10**: leaf edit `≤ 90–120 ms`, worktree2 `≤ 30–55 ms`, cold `≤ 230–320 ms`; **500-pkg B10**: leaf edit `≤ 400 ms`, peak process-tree RSS `≤ 1,536 MiB` (cold) / `≤ 768 MiB` (leaf); **Mechanism**: `body_typecheck_executions == 1` on leaf edit, `PkgExports.merge_from == 0`, `reachability_instruction_visits == 0` on all-hit CAS, `llvm_target_machines_created == 0` on Direct build, 19-mutation clean-vs-incremental parity suite 100% PASS |
| **0.5.5 Full** | 61–106 eng-wks (`D1–D8`) | Persistent daemon snapshots & persistent def depgraph; Direct-by-default for validated Debug targets; platform-gated pure-Kova incremental linker (Mach-O ARM64 → ELF64 → COFF/PE) | **500-pkg B10**: leaf edit `≤ 150 ms` (daemon), no-op `≤ 25 ms`, peak RSS `≤ 1,024 MiB` (cold) / `≤ 512 MiB` (leaf); warm incremental link `≤ 10 ms`; 1,000 alternating edits `≤ 32 MiB` steady-state growth; 10,000 cancelled queries zero leaked leases/frames |

---

## 6. Executive Decision Table (Approved)

| # | Area | DO | DO NOT | Target |
|---:|---|---|---|---|
| **1** | Semantic Engine | Evolve `QueryDb` into `DefId`-level demand-driven engine with package/SCC coordination | Stack more coarse package-cache layers | 0.5.4 |
| **2** | Memory | Make `std/mem` the compiler's lifetime, accounting, and reclamation foundation | Put resizable mutable containers into bump arenas | 0.5.3–0.5.4 |
| **3** | Publication | Build independently owned artifacts and freeze to `FrozenIsland` | Use encode/decode serialization for in-process ownership detachment | 0.5.4 |
| **4** | Export Metadata | Adopt Go `pkgbits`-inspired `PkgExportIndex` with relocations & lazy decode | Eagerly merge transitive dependency exports per consumer | 0.5.4 |
| **5** | Backend Planning | Persist `CguPlanSummary` and probe CAS before PIR materialization | Walk full instruction tables before object cache lookup | 0.5.4 |
| **6** | Codegen | Advance Direct Native to default for eligible Debug builds after parity gates | Drop LLVM optimization or weaken unsupported configs | 0.5.4–0.5.5 |
| **7** | Linking | Remove parent `TargetMachine` creation, split `libkova_lld_bridge`, reuse LLD worker, then gate pure-Kova incremental linker | Assume all link time is `dlopen` or block release on 3-format linker rewrite | 0.5.3–0.5.5 |
| **8** | Verification | Gate every milestone on real execution counters, 19-mutation parity, and process-tree RSS | Declare victory from cache-hit % or telemetry-only `rechecked_fns` | All |
