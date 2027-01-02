# Manager PCO, Optimization Receipts, and PGO-Aware Translation Validation

This document specifies how Kova 0.5.3 turns live, provider-bound Manager proofs
(`RFC-MGR-07` / `MGR-S4`) into safe, auditable check elimination without
weakening unverified callers, sanitizer builds, or the 5-package Stage-1 DAG.

## 1. FactKind expansion and canonical SiteKey binding

`compiler/verify/proof_api.kova` (Layer 0) extends `FactKind` with four Manager
predicates:

| `FactKind` | `predicate_name` | `operation_kind` | Scalar width / signedness |
| --- | --- | --- | --- |
| `ValidEpoch` | `valid_epoch` | `manager.epoch` | 64-bit unsigned |
| `LiveHandle` | `live_handle` | `manager.live` | 32-bit unsigned |
| `BudgetReserved` | `budget_reserved` | `manager.budget` | 64-bit unsigned |
| `DisjointRegion` | `disjoint_region` | `manager.disjoint` | Target pointer width unsigned |

`ManagerGuardIdentity` lives in `stage1.verify.proof_api` (Layer 0) so HIR never
depends on PIR or the verifier. `pco_build_site_key` in
`compiler/pir/pco_plan.kova` (Layer 2) remains the sole `SiteKey` constructor,
embedding canonical ordered operands, owner/resource identities, owner-state and
footprint versions, sub-operation contract digest, canonical manager/resource
types, and control-flow/invalidation-frontier digests while enforcing positive
bit widths and unsignedness via `manager_abi`.

Serialized JSON fact tables (`compiler/pir/pco_verified_facts.kova`) remain
diagnostic-only: `pco_fact_kind_from_str` returns `PCO_FACT_UNKNOWN` for Manager
predicates, and `QueryDb.publish_proof_facts` stays closed to external rows.

## 2. Owner-state versions and invalidation rules

`ManagerState` in `compiler/pir/pco_plan.kova` and the typed guard recognizer in
`compiler/pir/manager_guard.kova` bind every candidate fact to an owner-state
version and footprint version. Any intervening invalidator bumps the version and
retains the guard with an explicit rejection reason:

| Intervening event | Invalidated facts | Rejection reason |
| --- | --- | --- |
| Arena `reset` or `destroy` | `ValidEpoch`, `DisjointRegion` | `stale_epoch` |
| Pool `remove` (`release`) or `reuse` (`acquire`) | `LiveHandle` | `stale_epoch` |
| Reservation `spend` (`settle`) or ledger `rotate` | `BudgetReserved` | `reservation_consumed` |
| Borrow-flag mutation (`borrow_write`), ownership `transfer`, aliasing write, `yield` suspension, unknown FFI call | Potentially overlapping owner/resource facts | `alias_interference` |
| Uncovered cleanup (`defer`, `errdefer`, drop glue) | Enclosing candidate | `uncovered_cleanup` |
| Provider revocation, missing/mismatched `@ensures`, impure provider body | Dependent facts | `provider_suspended` |
| `@trusted_premise`, builtin `assume`, or axiom usage | Dependent facts | `trusted_dependency` |
| Non-release, sanitizer (`--sanitize*`), `--pgo*`, or failed lowering | Enclosing candidate | `unvalidated_lowering` |

At CFG joins, `ManagerState.intersect` retains only facts whose kind, identity,
owner version, and footprint version agree across predecessors with no prior
rejection; any mismatch invalidates the cell.

## 3. Live provider-bound publication and private specialization

`QueryDb.publish_verified_proof_bundle` (`compiler/kova_query_graph.kova`, Layer
4) unifies Manager proof publication behind the live `ProofSession`,
`resolve_managers`, `prepare_managers`, and `discharge_managers` pipeline:

1. `manager_guard` recognizes repeated scalar Manager guards directly from typed
   HIR IDs (never source spans or diagnostic strings) and reconstructs the
   exact bit-vector formula from the resolved provider body.
2. `prove_manager` discharges the provider via live Z3 verification, enforces
   Mode A exact coverage with no trusted premises or axioms, checks real Z3
   premise consistency (`premises_consistent`) on the guarded prefix, and proves
   the repeated-guard theorem.
3. `pco_prepare_verified` (`compiler/pir/cbpir_emit.kova`) consumes both the
   verifier-populated `DomainMap[String, VerifiedFactV1]` and the independent
   live `DomainMap[u32, ManagerProviderAuthority]` registry populated directly
   by `prove_manager` from discharged `ManagerEvidence` (never reconstructed
   from candidate rows). `pco_accept_manager` checks every candidate provider
   digest against the independent live provider authority, reconstructs
   `guard_id`, `policy_digest`, `cleanup_digest`, and `VcDescriptorV1` key
   exclusively from the independent provider authority (never self-referencing
   candidate `evidence.*` digests), and inserts a single-use guard token into a
   private HIR attribute view. Both `pco_accept` and `pco_prepare` reject
   Manager predicates outright.
