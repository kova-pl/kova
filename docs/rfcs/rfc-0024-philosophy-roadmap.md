# RFC-0024: Kova v0.6 Philosophy Charter & Evolution Roadmap — Ultra-Minimal Main Lane, High-Dimensional Sidecar Modeling

> **Status**: Accepted / Active Charter (`2026-12-25`)
> **Scope**: Master charter unifying RFC-0023 (Verify v2) and RFC-0025 through RFC-0029.
> **Enforcement**: `scripts/check_annotation_budget.py` (`<= 15` public built-in annotations) and `kova query --json` v3 (`schema: "kova.query.v3"`).

---

## 1. Core Language Philosophy

Programming languages are the shared medium through which both humans and AI agents reason about, verify, and evolve software. Kova v0.6 establishes a single supreme design principle:

> **主航道极简，旁路高维建模 — Ultra-Minimal Main Lane, High-Dimensional Sidecar Modeling.**

### 1.1 Dual-Track Layering

1. **Main Lane (Runtime Semantics & Data Structures — "How software computes")**:
   - Mutable Value Semantics (MVS) + colorless concurrency + postfix error propagation `expr?` + single RAII destructor `Drop::drop(move self)` + explicit scoped injection `with (...)`.
   - **Hard Prohibitions**:
     - Never infect the main lane with `'a` lifetime parameter propagation.
     - Never introduce `async`/`await` function coloring.
     - Never hardcode domain wire/storage schemas (JSON, SQL, Protobuf, CLI args) or Turing-complete type-level gymnastics into core grammar or the core type system.
2. **Sidecar Dimension (Mathematical Laws, Resource Bounds & Verification Contracts — "What invariants software obeys")**:
   - 5D Effect Lattice (`no_io`, `no_global_mut`/`pure`, `no_alloc`, `no_suspend`, `no_panic`) + `@effects_of`, executable contracts (`@requires`/`@ensures`/`@invariant`) & Ghost/Verify v2, `@state_machine` protocols (SMIR + TLA+ + SimUniverse DST), `@budget` resource limits, and info-flow/lock-order/architecture-layer boundaries (`@secret`, `@untrusted`, `@lock_order`, `@layer`).
   - **Three Iron Laws**:
     - **Zero Theater**: Every sidecar declaration must feed at least one real backend: static compiler/Z3 proof, deterministic runtime/DST enforcement, or verified optimizer facts (PIR/LLVM PCO). No decorative labels.
     - **One-Way Empowerment**: Sidecars flow strictly downward to prove safety, drive tests, and unlock optimizations — never upward to trap ordinary application code in type-system ceremony.
     - **Small Orthogonal Core**: Express rich guarantees by composing a small orthogonal kernel, capping public built-in compiler annotations at **`<= 15`**.

---

## 2. Three-Question Admission Gate (特性准入「三问门禁」)

Every RFC or compiler frontend change targeting `kova-pl/kova` must explicitly satisfy all three gates:

| Gate Question | Pass Criterion | Rejection Red Line |
| :--- | :--- | :--- |
| **Q1. Main Lane or Sidecar/Library?** | Constraints, safety proofs, optimization hints, and domain mappings belong in sidecars or libraries. | Polluting core grammar or introducing infectious type parameters for a single constraint. |
| **Q2. Orthogonal Primitive or Ad-Hoc Patch?** | Composes existing primitives (5D effect lattice, `with`, `@annotation` + `@comptime_derive`, `@ghost`). | Scenario-specific built-in annotations such as hardcoded `@sql` or `@callback_send`. |
| **Q3. Write Once, Empower Many?** | Closes at least two of: static compiler check, Z3/formal proof, DST/runtime gate, optimizer PCO, or `kova query --json` v3. | Documentation-only tags or weak lint-only decoration. |

---

## 3. Six Anti-Macro-Hell Guardrails (反宏地狱六条护栏)

Domain metaprogramming in Kova is built strictly on pure-Kova `@annotation` schemas + `std.meta` reflection + `@comptime_derive` (RFC-0025), governed by six hard guardrails:

