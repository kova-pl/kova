# Kova Compiler v2 — Holistic Architecture, Language-Feature Dogfooding & Daemon JIT Blueprint (Part 2)

- **Status**: Proposed for Architecture Approval (`0.5.3 P0` → `0.5.4 Core` → `0.5.5 Full`)
- **Baseline HEAD**: `feat/0.5.3-integration @ 5f13ed302` (`compiler/` 518 `.kova` files / 384,567 LOC; 399,692 LOC incl. C/C++ bridge; flat root 228 `.kova` files / 216,212 LOC = 54%)
- **Companion Document**: Builds seamlessly on approved [Part 1 — Query Engine, MemManager & Native Build Pipeline](compiler-v2-query-mem-blueprint.md). Part 1 decisions (`QueryDb v2`, 5-tier `std/mem` T0–T4 memory architecture, `PkgExportIndex`, `CguPlanSummary`, Direct Native, and staged linker evolution) remain locked.
- **Scope**: All remaining 9 compiler subsystems, the **Module → Feature → Object** three-axis lifecycle spine, the **Kova Language-Feature Dogfooding Charter** with `N-1` bootstrap ratchet, **Daemon Isolated JIT Execution Services (Warm CT-JIT + Pre-Warmed Runner JIT-Link)**, and **Compiler Self-Specialization (`KPGO + ThinLTO + comptime` vs Compiler-Self-JIT)**.

---

## 1. Three Permanent Architectural Invariants

Part 1 defined *how compiler results are demanded, stored, reused, and emitted*. Part 2 defines *who owns the computation, which capabilities authorize it, how objects evolve, and when resources may safely disappear*:

1. **Modules own capabilities**: Dependencies are explicit, strictly acyclic (`L0 → L9`), and injected through stable facades — zero ambient mutable globals.
2. **Features own execution**: Every compiler request (`build`, `check`, `test`, `verify`, `run`, `daemon`, `lsp`, `fmt`, `lint`, `pkg`) executes under a unified `@unique RequestScope` with a pinned snapshot, a `MemLedger` + `ProgressBudget`, structured cancellation (`TaskScope`), deterministic output ordering, and a publication transaction.
3. **Objects own lifetimes**: Every published result has independent immutable ownership (`FrozenIsland` / owned immutable bytes); every temporary workspace has deterministic reclamation (`ScopeArena` / `BoundedArena`); every external operation (LLVM, LLD, Z3, CT worker, Runner child) establishes explicit **quiescence** before storage or slot reuse.

---

## 2. Kova Language-Feature Dogfooding Charter ("语言特性的第一试验场")

> **Policy**: Every significant Kova language capability must earn a real compiler use case, a negative conformance test, an `N-1` bootstrap probe record, and an objective engineering payoff (eliminated hazard, lower RSS/latency, or deleted boilerplate) before broad compiler adoption. The compiler receives **zero privileged exemptions** from ownership, effect, callback, or verification rules.

### Bootstrap Readiness Tiers (Independent of Part 1's T0–T4 Memory Tiers)
- **Tier 0** (`0.5.3 P0` / `0.5.4`): Established constructs safe under existing bootstrap gates (`@unique`, `move`, `impl Drop`, borrowed `[]T`, `defer`, `with (mem: ...)`, `@pure`, `@no_alloc`, `@no_suspend`, `@effects_of` established forms, exhaustive `enum`/`match`, `Result`/`Option`, `@requires`/`@ensures`, bounded `std.obs`).
- **Tier 1** (`0.5.4+`): Requires explicit `N-1` probes / runtime qualification (`ScopeArena.step()` with explicit `FirstChunkOnly`, `BoundedArena`, `MemLedger`/`LedgerQuota`, `MutIsland→FrozenIsland`, `FrozenVersionSlot`, `ObjectPool`/`GenHandle`, `@no_io`/`@no_panic`, `@scoped`, `TaskScope`/`JoinHandle`/`JoinSet`/`select`/`race`, RFC 0052 combined budgets, `@invariant`/`@ghost`/`@spec` + `kova verify` kernels, `@state_machine`, `const fn`/`comptime`/`@derive`).
- **Tier 2** (`0.5.5+`): Requires additional maturity/isolation (`EpochDomain` selective adoption, Manager-PCO compiler-wide promotion, optional CT-JIT acceleration, self-hosted schema generator).

