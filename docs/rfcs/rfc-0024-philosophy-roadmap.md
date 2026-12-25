# RFC-0024: Kova v0.6 Philosophy Charter & Evolution Roadmap — Ultra-Minimal Main Lane, High-Dimensional Sidecar Modeling

> **Status**: Accepted / Active Charter (`2026-12-25`, Genesis R4)
> **Scope**: Master charter unifying RFC-0023 (Verify v2) and RFC-0025 through RFC-0029.
> **Enforcement**: `scripts/check_annotation_budget.py` (curated semantic annotation registry & compatibility check, no numeric hard cap) and `kova query --json` v3 (`schema: "kova.query.v3"`).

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
   - 5D Effect Lattice (`no_io`, `no_global_mut`/`pure`, `no_alloc`, `no_suspend`, `no_panic`) + `@effects_of`, executable contracts (`@requires`/`@ensures`/`@invariant`) & Ghost/Verify v2, `@state_machine` protocols (SMIR + TLA+ + SimUniverse DST), `@budget` resource limits, and read-only sidecar analysis/checkers (RFC-0029).
   - **Three Iron Laws**:
     - **Zero Theater**: Every sidecar declaration must feed a real backend — static compiler check, Z3/formal proof, deterministic runtime/DST gate, verified optimizer fact (PIR/LLVM PCO), or `kova query` contract. No decorative labels.
     - **One-Way Empowerment**: Sidecars flow strictly downward to prove safety, drive tests, and unlock optimizations — never upward to trap ordinary application code in type-system ceremony.
     - **Small Orthogonal Core (Curated Registry)**: Express rich guarantees by composing orthogonal compiler primitives governed by explicit semantic registry review (`scripts/check_annotation_budget.py`) rather than an arbitrary numeric cap.

---

## 2. Three-Question Admission Gate (特性准入「三问门禁」)

Every RFC or compiler frontend change targeting `kova-pl/kova` must explicitly satisfy all three gates:

| Gate Question | Pass Criterion | Rejection Red Line |
| :--- | :--- | :--- |
| **Q1. Main Lane or Sidecar/Library?** | Constraints, safety proofs, optimization hints, and domain mappings belong in sidecars or libraries. | Polluting core grammar or introducing infectious type parameters for a single constraint. |
| **Q2. Orthogonal Primitive or Ad-Hoc Patch?** | Composes existing primitives (5D effect lattice, `with`, `@annotation` + `@comptime_derive`, `@ghost`). | Scenario-specific built-in annotations such as hardcoded `@sql` or `@callback_send`. |
| **Q3. Real Consumer Honesty (Zero Theater)?** | Feeds at least one real, verifiable consumer (static compiler check, Z3/formal proof, DST/runtime gate, optimizer PCO, or `kova query --json` v3) and reports `NOT_CHECKED` whenever an analysis did not run. | Documentation-only tags, decorative labels, or implied green status for unrun checks. |

*(Genesis R4 explicitly removed both the fixed numeric `<= 15` hard block and the artificial dual-consumer requirement: a clean orthogonal primitive with one strong, real consumer and explicit semantic registry classification is valid.)*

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
| **Tier 1 — Core Main Lane** | Minimal value/ownership/concurrency semantics, curated core built-in primitives, deterministic ABI/layout. | `AstArena` -> `TypedHir` -> `CBPIR` -> `LLVM` |
| **Tier 2 — Sidecar Modeling & Verification** | 5D Effect Lattice (`#927`), executable contracts (`@requires`/`@ensures`/`@invariant`), `@budget` + `@state_machine` SMIR (`#924`), Verify v2 (RFC-0023), read-only analysis API & checkers (RFC-0029). | `TypedHir` effect/contract/SMIR facts, `E0290`–`E0298`, `kova.smir.state_machine.v1`, Z3 & SimUniverse DST |
| **Tier 3 — Library Metaprogramming & AI-Native Query** | Pure-Kova `std.meta` + `std.derive` (`@json`, `@sql`, `@error`, `@from`, `@validate`, third-party `@proto`, `#929`) and machine-readable symbol X-ray (`kova query --json` v3). | `std/derive/*.kova`, `std_query.index`, `kova.query.v3` JSON contracts |