1. **No Arbitrary Token-Stream Procedural Macros**: Reject unhygienic `TokenStream -> TokenStream` syntax rewriters; compile-time generators operate exclusively over typed declaration metadata (`std.meta` fields, variants, payloads, and typed attributes).
2. **Pure, Deterministic Comptime Evaluation**: `@comptime_derive` recipes execute in a side-effect-free comptime sandbox with zero filesystem, network, clock, environment, or nondeterministic I/O access.
3. **Local Additive Expansion Only**: Derives may only synthesize trait `impl`s and companion methods for the annotated type — never mutate unrelated declarations, hijack control flow, or alter surface grammar.
4. **Unforgeable Compiler Witnesses**: Memory layout and concurrency safety markers (`BitwiseCopy`, `AnyBitPattern`, `NoPadding`, `Send`, `Sync`) remain strictly compiler-verified and cannot be forged by user `@comptime_derive` recipes.
5. **Origin-Span Diagnostics (`comptime_error`)**: Every compile-time derive diagnostic must anchor to the originating declaration, field, or variant span with a stable diagnostic code.
6. **Zero-Cost Frontend Stripping & Inspectability**: Frontend annotations and comptime derives expand and strip cleanly before CBPIR/LLVM lowering, producing inspectable `TypedHir` and deterministic `kova query --json` v3 contracts.

---

## 4. Three-Tier Phase Separation (三层阶段分离)

| Tier | Responsibility | Compiler Artifacts |
| :--- | :--- | :--- |
| **Tier 1 — Core Main Lane** | Minimal value/ownership/concurrency semantics, `<= 15` core built-in primitives, deterministic ABI/layout. | `AstArena` -> `TypedHir` -> `CBPIR` -> `LLVM` |
| **Tier 2 — Sidecar Modeling & Verification** | 5D Effect Lattice (`#927`), executable contracts (`@requires`/`@ensures`/`@invariant`), `@budget` + `@state_machine` SMIR (`#924`), Verify v2 (RFC-0023), info-flow/lock-order/layer (RFC-0029). | `TypedHir` effect/contract/SMIR facts, `E0290`–`E0294`, `kova.smir.state_machine.v1`, Z3 & SimUniverse DST |
| **Tier 3 — Library Metaprogramming & AI-Native Query** | Pure-Kova `std.meta` + `std.derive` (`@json`, `@sql`, `@error`, `@from`, `@validate`, third-party `@proto`, `#929`) and machine-readable symbol X-ray (`kova query --json` v3). | `std/derive/*.kova`, `std_query.index`, `kova.query.v3` JSON contracts |

---

## 5. Panorama RFC Matrix & Dependency Topology

```mermaid
flowchart TD
    R24["RFC-0024: Philosophy Charter, <=15 Budget Gate & kova query v3"]
    R25["RFC-0025: Annotation Slimming & Pure-Kova Comptime Derive (#929)"]
    R26["RFC-0026: Unified 5D Effect Lattice, @effects_of & Callback Qualifiers (#927)"]
    R27["RFC-0027: Unified with Capabilities & Non-Escaping Views"]
    R23["RFC-0023: Verify v2 (Ghost, 16-Axiom Core, Custom Unsafe, PCO)"]
    R28["RFC-0028: Function @budget & Sidecar @state_machine SMIR/DST (#924)"]
    R29["RFC-0029: Info-Flow (@secret/@untrusted), @lock_order & @layer"]

    R24 --> R25
    R24 --> R26
    R24 --> R27
    R24 --> R28
    R24 --> R29
    R26 --> R28
    R26 --> R29
    R27 --> R23
    R23 --> R24
```

---

## 6. Public Built-in Annotation Whitelist (`<= 15` Budget Gate)

Enforced by `scripts/check_annotation_budget.py` (pure whitelist verification against `docs/annotations.md`, `compiler/kova_hir_model.kova`, and `compiler/kova_hir_resolve_exports.kova`):