### Key Verified Stdlib & Language Semantics Guardrails
- `FrozenIsland` reclaims arena backing **without running `Root::drop`** (`std/mem/mem.kova:348-354, 497-501`) → keep FD/external RAII owners outside island roots.
- `ScopeArena.new()` defaults to `Adaptive` retention, not `FirstChunkOnly` (`std/mem/scope_arena.kova:395-419`) → select `FirstChunkOnly` explicitly under `MemLedger.with_scope()`.
- `FrozenVersionSlot.publish()` enforces bounded retired generations and can return `BudgetBackpressure` (`std/mem/frozen_version_slot.kova:262-315`) → daemon must coalesce/cancel/wait, never assume infinite snapshots.
- Ambient `with (task: ...)` is retired (`compiler/kova_hir_check_expr.kova:2453`) → pass `TaskScope` explicitly; `TaskScope.join()` can return `UnresolvedPermit`; `JoinHandle` drop requests cooperative cancellation without synchronous join (`std/task/join.kova:635-651`).
- `@no_suspend` allows blocking OS calls; `@no_panic` has acknowledged div/rem coverage gaps (`docs/architecture/effects-5d-coverage.md:65-94`); `@effects_of` requires named callable params in first 16 params and non-escaping (`docs/annotations.md:134-155`).
- `cmake/prepare_stage0_std.py:375-410` strips `join.kova`/`join_set.kova`/`race.kova`/`supervisor.kova` on legacy seed adaptation → qualify every `std.task` import against all required bootstrap lanes.

### Feature → First Compiler Proving Ground Matrix (Highlights)

| Feature Family | First Proving Ground | Objective Payoff | Anti-Pattern to Avoid | Tier |
|---|---|---|---|---|
| `@unique` / `move` / `Drop` / Quiescence | `RequestScope`, `WorkerSlot`, `ObjUnit`, `Z3ProcessHandle`, `ArtifactLease` | Eliminate double-close, leaked handles, premature slot reuse | Making every AST node or `u32` ID `@unique` | 0–1 |
| `std/mem` (`MemLedger`, `FrozenIsland`, `ScopeArena`, `BoundedArena`, `ObjectPool`) | T0–T4 memory architecture (Part 1), per-body sema/borrow/PIR scratch, worker slots | Bound RSS, O(1) ordinary scratch reset, eliminate serialize-to-detach | Putting resizable `DomainVec`/`DomainMap` inside bump arenas | 1 |
| 5D Effects (`@pure`, `@no_alloc`, `@no_suspend`, `@effects_of`) | CBPIR range checks, ISA fixups, lock-held state transitions, sort/visit helpers | Statically block hot-loop allocs and lock-held suspensions | Annotating `Vec.push` builders `@no_alloc` | 0–1 |
| Structured Concurrency (`TaskScope`, `JoinSet`, `select`/`race`, RFC 0052) | Verify batches, LSP/Daemon RPC scopes, test supervision, query coordinator | Explicit parent ownership, instant cancellation on supersede, bounded admission | Replacing finite CPU `native_workers` batches with coroutines; treating timeout as quiescence | 1 |
| Contracts & `kova verify` (Z3) | 8 pure shared compiler kernels (CBPIR cursor, coro frame sizing, `GenHandle`, `kova_isa` fixups, sysroot offsets, ledger arithmetic, effect transfer, cleanup state model) | Prove high-impact arithmetic/bounds/state invariants | Monolithic whole-compiler verification; using cached reports/bounded proofs as PCO authority | 1 |
| Exhaustive ADTs / Typestate / `Result` | `QueryEntry`, `SolverOutcome`, `WorkerSlot`, `DiagnosticPhase`, `GovernorAction` | Eliminate invalid tag combinations & sentinel `-1` bugs | Replacing dense wire/opcode `u8` columns | 0–1 |
| `comptime` / `const fn` / `@derive` | Lexer/parser static tables, CBPIR layout assertions, diagnostic registry, Kova-native schema generator | Eliminate manual drift & Python codegen dependency | Bootstrap cycles; specializing over unbounded user types | 1–2 |
| `std.obs` / Causal Diagnostics | Request/phase/query telemetry, solver & memory-pressure incidents | Pinpoint real latency/failure causality with zero disabled-path allocations | Per-node logging or high-cardinality labels | 0–1 |