4. `pco_take_managers` and `specialize_manager` (`compiler/pir/pco_manager.kova`)
   clone a private HIR table view (`private_manager_view`) and synthesize a
   compiler-private, prunable-local specialization named
   `kova_fn_callee_verified$m$<predicate>_<site_key>` for the approved call site
   only. Using the compiler's `$m$` prunable-local convention ensures strict
   LLVM `InternalLinkage` (`define internal`, never `weak_odr`), preventing
   other objects in the same link from resolving the elided helper while leaving
   the original checked callee untouched for unverified callers.
5. `manager_physical_sites` decodes the emitted CBPIR blob and verifies that
   every accepted Manager row maps to exactly one prunable-local specialization
   (`cgu_is_prunable_local`) called once by its owning caller alongside at least
   one checked call; `tv_validate_artifact` additionally enforces `define internal`
   linkage in emitted LLVM IR.

## 4. OptimizationEvidenceManifestV1 audit receipts

`compiler/optimization_evidence.kova` emits `OptimizationEvidenceManifestV1`
(`schema: "kova.optimization-evidence.v1"`) on stderr prefixed with
`optimization-evidence: ` once per package publication after materializing and
validating the CBPIR artifact.

Each candidate guard produces one entry recording `site_key`, `operation_kind`,
`fact_kind`, `guard_id`, `input_cbpir_digest`, and `output_cbpir_digest`.
- Elided sites record `decision: "elided"`, `vc_key`, `contract_digest`,
  `provider_evidence_digest`, `cleanup_plan_digest`, `proof_kind: "Exact"`,
  `trust_mode: "ModeA"`, and `coverage: "Complete"`, and require
  `input_cbpir_digest != output_cbpir_digest`.
- Retained sites record `decision: "retained"` and an explicit
  `rejection_reason`.
- `emit` consumes accepted rows from a one-shot map and fails closed if any
  accepted row is orphaned or duplicated, revoking the snapshot.

## 5. PGO-aware translation validation interface

`compiler/llvm_ir_tv.kova` (Layer 3, `kova_llvm`) exposes `PgoReplayMode`,
`PgoReplayReceiptV1`, `tv_validate_pgo_replay`, and `tv_pgo_receipt_matches`
without importing Layer-4 PGO codecs:

1. Validates the reference CBPIR blob and unmodified reference LLVM IR through
   `tv_validate_artifact` and rejects uncovered operations (`!base.passed`),
   sanitizer builds, or missing plan digests.
2. Checks exact permitted deltas line-by-line between reference and
   profile-aware LLVM IR without stripping arbitrary metadata or instructions:
   - `AnnotationOnly`: permits only exact `!kova.pgo !{i32 2048}` (`CBPIR_FN_HOT`)
     or `!kova.pgo !{i32 4096}` (`CBPIR_FN_COLD`) function temperature
     annotations on `define` lines and `, !kova.pgo !{i32 <y>, i32 <n>}`
     weights on `br i1` lines.
   - `TrainingInstrumented`: verifies all reference lines appear verbatim in
     order, tracks unique per-site probe IDs with 1-to-1 reconciliation against
     `@.kpgo.<id>.{slot,key,site}` globals, parses the complete restricted
     constant-string grammar (array length, element type, hex escapes, exact
     closing quote with no trailing constructs), and reconciles registration
     globals and declarations.
3. Separately binds `mode`, `translation` (pre-optimization coverage and
   consumed PCO facts), `pco_plan_digest`, `pgo_plan_digest`,
   `profile_bindings`, `training_probes`, `reference_digest`, `output_digest`,
   and an independently hashed `optimized_object_digest`. Layer-4
   `driver_build.build_validate_pgo_translation` and `kova_query_build` wire
   both `AnnotationOnly` (`--pgo-use`) and `TrainingInstrumented` (`--obs=train`)
   to this Layer-3 validator at the pre-optimization boundary.

## 6. Release policy

Manager guard elision is enabled only in unsanitized `--release` builds with
`--use-verified-facts=live` and no `--pgo*` flag. Debug builds, sanitizer
builds, unavailable-solver builds (which still discover candidates and emit
retained-only `provider_suspended` manifests), and JSON sidecar imports retain
all runtime checks.