| Category | Whitelisted Core Built-in Primitives (15) | Non-Budgeted / Migrated |
| :--- | :--- | :--- |
| **Memory & Concurrency (3)** | `@unique`, `@repr`, `@thread_bound` | — |
| **Metaprogramming & Compilation (5)** | `@annotation`, `@derive`, `@cfg`, `@export`, `@test` | `@json`, `@sql`, `@error`, `@from`, `@validate` -> library `@annotation` + `@comptime_derive` (RFC-0025) |
| **Effects & Callbacks (6)** | `@pure`, `@no_alloc`, `@no_suspend`, `@effects_of`, `@io`, `@scoped` | `@callback_send`, `@callback_sync` -> orthogonal `send fn` / `sync fn` / `scoped fn` (RFC-0026, deprecated W0921); `@no_io`, `@no_panic` are 5D lattice projections |
| **Value Safety (1)** | `@must_use` | `@allow`/`@deny`/`@expect`/`@forbid`/`@deprecated`/`@doc` are diagnostic pragmas; `@inline`/`@hot`/`@cold` are backend codegen hints; `@requires`/`@ensures`/`@invariant`/`@budget`/`@state_machine` belong to the verification/modeling sidecar namespace |

---

## 7. AI-Native Semantic Contract Surface: `kova query --json` v3 (`kova.query.v3`)

`kova query <symbol> --file <path> --json` (and `kova query <symbol> --json --schema=kova.query.v3` / `--schema=v3` / `--semantic`) emits a unified `schema: "kova.query.v3"` JSON contract extracted directly from `TypedHir`, `AstArena`, and the std/x index:

```json
{
  "schema": "kova.query.v3",
  "schema_version": 3,
  "query": "Vec.push_reserved",
  "found": true,
  "symbol": "demo.Vec.push_reserved",
  "kind": "method",
  "signature": "@no_alloc @no_suspend @no_io pub fn push_reserved(mut self, move value: T) -> Result[void, CapacityRejected[T]]",
  "file": "demo.kova",
  "line": 12,
  "effects": {
    "lattice": ["no_io", "no_global_mut", "no_alloc", "no_suspend", "no_panic"],
    "declared": ["no_io", "no_alloc", "no_suspend"],
    "inferred_may": [],
    "polymorphic_over": [],
    "scoped_caps_required": []
  },
  "ownership": {
    "kind": "unique",
    "is_unique": true,
    "is_copy": false,
    "is_send": true,
    "is_sync": false,
    "is_thread_bound": false,
    "params": [
      {"name": "self", "type": "Vec[T]", "mode": "mut_borrow"},
      {"name": "value", "type": "T", "mode": "move", "on_err": "returned_in_payload"}
    ],
    "destructor": "Drop::drop"
  },
  "contracts": {
    "requires": ["self.len < self.cap"],
    "ensures": ["result.is_ok()"],
    "invariants": ["self.len <= self.cap"],
    "verify_status": "checked_static"
  },
  "budgets": {
    "declared": true,
    "max_heap_allocs": 0,
    "max_stack_bytes": 256,
    "allow_recursion": false,
    "status": "checked_static"
  },
  "state_machine": null,
  "security": {
    "secret_params": [],
    "untrusted_params": [],
    "sensitive_fields": [],
    "sanitizes": false,
    "lock_order": null
  },
  "layer": "demo"
}
```

### Backwards Compatibility
- `kova query <symbol> --json` (default `schema_version: 2`) remains byte-for-byte compatible for existing Type-Card consumers.
- `kova query <symbol> --json --schema=3` preserves the compact v3 std/x index contract (`ownership`, `data_movement`, `failure`) and strict 512/1536/8192-byte caps.
- `kova query <symbol> --file <path> --json` and `kova query <symbol> --json --schema=kova.query.v3` (aliases: `--schema=v3`, `--semantic`) emit the full `schema: "kova.query.v3"` semantic contract backed by live `TypedHir` analysis.