---

## 3. Three-Axis Lifecycle Architecture (`Module → Feature → Object`)

### 3.1 Level 1 — Strictly Acyclic 10-Layer Module Topology (`L0 → L9`)
Break the 228-file / 216,212-LOC flat `compiler/*.kova` monolith first via an enforced logical domain map in `scripts/audit_stage1_boundaries.py`, then extract physically behind stable Stage-1 entry facade `compiler/kova_s1.kova`:

| Layer | Target Packages | Responsibility |
|---|---|---|
| **L0** | `kova.core`, `kova.abi`, `kova.diag.model`, `kova.proof.api`, `kova.query.api` | IDs, spans, typed errors, immutable contracts, target descriptions |
| **L1** | `kova.storage`, `kova.source`, `kova.resource`, `kova.artifact.api` | Memory policy facade, source storage, resource grants, artifact interfaces |
| **L2** | `kova.syntax`, `kova.workspace`, `kova.pkg.solver`, `kova.query.runtime`, `kova.artifact.store` | Lex/parse/outline, workspace graph, deterministic solver, generic query runtime, CAS byte store |
| **L3** | `kova.hir`, `kova.hir.facts`, `kova.comptime.api` | Semantic data model, borrow/quiescence/cleanup facts, comptime request contracts |
| **L4** | `kova.sema`, `kova.comptime.interpreter`, `kova.verify`, `kova.lint.hir` | Semantic providers, HIR evaluator, formal verification, HIR linter |
| **L5** | `kova.pir`, `kova.pir.verify`, `kova.progress`, `kova.lint.pir`, `kova.rts`, `kova.coverage` | Lowering, cleanup/coro transform, BCE/PCO, PIR lint, RTS, coverage |
| **L6** | `kova.backend.common`, `kova.backend.abi`, `kova.codegen.plan` | Validated PIR input, `AtomGraph`, ABI plans, capability selection |
| **L7** | `kova.backend.{aarch64,x86_64,wasm,llvm}`, `kova.ctjit` | Target emitters, LLVM bridge adapter, isolated CT-JIT broker/worker |
| **L8** | `kova.link`, `kova.sysroot`, `kova.pkg`, `kova.build`, `kova.test`, `kova.diag.render`, `kova.obs.compiler` | Feature services, linking, sysroot, package ops, diagnostic renderers, telemetry |
| **L9** | `kova.compiler`, `kova.host.{cli,daemon,lsp}` | Composition root, provider registration, capability injection, protocol hosts |

**Four Mandatory Dependency Inversions**: (1) `QueryRuntime` decoupled from semantic/backend providers (registered at L9); (2) `Sema` invokes `kova.comptime.api` (native broker injected by host, never mandatory for bootstrap); (3) `PIR` & `Verify` share L0 `kova.proof.api`; (4) all lower layers emit L0 `DiagnosticFact`, rendered only at L8.

**Stateful Module Lifecycle**: `Init` (capability injection, zero globals) → `Ready` → `Quiesce` (close admission, drain children/leases) → `Teardown` (`MemLedger.used_bytes() == 0` for the retiring domain).

### 3.2 Level 2 — Unified Feature & Request Lifecycle (`RequestScope`)
Every command runs under one lifecycle:
`Received → Admit (atomic CPU + MemLedger + Deadline + Queue + Cleanup reserve) → PinSnapshot (FrozenVersionSlot lease) → DemandGraph (TaskScope orchestration + native_workers finite CPU batches) → Validate & Freeze / CancelChildren → Commit → EmitDiagnostics (canonical deterministic sort key) → Drain & Reclaim (establish quiescence before storage/slot reuse) → Finished`.

- **Cancellation Five-Step Distinction**: `Cancel requested ≠ Child stopped ≠ External quiesced ≠ Result reclaimed ≠ Storage reusable`. Unresponsive native/external operations enter supervised `Draining` (never silently returning a busy slot to the pool on timeout).
- **Resource Invariance**: Changing worker count or resource grants (`arg_governor`) must never alter semantic results, diagnostic ordering, or cache keys.