---

## 5. Panorama RFC Matrix & Dependency Topology

```mermaid
flowchart TD
    R24["RFC-0024: Philosophy Charter, Semantic Annotation Registry & kova query v3"]
    R25["RFC-0025: Annotation Slimming & Pure-Kova Comptime Derive (#929)"]
    R26["RFC-0026: Unified 5D Effect Lattice, @effects_of & Callback Qualifiers (#927)"]
    R27["RFC-0027: Unified with Capabilities & Non-Escaping Views"]
    R23["RFC-0023: Verify v2 (Ghost, 16-Axiom Core, Custom Unsafe, PCO)"]
    R28["RFC-0028: Function @budget & Sidecar @state_machine SMIR/DST (#924)"]
    R29["RFC-0029: Read-Only Analysis API & Sidecar Checkers"]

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

## 6. Curated Semantic Annotation Registry & Compatibility Gate

Enforced by `scripts/check_annotation_budget.py` (semantic registry & compatibility verification across `docs/annotations.md`, `compiler/kova_hir_model.kova`, and `compiler/kova_hir_resolve_exports.kova` — **no fixed numeric ceiling**):

| Category | Registered Compiler Primitives | Governance Policy |
| :--- | :--- | :--- |
| **Core Built-in Primitives** | `@unique`, `@repr`, `@thread_bound`, `@annotation`, `@derive`, `@cfg`, `@export`, `@test`, `@pure`, `@no_alloc`, `@no_suspend`, `@effects_of`, `@io`, `@scoped`, `@must_use` | Legitimate new orthogonal primitives may be added through explicit semantic registry declaration + documentation in `docs/annotations.md` (no arbitrary numeric cap); undeclared compiler annotations fail review. |
| **Sidecar Modeling & Verification Namespace** | `@requires`, `@ensures`, `@invariant`, `@loop_invariant`, `@contract`, `@assumes`, `@decreases`, `@observes`, `@pure_api`, `@ghost`, `@trusted_premise`, `@budget`, `@state_machine`, `@no_io`, `@no_panic` | Explicitly scoped sidecar modeling, Verify v2 (RFC-0023), & effect-lattice projections. |
| **Diagnostic & Tooling Pragmas** | `@allow`, `@deny`, `@expect`, `@forbid`, `@deprecated`, `@doc`, `@schema`, `@stable`, `@unstable`, `@experimental`, `@internal`, `@since`, `@preview`, `@qualified_imports`, `@track_caller`, `@bench`, `@fuzz`, `@property` | Non-semantic diagnostics & tooling directives. |
| **Backend Codegen / ABI Hints** | `@align`, `@c_layout`, `@packed`, `@inline`, `@hot`, `@cold`, `@multiversion`, `@no_mangle`, `@no_sanitize`, `@tls`, `@thread_local`, `@fast_math`, `@sync_lock_guard` | Backend optimization & ABI directives. |
| **Migrated Library Schemas & Legacy Shims** | `@json`, `@sql`, `@error`, `@from`, `@validate`, `@arg`, `@sensitive`, `@callback_send`, `@callback_sync` | Domain schemas moved to `std.derive` / `std.validate` (RFC-0025); callback annotations superseded by `send fn`/`sync fn` (RFC-0026). Retired tags (`@proves`, `@complexity`, `@view`) are rejected. |

---

## 7. AI-Native Semantic Contract Surface: `kova query --json` v3 (`kova.query.v3`)

`kova query <symbol> --file <path> --json` (and `kova query <symbol> --json --schema=kova.query.v3` / `--schema=v3` / `--semantic`, optionally with `--evidence <path>`) emits a unified `schema: "kova.query.v3"` JSON contract with two Genesis R4 honesty invariants:

1. **Strict Separation of Public Guarantees vs Inferred Facts**:
   - `effects.public_guarantees` contains **only** guarantees explicitly promised by the symbol's public signature/annotations.
   - `effects.inferred_facts` (`{ "status", "guaranteed_no", "may" }`) reports body-inferred properties separately and downgrades to `"NOT_CHECKED"` or `"PARTIAL"` whenever body analysis is incomplete (generic templates, `extern`, bodyless trait methods, `@effects_of` polymorphism, unresolved callee summaries, or offline index fallback).
2. **Explicit `NOT_CHECKED` & Evidence Freshness Honesty**:
   - Every response includes an `evidence` object recording `source` (`live_hir` | `offline_index`), `freshness` (`FRESH` | `STALE` | `MISSING`), `stale` (`bool`), `coverage` (`COMPLETE` | `PARTIAL` | `NONE`), `source_digest`, `missing_summaries`, and per-analysis `analyses` statuses.
   - Any analysis that did not run — or whose external evidence digest is stale/expired against the current source file — is explicitly reported as `"NOT_CHECKED"`, never implied green.

```json
{
  "schema": "kova.query.v3",
  "schema_version": 3,
  "query": "Worker.start",
  "found": true,
  "symbol": "demo.payments.Worker.start",
  "kind": "method",
  "signature": "@no_io @no_alloc @no_suspend pub fn start(mut self) -> i64",
  "file": "payments.kova",
  "line": 42,
  "evidence": {
    "source": "live_hir",
    "freshness": "FRESH",
    "stale": false,
    "coverage": "COMPLETE",
    "source_digest": "<blake3-hex>",
    "missing_summaries": [],
    "analyses": {
      "effects_public": "CHECKED",
      "effects_inferred": "CHECKED",
      "ownership": "CHECKED",
      "contracts_static": "CHECKED",
      "contracts_formal": "NOT_CHECKED",
      "budgets": "CHECKED",
      "state_machine": "CHECKED",
      "security": "CHECKED"
    }
  },
  "effects": {
    "status": "CHECKED",
    "public_guarantees": ["no_io", "no_alloc", "no_suspend"],
    "inferred_facts": {
      "status": "CHECKED",
      "guaranteed_no": ["no_io", "no_global_mut", "no_alloc", "no_suspend", "no_panic"],
      "may": []
    },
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
    "is_sync": true,
    "is_thread_bound": false,
    "params": [{"name": "self", "type": "Worker", "mode": "mut_borrow"}],
    "destructor": "Drop::drop"
  },
  "contracts": {
    "public_guarantees": {
      "requires": ["self.limit >= 0"],
      "ensures": ["result >= 0"],
      "invariants": ["self.limit >= 0"]
    },
    "requires": ["self.limit >= 0"],
    "ensures": ["result >= 0"],
    "invariants": ["self.limit >= 0"],
    "verify_status": "checked_static",
    "formal_verify_status": "NOT_CHECKED"
  },
  "budgets": {
    "declared": true,
    "max_heap_allocs": 0,
    "max_stack_bytes": 256,
    "allow_recursion": false,
    "status": "checked_static"
  },
  "state_machine": { "...": "..." },
  "security": {
    "secret_params": [],
    "untrusted_params": [],
    "sensitive_fields": ["api_key_hash"],
    "sanitizes": false,
    "lock_order": null
  },
  "layer": "domain.payments"
}
```

### Backwards Compatibility
- `kova query <symbol> --json` (default `schema_version: 2`) remains byte-for-byte compatible for existing Type-Card consumers.
- `kova query <symbol> --json --schema=3` preserves the compact v3 std/x index contract (`ownership`, `data_movement`, `failure`) and strict 512/1536/8192-byte caps.
- `kova query <symbol> --file <path> --json` and `kova query <symbol> --json --schema=kova.query.v3` (aliases: `--schema=v3`, `--semantic`) emit the full `schema: "kova.query.v3"` semantic contract with evidence honesty.