### 3.3 Level 3 — 12 Core Object Lifecycles (`U`=Unique, `F`=Frozen, `V`=Borrowed)
1. **`SourceFile` / `SourceOverlay`**: `U` load → `F` bytes+line-index → `V` spans (`Absent→Loading→Validated→Published→Superseded→Retired→Released`).
2. **`AstArena` / `FileOutline` / `CstTree`**: `U` parse → `F` compact AST/outline + optional lossless CST/trivia for `fmt`/LSP only.
3. **`PkgExportIndex`**: `U` `MutIsland` → `F` `FrozenIsland` (two-stage declaration index vs lazy semantic facts; no self-declared `std.mem` trust).
4. **`DefBodyHir` / `BorrowState` / `CleanupPlan`**: `U` body scratch (`ScopeArena.step()`) → `F` checked body + borrow projection + normal/error/cancel cleanup plan.
5. **`EffectSccFrame` / `EffectSummary`**: `U` SCC worklist → `F` 5D effect summary (always recomputed from fresh seeds on invalidation).
6. **`DefPir` / `CbpirBlob`**: `U` transform builder → `F` immutable in-memory PIR → optional separate wire `CbpirBlob`.
7. **`ProofSession` / `ProofObligation` / `Z3ProcessHandle`**: `U` session/process supervisor (`Prepared→Admitted→Running→Completed|CancelRequested→Reaped→Validated`); imported reports never impersonate live PCO authority.
8. **`DiagnosticSink` / `CausalDiagnostic` / `IncidentBundle`**: `U` per-provider collectors → `U` canonical sort/dedup → `F` sealed batch + redacted incident bundle.
9. **`BackendLowerCtx` / `ObjUnit` / `AtomGraph`**: `U` lowering job → `F` immutable `AtomGraph` / validated `ObjUnit`.
10. **`CtJitSandbox` / `CtWorkerHandle`**: `U` worker supervisor + `BoundedArena` scrubbed reset + generation-checked handles (`Absent→Starting→Confined→Ready→Busy→Scrubbing→Ready | Dead→Respawn`).
11. **`WorkspaceGraph` / `PackageManifest` / `SysrootHandle`**: `U` validated build → `F` canonical graph + `KSYS1` bundle lease (lazy per-module export decode).
12. **`CompilerHost` / `RequestScope` / `WorkerSlot`**: `U` host outlives `U` request; `WorkerSlot` tracks generation (`Free(g)→Reserved(g)→Running(g)→Draining(g)→Free(g+1)|Retired`) with distinct reserve-fail vs dispatch-fail cleanup.

---

## 4. Target Architecture for All Remaining 9 Subsystems

1. **Unified Host / Driver / Daemon / LSP / Test (`driver_*.kova`, `kova_s1*.kova`, `session_config.kova`)**: Single `CompilerHost` with injected `HostCapabilities` and immutable `CompileSessionConfig` snapshot; CLI parses into typed `Command` ADT; Daemon preserves singleflight with follower-safe cancellation; LSP pins immutable revisions with separate foreground/analysis budgets; test runner integrates cancellable admission and `arg_governor/g08`.
2. **Frontend Syntax (`kova_syntax*.kova`)**: Single tokenizer feeding compact token columns → `FileOutline` + `AstArena` for CLI, plus opt-in trivia tape → lossless `CstTree` only for `fmt`/refactoring/LSP. Bounded progress-guaranteed error recovery.
3. **Semantic Engine Decomposition (`kova_hir_*.kova`, `hir_facts/`)**: Split `kova_hir_borrow.kova` (11.8K LOC), `check_*` (19K LOC), `resolve_*` (10K LOC) into `sema/{declarations,resolve,derive,types,inference,calls,patterns,closures,contracts,borrow/{cfg,places,moves,loans,views,suspension,cleanup,quiescence},effects,coherence,mono,publication}/` driven by definition-level providers with a transitional `TypedHir` compatibility materializer.
4. **Mid-End IR (`compiler/pir/`)**: Explicit `PassContract` per pass, structured coroutine data products (`SuspendSummary`, `LiveAcrossSuspend`, `FrameLayout`, `ChildEmbeddingPlan`, `CleanupBitmapPlan`, `ResumeDestroyCertificate`), strict separation of Range BCE vs PCO vs Manager-PCO, and progressive migration from `scripts/gen_cbpir_schema.py` to a Kova-native deterministic generator after exact 3-artifact differential parity (`cbpir_format.kova`, `cbpir_wire.h`, `direct_cbpir.kova`).
5. **Formal Verification Engine (`compiler/verify/`, 34.7K LOC)**: Split `hir_to_smt.kova` by semantic domain; keep bounded one-shot `z3_runner` (4 MiB cap) until cross-platform persistent pipe/reap/reset gates pass; strictly separate cached reports vs validated artifacts vs live operation-bound PCO authority; split `verify_obs_conflict.kova` cleanly; keep `z3-bmc` distinct from exact proofs.
6. **Diagnostics, Linter, RTS & Self-Obs (`diagnostics/`, `lint/`, `rts/`, `obs_compiler_path.kova`)**: Defer string formatting to renderers; layer lint rules by required facts with revision-bound autofix transactions; preserve RTS's conservative zero-false-negative policy (`--verify-rts` 10,000-skip gate); dogfood bounded `std.obs` with verified zero-allocation disabled path.
7. **Unified Backend (`direct_*`, `packages/kova_isa`, `llvm_bridge`, `ct_jit/`)**: Unify validated PIR input, ABI plans, capability selection, `AtomGraph`, and checked bulk emission in `direct_common/` while keeping arch-specific regalloc/isel in target packages and sibling interface for `wasm32`; strictly preserve the closed 7-file `kova_isa` L1 Stage-1 allowlist (`KovaIsaBootstrapSources.cmake`).
8. **Package Manager, Workspace, Sysroot & `ArtifactStore` (`pkg/`, `workspace/`, `build_cas.kova`, `kova_std_sysroot.kova`)**: Pure deterministic resolver separated from fetching; unified `ArtifactStore` for atomic bytes/leases/singleflight/GC pinning while retaining domain-specific semantic validators; lazy `KSYS1` sysroot export decoding.
9. **Verified Pure Cores & `N-1` Bootstrap Ratchet**: Prove the 8 P0/P1/P2 pure compiler kernels via dedicated `kova verify` CI lane (never blocking offline bootstrap); enforce **Gates `B0–B5`** (bootstrap matrix record → `N-1` feature capability probes → Stage-0→Stage-1 on both direct & portable seed lanes → Stage-2/3 bit-identical fixed point + `verify_stage2_no_stage0.py` → full differential suite → promotion).

---

## 5. Daemon JIT Execution Ladder & Compiler Self-Specialization

### 5.1 Verdict: AOT-Optimized Compiler Supervising Two Isolated JIT Services
- **Compiler core stays AOT-native (`-O3 + ThinLTO + KPGO`) + `comptime` static specialization** — **REJECT** runtime JIT compilation of compiler passes (Lexer/Parser/Sema/Borrow/PIR/Direct/Query/SMT are memory-bound or statically known at compiler build time; runtime JIT cannot beat AOT `-O3 + ThinLTO + KPGO` plus Part 1 algorithmic work elimination).
- **The ONLY compiler-internal dynamic surfaces justified for JIT** are dynamically supplied compile-time Kova programs (`comptime` / macros / executable `@derive`) and workspace-local dynamic lint/query/codegen plugins — served by the **Warm Sandboxed CT-JIT Worker**.
- **For interactive development (`kova run` / `kova test` / watch)**, add a second isolated service: the **Pre-Warmed Direct Native Runner JIT-Link**.

### 5.2 Unified Daemon Topology & Security Invariants
- **Hard Security Invariant**: `kova`, `kova daemon`, and compiler workers hold **ZERO JIT entitlement** and execute **ZERO user-generated native code**. Only isolated child binaries (`ct_worker` and `runner`) may hold `com.apple.security.cs.allow-jit` / W^X (`packages/kova_isa` L3 `ExecArena`/`ExecSlab`), keeping Stage-1 strictly L1-only and CT-JIT-independent.
- **Subsystem A — Warm Persistent Sandboxed CT-JIT Worker (`0.5.4`)**:
  - Extends `CtExecutionService` with tiered thresholds: `T0` semantic cache hit → `T1` trivial pure scalar (`≤64` ops, in-process interpreter `<10 µs`) → `T2` moderate unrepeated (interpreter) → `T3` loops/heavy `comptime`/macros/`@derive` (confined warm CT worker) → `T4` restricted workspace lint/query plugins.
  - Strict separation of **Semantic Result Cache** (`CtResultCache` + positive/negative read sets) vs **Worker Native Code Cache** (`CtCompiledEntry` keyed by `StableDefKey`, `BodyDigest`, `InstanceKey`, ISA/ABI/fuel/policy digests; executable addresses never enter `QueryDb`/CAS).
  - Mandatory sandbox hardening before enabling: enforce real OS confinement (`require_os_confinement: true` on macOS Seatbelt AND real Linux seccomp-bpf, closing the `packages/kova_sandbox/policy.kova:97` / `platform.kova:173` gap!), unify `comptime/contract.kova` & `kova_hir_check_const_eval.kova` fuel schedules, keep `BoundedArena.reset_scrubbed()` (`8 MiB` default scratch, `32 MiB` worker code cache cap), watchdog + recycle before `RLIMIT_CPU` exhaustion.
- **Subsystem B — Pre-Warmed Direct Native Runner JIT-Link (`0.5.4` prototype → `0.5.5` qualified)**:
  - Integrates at `arm64_lower.kova:636` **before** `.o` serialization (`ObjUnit → Immutable AtomGraph`) — zero `.o` writes, zero `lld` invocations, zero per-edit codesign, zero LLVM `TargetMachine`s!
  - **Clean Execution vs Live Hot Reload**: Ordinary `kova run` / `kova test` MUST execute in a **pre-warmed, previously unexecuted Runner generation** (asynchronously pre-prepared from immutable cached CGUs + `libkova_rt`) so mutated globals/TLS/threads never leak across runs; only explicit Hot Reload patches a live running process via `arm64_hotpatch` slot trampolines & transactional generation switch.
  - **One Linking Architecture, Three Destinations**: Shared `AtomGraph` + `Relocation` (`direct_common/`) + `kova_isa` L1 checked fixups power (1) Daemon Runner (`kova_isa` L3 + separate writable data/slots), (2) Live Hot Reload (`direct_hotpatch_image` adapter over `direct_hotpatch_reloc` + `arm64_hotpatch` + `dev_hotpatch_diff`), and (3) `0.5.5+` Incremental Disk Linking (persisted atom placements + `macho_adhoc_codesign.kova` + 100% LLD fallback).
  - **Explicit Fallback Matrix**: Public ABI/layout/vtable/active-coro change → cold Runner restart; unsupported C FFI/static archive/TLS/`--sanitize`/debugger/Release → disk-linked executable.

### 5.3 High-ROI AOT Compiler Self-Specialization (Beating Compiler-Self-JIT)
1. **Self-Hosted `KPGO + ThinLTO` (`0.5.4 → 0.5.5`)**: Extend existing `cmake/KovaSelfPGO.cmake` from synthetic `tests/pgo/use.kova` to a weighted representative corpus (25% Stage-1 self-host, 20% B10 cold, 20% B10 edits, 15% Daemon sessions, 10% Direct `test`/`run`, 10% generics/derive/verify) with strict held-out A/B/C/D qualification (`-O3` vs `+ThinLTO` vs `+KPGO` vs `+ThinLTO+KPGO`; gate: `≥5%` geomean gain, `≤3%` max holdout regression, `≥90%` hot mass match, full bootstrap parity).
2. **`comptime` Static Specialization**: Specialize over bounded, stable compiler dimensions only (lexer tables, parser precedence, primitive type tables, borrow bitsets, CBPIR row descriptors, Direct ISA/ABI kernels, diagnostic registry, and Kova-native CBPIR schema generator with exact differential parity against `gen_cbpir_schema.py`).

---

## 6. Joint Master Refactoring Sequence (`Wave 0 → Wave 6`, 12 Parallel Tracks `A–L`)

Use Strangler-Fig migration (`Existing → Contract/Adapter → Shadow → Differential → Opt-in → Default → Delete Legacy`) with single integration owners for hot hubs (`kova_query_build.kova`, `kova_query_graph.kova`, `kova_hir_model.kova`, `pir/hir_to_cbpir.kova`, `kova_s1.kova`):

- **Wave 0 (`0.5.3 P0`)**: Part 1 telemetry/pre-size/bulk-writers/U8 + logical domain map + baseline root ratchet (`228` files / `216,212` LOC) + bootstrap probe inventory + P0 verified kernel specs.
- **Wave 1 (`0.5.4` Foundation)**: `MemLedger` facade, `CompilerHost` + `RequestScope` interfaces, immutable `CompileSessionConfig`, `WorkerSlot` guards, `ArtifactStore` byte/lease API, execution instrumentation (`J1`).
- **Wave 2 (`0.5.4` Parallel Decoupling)**: Immutable source/overlays, `FileOutline` + opt-in trivia, structured `DiagnosticSink`, `verify/` split, backend validated input + `AtomGraph` (`J4`), workspace/manifest adapters, P0 verified kernels, Kova-native CBPIR schema generator (`A2`).
- **Wave 3 (`0.5.4` Core Sema & Query)**: Structural `InternPool` + stable keys, `PkgExportIndex`, `DefId` semantic/borrow/SCC-effect/coherence/mono providers, production CT-JIT broker & confined `CtWorkerPool` (`J2–J3`).
- **Wave 4 (`0.5.4` PIR, Backend & Fast Link)**: Immutable `DefPir`, `CguPlanSummary`, Direct fast path, `libkova_lld_bridge` + persistent LLD worker, macOS ARM64 Runner JIT-Link prototype (`J5`), Self-PGO representative corpus (`A1`).
- **Wave 5 (`0.5.4–0.5.5` Structured Concurrency)**: Roll out `TaskScope` + structured cancellation in exact safety order: (1) Verify obligations → (2) LSP lanes → (3) Daemon RPCs → (4) Test runner → (5) Query coordinator → (6) CT broker.
- **Wave 6 (`0.5.5` Full)**: Persistent Daemon snapshots/depgraph (`J6`), qualified Direct-by-default Debug, qualified Runner JIT-Link (`p50 ≤10 ms`, `p95 ≤15 ms` edit-to-entry, `J7`), sandboxed workspace lint/query plugins (`J8`), unified Hot Reload (`J9`), qualified `KPGO+ThinLTO` compiler (`A3`), gated incremental disk linker (`≤10 ms`), and legacy adapter deletion.

---

## 7. Executive Decision Table (Part 2 + JIT Addendum — Do / Do Not)

| # | Area | DO | DO NOT | Target |
|---:|---|---|---|---|
| **1** | Module Topology | Enforce L0–L9 acyclic domain map immediately; physically extract behind stable Stage-1 facades | Do a big-bang file move before bootstrap & import ratchets pass | 0.5.3–0.5.5 |
| **2** | Lifecycle Spine | Unify around `CompilerHost → RequestScope → owned object` with immutable publication & explicit quiescence | Let worker scratch own daemon-visible results or treat timeout as quiescence | 0.5.4 |
| **3** | Frontend Syntax | Keep compact `AstArena`, add `FileOutline`, make lossless CST/trivia opt-in for `fmt`/LSP | Mandate lossless CST in ordinary CLI builds | 0.5.4 |
| **4** | Semantic Engine | Extract `DefId` providers, modular borrow/cleanup components, and SCC effects | Add query boundaries inside unification or per-expression/loan loops | 0.5.4 |
| **5** | Concurrency | Combine `TaskScope` orchestration + `native_workers` CPU batches + isolated process supervisors + governor budgets | Force one scheduler onto all workloads | 0.5.4–0.5.5 |
| **6** | Verification | Prove 8 shared pure compiler kernels first; require live authority for Manager-PCO | Attempt whole-compiler proof or authorize PCO from cached/bounded reports | 0.5.3–0.5.5 |
| **7** | Compiler Execution | Keep compiler core AOT `-O3 + ThinLTO + KPGO` + `comptime` static specialization | Runtime JIT-compile ordinary compiler passes | 0.5.4–0.5.5 |
| **8** | Daemon JIT & Linking | Run two isolated JIT services (`CtWorkerPool` tiered + pre-warmed clean `Runner` JIT-Link) sharing `AtomGraph` with Hot Reload & disk incremental linker | Run user JIT in `kova daemon`, grant daemon `allow-jit`, reuse dirty app state across `kova run`, or pull L3 into Stage-1 bootstrap | 0.5.4–0.5.5+ |
| **9** | Bootstrap & Dogfooding | Qualify every dogfooded feature via `B0–B5` `N-1` probes, offline bootstrap & Stage-2/3 fixed point | Assume a feature implemented in `N` is immediately usable in `N`'s bootstrap closure | Every release |
