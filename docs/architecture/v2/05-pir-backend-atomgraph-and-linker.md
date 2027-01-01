# SDD-05 — Kova Compiler v2
## Immutable `DefPir`, Mid-End Pass Contracts, Summary-Driven Codegen, Unified Direct Native Backend and Incremental Linking

| Document property | Value |
|---|---|
| Status | Proposed implementation specification |
| Repository revision | `30b0659ada4e5d5712a3aa9e89b92d16df6f14cb` |
| Architectural baseline | Compiler v2 blueprints, Parts 1 and 2 |
| Primary delivery | `0.5.4` Core |
| Incremental disk linker qualification | `0.5.5+` |
| Compatibility policy | Breaking internal API and cache-format replacement |
| Implementation languages | Kova, narrowly scoped C/C++ bridges, CMake |
| Performance targets | Direct Native 2–3 ms/CGU, eligible warm disk link ≤10 ms |

**Inspection boundary.** This specification was prepared through read-only inspection of the pinned checkout. No repository files were modified, no builds or tests were run, and no commits were created. Performance numbers below are acceptance targets. Proposed declarations, binary formats, IPC limits and implementation decisions are normative design choices for this SDD unless explicitly identified as existing behavior.

---

# 0. Architectural decisions

## 0.1 Binding invariants

1. `DefPir` is the immutable, executable semantic representation of a single instantiated function.
2. `CbpirBlob` is an optional serialization of validated PIR, used at explicit persistence, inspection, compatibility and LLVM boundaries.
3. The ordinary local Direct build path performs zero mandatory CBPIR serialization and deserialization.
4. Published PIR, codegen summaries and object graphs have immutable owners independent of worker scratch.
5. Backend planning consumes `CguPlanSummary` and object CAS manifests before requesting function PIR.
6. A Direct Native backend analyzes each selected function once. Instruction selection consumes the resulting typed records.
7. All native code destinations consume the same `AtomGraph` representation.
8. Native linking has no dependency on `LilCgu`, LLVM IR, LLVM optimization pipelines or parent-process `TargetMachine` construction.
9. Stage-1 imports exactly the existing seven allocation-free `kova_isa` L1 files.
10. An unsupported incremental edit invokes the trusted full linker. An invalid compiler artifact produces a diagnostic or is regenerated from trusted inputs before linking.

These decisions implement the architectural direction in:

- `docs/architecture/compiler-v2-query-mem-blueprint.md:55-74,77-98,106-108`
- `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:55-72,81-90,102-107,118-128`

## 0.2 Target pipeline

```text
                    Semantic projections
                            │
                     InstanceKey
                            │
                  ┌─────────▼─────────┐
                  │ Plan-summary CAS  │
                  └─────────┬─────────┘
                            │
                   CguPlanSummary
                            │
              Reachability + ABI + ownership
                            │
                          CguKey
                            │
                      Object CAS
                      /        \
                    Hit         Miss
                     │            │
                     │      demand DefPir
                     │            │
                     │     ┌──────┴──────┐
                     │     │             │
                     │   Direct         LLVM
                     │     │             │
                     │ FnAnalysis    CbpirBlob
                     │     │             │
                     │   ObjUnit     Codegen worker
                     │     │             │
                     │ AtomGraph         │
                     │    / │ \          │
                     │   /  │  \         │
                     │ Runner Live Object writer
                     │             │     │
                     └─────────────┴─────┘
                                  │
                              LinkTarget
                                  │
                      Incremental link eligible?
                            /            \
                          Yes             No
                           │               │
                  Kova disk patch     Isolated LLD
                           │               │
                           └───────┬───────┘
                                   │
                         Atomic publication
```

Fresh semantic changes can invalidate a plan-summary producer. That producer performs the necessary lowering to establish the new summary. A valid summary dependency chain must never re-materialize PIR to look up an object.

The distinction is important for instrumentation. Summary reconstruction, PIR materialization and object generation are separate operations.

## 0.3 Existing costs and replacement points

| Existing implementation | Observed responsibility | Replacement |
|---|---|---|
| `compiler/pir/hir_to_cbpir.kova:1127-1142` | Whole-package mutable intern pool | Per-instance builder and immutable table segments |
| `compiler/pir/hir_to_cbpir.kova:1233-1237` | Serializes structured PIR for cleanup verification | In-memory cleanup verifier |
| `compiler/pir/hir_to_cbpir.kova:1323-1325` | Mandatory final serialization | Freeze `DefPir` |
| `compiler/kova_query_build.kova:3885-3912` | Loads and validates package blobs before reachability | Load summary rows |
| `compiler/kova_query_build.kova:4040-4075` | Partitions, scans ABI and computes shard digests before CAS lookup | Summary-only planning |
| `compiler/direct_aarch64/arm64_lower.kova:994-1021,1065-1077` | Multiple instruction scans | Fused `FnAnalysis` |
| `compiler/pir/cbpir_format.kova:893-915` | Per-byte word emission | Checked bulk writer |
| `compiler/kova_query_build.kova:2925-2931` | Creates a CGU to link objects | `LinkTarget` |
| `compiler/llvm_lower_link.kova:395-445` | CGU-owned linker error and target state | Standalone link service |
| `compiler/llvm_worker.kova:401-423` | Temporary request file and fresh worker per link | Persistent bounded IPC |

---

# 1. Immutable PIR and explicit mid-end pass contracts

**Logical package** `kova.pir`  
**Architecture layer** L5

## 1.1 Common representation conventions

All proposed Kova definitions use ordinary borrowed parameters, `mut` for exclusive mutation and `move` for ownership transfer.

The following fundamental storage records are shared by the PIR, planning and native backend domains.

```kova
package kova.core

@repr(.c)
pub struct Digest256 {
    pub bytes: [32]u8,
}

@repr(.c)
pub struct Range32 {
    pub start: u32,
    pub len: u32,
}

@repr(.c)
pub struct Range64 {
    pub start: u64,
    pub len: u64,
}

pub struct StableDefKey {
    pub digest: Digest256,
}

pub struct StablePkgKey {
    pub digest: Digest256,
}

pub struct InstanceKey {
    pub digest: Digest256,
}

pub const ID_NONE: u32 = 0xffffffff
```

The storage layer provides the following new internal primitive.

```kova
package kova.storage

pub struct FrozenRows[T] {
    base: *const T,
    count: u32,
}

pub struct FrozenBytes {
    base: *const u8,
    count: u32,
}
```

`FrozenRows[T]` and `FrozenBytes` are private-construction, immutable descriptors pointing into an owning island or immutable segment.

Required operations:

```kova
fn len[T](rows: FrozenRows[T]) -> u32

fn row[T](rows: FrozenRows[T], id: u32)
    -> Result[T, StorageError]

fn checked_range[T](rows: FrozenRows[T], r: Range32)
    -> Result[[]T, StorageError]

fn checked_bytes(bytes: FrozenBytes, r: Range32)
    -> Result[[]u8, StorageError]
```

These are interface signatures for the new storage facade. Raw addresses never appear in persisted formats.

### Ownership rules

- A frozen root contains POD values, ranges and references into its own backing.
- No worker-owned `DomainVec`, `DomainMap`, `DomainBytes`, file descriptor, mutex, process handle or destructor-dependent resource may be embedded in the root.
- A long-lived owner holds the island lease and any separately retained immutable dependencies.
- Borrowed views cannot be stored independently of that owner.
- Scratch storage may be released immediately after successful publication.
- All address arithmetic, row counts and byte ranges are validated before publishing a frozen root.

The existing lifecycle requirement is particularly important because island reclamation does not execute arbitrary root destructors.

**Evidence:** `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:29-33,81-93`.

---

## 1.2 Exact `DefPir` representation

The present `CbpirInternPool` combines mutable interning tables, program records, temporary instruction links and proof certificates.

**Evidence:** `compiler/pir/cbpir_format.kova:863-886`.

The replacement separates these responsibilities.

### 1.2.1 Immutable referenced tables

```kova
package kova.pir

pub struct PirSymbol {
    pub text: Range32,
    pub hash: u64,
}

pub struct PirType {
    pub kind: u8,
    pub flags: u8,
    pub tag_bits: u16,
    pub align: u32,
    pub name: u32,
    pub package_symbol: u32,
    pub first: u32,
    pub second: u32,
    pub extra: Range32,
    pub structural_key: Digest256,
}

pub struct PirField {
    pub name: u32,
    pub ty: u32,
    pub align: u32,
    pub flags: u32,
}

pub struct PirVariant {
    pub name: u32,
    pub params: Range32,
    pub tag: u32,
}

pub struct PirConstant {
    pub bits_or_offset: u64,
    pub len_or_high: u32,
    pub ty: u32,
}

pub struct PirTypeLayout {
    pub size: u64,
    pub align: u32,
    pub flags: u32,
    pub payload_or_fields: Range32,
}

pub struct PirFieldLayout {
    pub declaration_index: u32,
    pub byte_offset: u32,
    pub size: u32,
    pub flags: u32,
}

pub struct PirDecl {
    pub key: InstanceKey,
    pub name: u32,
    pub link_name: u32,
    pub export_name: u32,
    pub ret_ty: u32,
    pub params: Range32,
    pub declaration_span: u32,
    pub tls_destructor: u32,
    pub flags: u32,
    pub effects: u64,
    pub stackless_role: u8,
    pub shared_mono: bool,
    pub abi_digest: Digest256,
}

pub struct PirGlobal {
    pub key: Digest256,
    pub kind: u8,
    pub flags: u8,
    pub name: u32,
    pub target_name: u32,
    pub ty: u32,
    pub extra: Range32,
    pub context_id: u64,
}

pub struct PirFile {
    pub path: u32,
    pub flags: u32,
    pub source_digest: Digest256,
}

pub struct PirTables {
    pub strings: FrozenBytes,
    pub symbols: FrozenRows[PirSymbol],
    pub types: FrozenRows[PirType],
    pub fields: FrozenRows[PirField],
    pub variants: FrozenRows[PirVariant],
    pub constants: FrozenRows[PirConstant],
    pub declarations: FrozenRows[PirDecl],
    pub globals: FrozenRows[PirGlobal],
    pub type_extra: FrozenRows[u32],
    pub global_extra: FrozenRows[u32],
    pub layouts: FrozenRows[PirTypeLayout],
    pub field_layouts: FrozenRows[PirFieldLayout],
    pub files: FrozenRows[PirFile],
    pub digest: Digest256,
}
```

`PirTables` is immutable. The initial implementation may compact a function's referenced records into a private table segment. A later implementation may share interned table segments using independently retained leases.

The initial private-segment implementation is preferred for bootstrap simplicity.

### 1.2.2 Function-local PIR

```kova
pub struct PirSpan {
    pub line: u32,
    pub column: u32,
    pub file: u32,
}

pub struct PirScope {
    pub parent: u32,
    pub span: u32,
}

pub struct PirBlock {
    pub instructions: Range32,
    pub tail: u32,
    pub cleanups: Range32,
    pub flags: u32,
}

pub struct PirInst {
    pub opcode: u16,
    pub flags: u16,
    pub result: u32,
    pub ty: u32,
    pub op0: u32,
    pub op1: u32,
    pub op2: u32,
    pub span: u32,
    pub scope: u32,
    pub origin: u32,
}

pub struct PirOrigin {
    pub operation_id: Digest256,
    pub source_operation: Digest256,
    pub transform: u16,
    pub ordinal: u16,
}

pub struct CleanupBinding {
    pub inst: u32,
    pub role: u32,
    pub destination: u32,
    pub root: u32,
    pub owner: u32,
    pub kind: u32,
    pub path: Range32,
}

pub struct PirProofUse {
    pub operation_id: Digest256,
    pub site_digest: Digest256,
    pub vc_digest: Digest256,
    pub environment_digest: Digest256,
    pub conclusion_digest: Digest256,
    pub authority_kind: u8,
    pub eliminated_flags: u16,
    pub certificate_index: u32,
}

pub struct DefPir {
    pub key: InstanceKey,
    pub definition: StableDefKey,
    pub package: StablePkgKey,
    pub declaration: u32,
    pub entry_block: u32,
    pub module_flags: u32,
    pub representation: u8,
    pub pointer_bytes: u8,

    pub tables: PirTables,
    pub blocks: FrozenRows[PirBlock],
    pub instructions: FrozenRows[PirInst],
    pub block_instructions: FrozenRows[u32],
    pub operands: FrozenRows[u32],
    pub cleanup_lists: FrozenRows[u32],
    pub cleanup_bindings: FrozenRows[CleanupBinding],
    pub cleanup_paths: FrozenRows[u32],
    pub spans: FrozenRows[PirSpan],
    pub scopes: FrozenRows[PirScope],
    pub origins: FrozenRows[PirOrigin],
    pub proofs: FrozenRows[PirProofUse],

    pub coroutine: Option[CoroutineProducts],

    pub source_digest: Digest256,
    pub ir_digest: Digest256,
    pub code_digest: Digest256,
    pub abi_digest: Digest256,
    pub proof_digest: Digest256,
    pub debug_digest: Digest256,
}

@unique
pub struct DefPirOwner {
    island: FrozenIsland[DefPir],
}

@unique
pub struct CbpirBlob {
    bytes: DomainBytes,
    schema: Digest256,
    content: Digest256,
}
```

`representation` has exactly three legal values.

| Value | Representation |
|---:|---|
| 0 | Structured synchronous PIR |
| 1 | Raw SSA |
| 2 | Verified post-split coroutine helper or wrapper |

A `DefPir` owns one body. A coroutine family owns separate `DefPir` results for its generated helpers, linked through stable instance identities.

An imported declaration has a `PirDecl`, with no fabricated empty `DefPir`.

### 1.2.3 Index spaces

| Index | Interpretation |
|---|---|
| `PirInst.result` | Function-local SSA value ID |
| `PirInst.ty` | `tables.types` |
| `PirInst.span` | Function-local `spans` |
| `PirInst.scope` | Function-local `scopes` |
| `PirInst.origin` | Function-local `origins` |
| `PirBlock.instructions` | `block_instructions` |
| `PirBlock.cleanups` | `cleanup_lists` |
| Function reference operand | `tables.declarations` |
| Symbol reference operand | `tables.symbols` |
| Extra operand range | Function-local `operands` |
| Persistent function reference | `InstanceKey` |

The in-memory PIR retains the existing numeric opcode semantics to avoid introducing a second instruction language. All opcode-specific operand shapes belong to a closed, typed operand descriptor table covering all 118 existing opcodes.

The descriptor table must distinguish:

```kova
pub enum PirOperandKind {
    Absent,
    Immediate,
    Value,
    Instruction,
    Block,
    Declaration,
    Symbol,
    Type,
    Constant,
    Global,
    OperandStart,
    OperandLength,
    Flags,
}

pub enum PirOperandListKind {
    None,
    Values,
    Tagged,
    PhiPairs,
    SwitchArms,
    MatchArms,
    AtomicOperands,
    CleanupPaths,
}

pub struct PirOperandSpec {
    pub op0: PirOperandKind,
    pub op1: PirOperandKind,
    pub op2: PirOperandKind,
    pub list: PirOperandListKind,
    pub flag_selector: u16,
}
```

The descriptor is selected using `(opcode, flags)`. Every encoder, decoder, reference collector and verifier uses the same descriptor.

**Important source discrepancy.** The human-readable `ops` descriptions in `cbpir_schema.json` cannot independently define executable operand semantics. For example, the current `CALL_RESOLVED` producer and verifier use `op0/op1` for the argument range and `op2` for the callee.

**Evidence:**

- `compiler/pir/cbpir_schema.json:1401-1403,1479-1481`
- `compiler/pir/hir_to_cbpir_expr.kova:2082-2087,2606-2610`
- `compiler/pir/cbpir_verify.kova:966-986`

The new operand descriptor table must be qualified against actual producer and verifier behavior. Keep it separate from the v1 schema during generator parity qualification.

### 1.2.4 Immutable publication algorithm

1. Acquire T3 scratch with an explicit ledger grant.
2. Construct the mutable function builder using pre-sized or segmented storage.
3. Run the complete pass pipeline.
4. Compute the exact transitive closure of referenced types, declarations, constants, globals and source records.
5. Assign deterministic local indices and rewrite all references through the operand descriptor table.
6. Calculate exact final table sizes with checked arithmetic.
7. Allocate destination T2 backing once and copy or transfer validated records.
8. Verify all ranges and reject references to scratch, mutable handles or unretained segments.
9. Compute semantic and content digests over canonical logical rows.
10. Freeze the island, publish the owner transactionally, then reset T3 scratch.

No encode/decode detachment is permitted.

### Digest separation

| Digest | Covered material |
|---|---|
| `source_digest` | Source/HIR inputs establishing the function revision |
| `ir_digest` | Complete canonical PIR including origins and semantic metadata |
| `code_digest` | Emission-relevant instructions, operands, layouts, constants, effects and generated helpers |
| `abi_digest` | Physical calling convention and externally observable layout |
| `proof_digest` | Actual consumed proof decisions |
| `debug_digest` | Spans, scopes, files, debug naming and remapping policy |

A source-location-only edit can preserve `code_digest`. Debug-enabled object keys must still account for `debug_digest`.

---

## 1.3 Explicit mid-end pass contracts

### 1.3.1 Contract definitions

```kova
package kova.pir

pub enum PirPhase {
    Hir,
    Lowered,
    Verified,
    ProofApplied,
    Preoptimized,
    RangeAnalyzed,
    BoundsOptimized,
    Multiversioned,
    StructuredVerified,
    CoroutinePlanned,
    CoroutineSplit,
    PostSplitVerified,
    Frozen,
    Encoded,
}

pub enum PassId {
    Lower,
    Verify,
    EligiblePco,
    Preopt,
    RangeBce,
    Bce,
    Multiversion,
    StructuredVerify,
    CoroutinePlan,
    CoroutineSplit,
    PostSplitVerify,
    Freeze,
    EncodeCbpir,
}

pub enum PassAuthority {
    Structural,
    LocalRange,
    VerifiedFact,
    LiveManager,
    CoroutineCertificate,
    Serialization,
}

pub enum PassFailure {
    Reject,
    RetainRuntimeCheck,
    RetryConservative,
}

pub struct PassContract {
    pub id: PassId,
    pub version: u32,
    pub input: PirPhase,
    pub output: PirPhase,

    pub requires: u64,
    pub provides: u64,
    pub preserves: u64,
    pub invalidates: u64,

    pub authority_mask: u32,
    pub failure: PassFailure,
    pub may_change_cfg: bool,
    pub may_change_abi: bool,
    pub may_create_defs: bool,
    pub may_elide_checks: bool,
    pub deterministic: bool,
    pub scratch_limit: u64,
}

pub struct PassReceipt {
    pub id: PassId,
    pub version: u32,
    pub before: Digest256,
    pub after: Digest256,
    pub dependencies: Digest256,
    pub evidence: Digest256,
    pub preserved_facts: u64,
    pub changed: bool,
}
```

### Fact mask

| Bit | Fact |
|---:|---|
| 0 | Tables and references valid |
| 1 | Type consistency |
| 2 | CFG and SSA well formed |
| 3 | Ownership and cleanup valid |
| 4 | Effect and suspension consistency |
| 5 | Stable operation origins |
| 6 | Proof bindings valid |
| 7 | Local range analysis valid |
| 8 | Dominance and escape analysis valid |
| 9 | ABI signature finalized |
| 10 | Coroutine plan valid |
| 11 | Coroutine certificate valid |
| 12 | Post-split invariants |
| 13 | Immutable ownership valid |
| 14 | Canonical content digests valid |
| 15 | Wire encoding valid |

Each pass consumes a builder in exactly one legal phase. The executor checks its input mask, updates facts using its contract and records a receipt.

```text
require phase == contract.input
require (facts & requires) == requires
require (provides & invalidates) == 0

execute pass

facts = (facts & preserves & ~invalidates) | provides
phase = contract.output
```

A pass changing the CFG must invalidate dominance, liveness and range analysis whenever their validity cannot be independently established.

Pass execution occurs inside one definition query or tightly coupled coroutine-family query. These passes do not create one QueryDb node per instruction or local analysis.

### 1.3.2 Mandatory ordering

| # | Pass | Inputs and obligations | Permitted effects |
|---:|---|---|---|
| 1 | Lower | Checked HIR, instance substitutions, effects, ownership, cleanup plan | Create explicit checked PIR and origins |
| 2 | Verify | Lowered PIR | Verify tables, CFG, types, ownership and effects |
| 3 | Eligible PCO | Verified PIR and live proof context | Apply individually authorized check removals and private variants |
| 4 | Preopt | Proof-applied PIR | Constant folding, canonicalization, specialization decisions |
| 5 | Range BCE | Preoptimized PIR | Certified local range conclusions |
| 6 | BCE | Range-analyzed PIR | Dominating-guard and escape-aware bounds elimination |
| 7 | Multiversion | Optimized structured PIR | Generate implementation variants, resolver and cache globals |
| 8 | Structured Verify | All structured bodies and generated declarations | Revalidate types, cleanup, effects, origins and ABI candidates |
| 9 | Coroutine Planning | Verified structured bodies and suspension SCC | Produce immutable coroutine planning records |
| 10 | Coroutine Split | Coroutine planning records | Generate init, resume, destroy, adapters and synchronous wrappers |
| 11 | Post-Split Verify | Complete generated family | Validate emitted CFG, cleanup, storage and physical ABI |
| 12 | Freeze | Verified final PIR | Publish immutable function results and summaries |
| 13 | Optional CBPIR encode | Frozen results | Produce an independently owned v1 wire blob |

Current ordering evidence:

- `compiler/pir/hir_to_cbpir.kova:1201-1244`
- `compiler/pir/hir_to_cbpir.kova:1246-1269`
- `compiler/pir/hir_to_cbpir.kova:1271-1325`

The breaking change moves PCO application out of incidental lowering-time control flow and introduces an explicit initial verification boundary.

### Required verification checks

Initial and structured verification cover the existing verifier responsibilities:

- Reference and range integrity.
- Result ID uniqueness and valid uses.
- Block edges, terminators, PHI predecessors and dominance.
- Operand types and place projections.
- Closure environment type and calling convention.
- Vtable global references.
- Cleanup and defer obligations.
- Suspension-effect propagation.
- Origin preservation.

**Evidence:** `compiler/pir/cbpir_verify.kova:1-10,918-1001`, `compiler/pir/verify_types.kova:763`.

### Checked-only mode

For the current `$fv.checked` semantics:

- PCO is disabled.
- Preoptimization uses the checked-arithmetic variant.
- Range BCE and BCE execute as identity transitions.
- Multiversioning, mandatory verification and coroutine splitting remain active.
- The checked-only mode participates in the recipe and code-generation keys.

**Evidence:** `compiler/pir/hir_to_cbpir.kova:1220-1244`, `compiler/pir/cbpir_preopt.kova:330-338`.

### Generated definitions

All generated definitions require stable origins.

```text
generated_instance =
    H("kova.generated-instance.v1",
      parent_instance,
      generated_role,
      variant_features,
      stable_site_identity,
      deterministic_ordinal)
```

The generator must never derive persistent identity from mutable function-table position.

---

## 1.4 Range BCE, PCO and Manager-PCO authority

These are distinct authorization domains.

| Property | Range BCE | Ordinary PCO | Manager-PCO |
|---|---|---|---|
| Provider | Local PIR analysis | Verified facts service | Verifier and live manager provider |
| Requires solver | No | According to proof kind | Yes, exact authorized operation |
| Primary identity | PIR operation and CFG | `SiteKey` and VC | `SiteKey`, provider operation and reconstructed VC |
| Authority lifetime | Current verified PIR | Current validated proof environment | Live provider generation and verifier session |
| Failure | Preserve check | Preserve check or required diagnostic | Preserve original route or required diagnostic |
| Persisted report alone sufficient | No | No | No |

### 1.4.1 Range BCE

The range engine may remove a check only after establishing:

1. The induction variable's initial value and update.
2. Signedness and bit width.
3. The controlling loop comparison.
4. A dominating guard.
5. Absence of invalidating writes to the index, slice length, aliases and relevant globals.
6. Correct behavior under checked arithmetic.
7. A matching independently reconstructed certificate.

```kova
pub struct LocalRangeProof {
    pub operation: Digest256,
    pub source_ir: Digest256,
    pub induction: u32,
    pub initial_value: i64,
    pub step: i64,
    pub lower_bound: i64,
    pub upper_bound: i64,
    pub comparison: u16,
    pub bit_width: u16,
    pub signed: bool,
    pub dominating_guards: Range32,
    pub invalidating_writes: Digest256,
    pub conclusion: Digest256,
}
```

The existing implementation already contains the essential independent derivation pattern.

**Evidence:** `compiler/pir/range_certificate.kova:139-160`, `compiler/pir/pir_range_bce.kova:569-587`.

The general BCE pass must preserve the existing per-function scratch reclamation discipline.

**Evidence:** `compiler/pir/cbpir_opt_bce.kova:2995-3033`.

### 1.4.2 Ordinary PCO

Eligibility requires:

- Nonempty source, dependency and configuration digests.
- Current function and operation identity.
- Matching operand and type identities.
- Matching signedness, bit width and target.
- Matching VC key in the verifier-owned fact table.
- Accepted proof mode and complete coverage.
- Consistent premises.
- Current dependency digest.
- No manager-specific predicate accepted through this path.

Until pointer-width-aware proof encoding is qualified, retain the current rejection of non-64-bit overflow proofs.

**Evidence:** `compiler/pir/pco_plan.kova:55-71,149-171`.

### 1.4.3 Manager-PCO

```kova
pub struct ManagerAuthorizationRef {
    pub provider_id: u32,
    pub operation_id: u32,
    pub generation: u64,
    pub provider_key: Digest256,
    pub implementation: Digest256,
    pub provider_graph: Digest256,
    pub contract: Digest256,
    pub hir_contract: Digest256,
    pub cleanup: Digest256,
    pub policy: Digest256,
    pub solver: Digest256,
    pub vc: Digest256,
}
```

A reference is an identity record. The verifier-owned registry supplies the live authorization.

For each manager elision:

1. Resolve the active provider and verify its generation.
2. Reject revoked providers.
3. Reconstruct the operation, resource identities, owner versions, footprint versions and path from current HIR facts.
4. Reconstruct guard and cleanup digests.
5. Reconstruct the verifier's VC descriptor.
6. Match evidence, provider authority and verified fact table independently.
7. Require `Exact`, `ModeA`, `Complete`.
8. Apply specialization only to the authorized successful route.
9. Verify that the generated physical operation maintains the same guard and resource contract.

**Evidence:** `compiler/pir/pco_plan.kova:73-146`, `compiler/pir/manager_guard.kova:1-2,87`, `compiler/pir/pco_manager.kova:56-62,106`.

### 1.4.4 Proof consumption digest

Each optimized operation contributes one canonical record.

```text
ProofConsumptionDigest =
    H("kova.proof-consumption.v2",
      ordered [
        instance,
        operation,
        check_kind,
        authority_family,
        site_digest,
        vc_digest,
        environment_digest,
        provider_digest,
        policy_digest,
        cleanup_digest,
        conclusion_digest,
        applied_flags
      ])
```

Exclude transient process IDs, verifier addresses and runtime generation counters from persistent hashes. Those values are checked when acquiring live authority.

An object containing Manager-PCO elisions is eligible for reuse only when the current request re-establishes the corresponding authority. Failure produces a conservative plan with retained checks and a different object key.

A cached artifact cannot issue new proof authority.

---

## 1.5 Coroutine planning and split

The monolithic `PirCoroPlan` currently combines logical slots, liveness, physical mapping, cleanup state, child embedding and origin tracking.

**Evidence:** `compiler/pir/pir_coro_frame.kova:363-427`.

Replace it with six explicit data products.

### 1.5.1 Product 1 — `SuspendSummary`

```kova
pub struct SuspendPoint {
    pub operation: Digest256,
    pub inst: u32,
    pub block: u32,
    pub continuation: u32,
    pub callee: u32,
    pub kind: u16,
    pub state: u32,
    pub result_slot: u32,
}

pub struct SuspendSummary {
    pub instance: InstanceKey,
    pub may_suspend: bool,
    pub published_stackless_abi: bool,
    pub uses_dyn_abi: bool,
    pub uses_closure_abi: bool,
    pub points: FrozenRows[SuspendPoint],
    pub callees: FrozenRows[InstanceKey],
    pub effect_digest: Digest256,
    pub digest: Digest256,
}
```

Suspension sources include:

- Explicit suspend opcodes.
- `SELECT_WAIT`.
- Runtime suspension hooks.
- Resolved calls whose fresh effect summary permits suspension.
- Dynamic invocations using the suspending trait ABI.
- Stackless closure invocations.

**Evidence:** `compiler/pir/pir_coro_frame.kova:301-341`.

Compute suspension using a fresh least fixed point over affected call-graph SCCs.

```text
may_suspend[f] = local_suspend_seed[f]

repeat
    for each affected SCC in dependency order
        may_suspend[f] =
            local_suspend_seed[f]
            OR any(may_suspend[g] for g in suspend_edges[f])
until stable
```

Reinitialize affected SCCs from local seeds after edge deletion. Never accumulate old `true` values indefinitely.

A declared `@no_suspend` function with an actual suspension path fails verification.

### 1.5.2 Product 2 — `LiveAcrossSuspend`

```kova
pub struct SuspensionLiveSet {
    pub state: u32,
    pub resume_words: Range32,
    pub destroy_words: Range32,
    pub cleanup_words: Range32,
}

pub struct LiveAcrossSuspend {
    pub logical_slot_count: u32,
    pub stride_words: u32,

    pub persistent: FrozenRows[u64],
    pub pinned: FrozenRows[u64],
    pub resume_read: FrozenRows[u64],
    pub destroy_read: FrozenRows[u64],

    pub conflict: FrozenRows[u64],
    pub state_sets: FrozenRows[SuspensionLiveSet],
    pub words: FrozenRows[u64],

    pub cfg_digest: Digest256,
    pub digest: Digest256,
}
```

The conflict matrix has exactly:

```text
logical_slot_count × ceil(logical_slot_count / 64)
```

64-bit words, subject to checked multiplication and scratch budgeting.

Compute backwards dataflow on the actual lowered control-flow model.

```text
OUT[b] = union(IN[s] for s in successors[b])

IN[b] = USE[b] union (OUT[b] minus DEF[b])
```

Additional rules:

- A ready edge and pending continuation have the same logical successor.
- Dispatch does not connect unrelated suspension states.
- Destroy and cancellation edges contribute independent live-in sets.
- Passing a child's output address defines that output.
- Subsequent borrowed-address use pins the output.
- Address-escaping, active-borrow and externally visible storage cannot share a slot.

**Evidence:** `compiler/pir/pir_coro_liveness.kova:1-4,34-41,81-102`.

### 1.5.3 Product 3 — `FrameLayout`

```kova
pub struct LogicalFrameSlot {
    pub id: u32,
    pub ty: u32,
    pub name: u32,
    pub origin_inst: u32,
    pub kind: u16,
    pub pinned: bool,
    pub persistent: bool,
}

pub struct PhysicalFrameSlot {
    pub field: u32,
    pub ty: u32,
    pub offset: u64,
    pub size: u64,
    pub align: u32,
    pub storage_class: u8,
}

pub struct FrameLayout {
    pub frame_type: u32,
    pub frame_pointer_type: u32,
    pub size: u64,
    pub align: u32,
    pub header_size: u32,
    pub allocation_pointer: u32,

    pub logical: FrozenRows[LogicalFrameSlot],
    pub physical: FrozenRows[PhysicalFrameSlot],
    pub logical_to_physical: FrozenRows[u32],

    pub scratch_bytes: u32,
    pub abi_digest: Digest256,
    pub digest: Digest256,
}
```

Preserve the existing 64-bit stackless ABI header.

| Field | Offset | Width |
|---|---:|---:|
| `resume_fn` | 0 | 8 |
| `destroy_fn` | 8 | 8 |
| `parent` | 16 | 8 |
| `fn_name` | 24 | 8 |
| `suspend_pt` | 32 | 4 |
| `frame_size` | 36 | 4 |
| `state` | 40 | 4 |
| `flags` | 44 | 4 |
| `out_ptr` | 48 | 8 |
| `cleanup_mask` | 56 | 8 |
| First payload | 64 | Variable |

**Evidence:** `compiler/pir/pir_coro_frame.kova:44-79`.

For 32-bit targets, use the independently verified target layout provider. Do not project the 64-bit offsets onto Wasm32.

#### Physical allocation algorithm

1. Reserve ABI fields.
2. Eliminate unread transient slots.
3. Assign bounded transient scratch to values that cannot survive suspension.
4. Sort remaining logical slots by descending alignment, descending size, ascending logical ID.
5. Place pinned slots exclusively.
6. Reuse a physical slot only when the conflict matrix permits it and storage shapes are compatible.
7. Reserve cleanup extension words and child storage.
8. Reserve the original allocation pointer when frame alignment exceeds 16.
9. Check all size, alignment and field-offset arithmetic.
10. Verify the final target layout independently.

Preserve the current initial scratch limits of 4,096 bytes per transient slot and 8,192 bytes total.

**Evidence:** `compiler/pir/pir_coro_layout.kova:26-33,127-128,152-180`, `compiler/pir/pir_coro_split.kova:593-600`.

### 1.5.4 Product 4 — `ChildEmbeddingPlan`

```kova
pub struct EmbeddedChild {
    pub operation: Digest256,
    pub child: InstanceKey,
    pub initializer: InstanceKey,
    pub offset: u64,
    pub required_bytes: u64,
    pub required_align: u32,
    pub state: u32,
}

pub struct ChildEmbeddingPlan {
    pub eligible: bool,
    pub recursive: bool,
    pub region_field: u32,
    pub region_offset: u64,
    pub region_bytes: u64,
    pub region_align: u32,
    pub children: FrozenRows[EmbeddedChild],
    pub dependency_digest: Digest256,
    pub digest: Digest256,
}
```

Algorithm:

- Build the suspension-child graph.
- Identify recursive SCCs.
- Exclude recursive child activations from in-place embedding.
- Process the remaining DAG in child-first order.
- Require exact validated storage geometry.
- Require child frame alignment ≤16.
- Enforce a 512-byte embedded-frame budget, including transitively embedded storage.
- Share one region across mutually exclusive child activations.
- Require proof that a transferred parent cannot execute or destroy the shared region until its child is popped.
- Use the ordinary allocation route whenever eligibility fails.

**Evidence:** `compiler/pir/pir_coro_embed.kova:13-15,131-173`.

### 1.5.5 Product 5 — `CleanupBitmapPlan`

```kova
pub struct CleanupSite {
    pub site: u32,
    pub operation: Digest256,
    pub logical_slot: u32,
    pub block: u32,
    pub original_inst: u32,
    pub word: u32,
    pub mask: u64,
    pub cleanup_kind: u16,
    pub exit_mask: u16,
}

pub struct CleanupBitmapPlan {
    pub site_count: u32,
    pub word_count: u32,
    pub extension_field: u32,
    pub sites: FrozenRows[CleanupSite],
    pub destroy_order: FrozenRows[u32],
    pub obligations_digest: Digest256,
    pub digest: Digest256,
}
```

```text
word_count = max(1, ceil(site_count / 64))
word(i)    = i / 64
mask(i)    = 1u64 << (i % 64)
```

Word zero occupies the existing frame header cleanup field.

Additional words occupy individually validated payload storage.

Exit-mask bits:

| Bit | Exit |
|---:|---|
| 0 | Normal |
| 1 | Error |
| 2 | Cancellation |
| 3 | Destroy before first resume |

Activation sets a bit only after ownership acquisition succeeds. Cleanup consumes and clears the bit exactly once. Destruction respects reverse obligation order, including partial initialization.

**Evidence:** `compiler/pir/pir_coro_layout.kova:16-24`, `compiler/pir/coro_certificate.kova:132-143`.

### 1.5.6 Product 6 — `ResumeDestroyCertificate`

```kova
pub struct CoroutineOutputDigest {
    pub role: u8,
    pub instance: InstanceKey,
    pub ir_digest: Digest256,
    pub abi_digest: Digest256,
}

pub struct ResumeDestroyCertificate {
    pub version: u32,
    pub original: InstanceKey,
    pub original_ir: Digest256,

    pub suspend_digest: Digest256,
    pub live_digest: Digest256,
    pub layout_digest: Digest256,
    pub embedding_digest: Digest256,
    pub cleanup_digest: Digest256,

    pub mapping_digest: Digest256,
    pub emitted_cfg_digest: Digest256,
    pub outputs: FrozenRows[CoroutineOutputDigest],

    pub checked_frame_bytes: u64,
    pub verified: bool,
    pub digest: Digest256,
}

pub struct CoroutineProducts {
    pub suspend: SuspendSummary,
    pub live: LiveAcrossSuspend,
    pub layout: FrameLayout,
    pub embedding: ChildEmbeddingPlan,
    pub cleanup: CleanupBitmapPlan,
    pub certificate: ResumeDestroyCertificate,
}
```

The certificate checker reconstructs facts from the final output instructions. It may use logical origins to identify accesses, but it cannot rely on the planner's asserted access lists as proof.

Mandatory checks:

- Every state has a legal continuation.
- Every suspension state is paired with its correct resume path.
- Frame loads follow dominating initialization.
- Destroy reads refer to live initialized fields.
- Aliased physical slots never conflict.
- Embedded child size and alignment match the reserved region.
- Child transfer returns obey the scheduler protocol.
- Cleanup masks are activated and cleared consistently.
- Resume and destroy agree about logical-to-physical mapping.
- Ordinary and in-place initialization agree on published header and output semantics.
- Generated wrappers match the frozen interface ABI.

**Evidence:** `compiler/pir/coro_certificate.kova:866-899,1006-1037,1068-1098`.

### Coroutine helper emission

Preserve the existing helper roles.

| Role | Value |
|---|---:|
| Ordinary function | 0 |
| `$sl_init` | 1 |
| `$sl_init_in_place` | 2 |
| `$sl_raw_init` | 3 |
| `$sl_vinit` | 4 |
| `$sl_sync_thunk` | 5 |
| `$sl_resume` | 6 |
| `$sl_destroy` | 7 |

**Evidence:** `compiler/pir/cbpir_format.kova:206-215`, `compiler/pir/pir_coro_split.kova:691-725,755-824`.

The planning stage constructs an intermediate logical CFG with symbolic frame slots. The split stage resolves those slots into the certified physical layout and emits each output once.

This replaces the current storage-probing strategy, which temporarily emits resume/destroy operations and removes appended extra operands afterward.

**Evidence:** `compiler/pir/pir_coro_split.kova:579-590`.

A failure to certify an optimized frame permits a single conservative rebuild with exclusive slots and disabled child embedding. If independent post-split verification still fails, compilation fails.

---

## 1.6 Checked bulk little-endian emission

**New logical package** `kova.storage.binary`

The existing byte buffer exposes sufficient primitives for a checked owned writer.

**Evidence:** `compiler/storage/bytes.kova:55-59,85-113,126-138`.

### 1.6.1 Writer structure

```kova
pub enum WriteError {
    Overflow,
    Capacity,
    InvalidWidth,
    InvalidAlignment,
    OutOfBounds,
    AliasedInput,
    OutOfMemory,
    Poisoned,
    AlreadyFinished,
}

@unique
pub struct BulkByteWriter {
    storage: DomainBytes,
    cursor: i64,
    capacity: i64,
    limit: i64,
    reserved_end: i64,
    poisoned: bool,
    finished: bool,
}

@repr(.c)
pub struct WriteReservation {
    pub offset: i64,
    pub length: i64,
    pub generation: u64,
}
```

Add a `generation: u64` field to the implementation's writer state whenever outstanding reservations are exposed. Increment it after every growth and reservation completion.

The production API is:

```kova
fn writer_new(initial: i64, limit: i64)
    -> Result[BulkByteWriter, WriteError]

fn reserve_span(mut out: BulkByteWriter, size: i64)
    -> Result[WriteReservation, WriteError]

fn put_u8(mut out: BulkByteWriter, v: u8)
    -> Result[void, WriteError]

fn put_le16(mut out: BulkByteWriter, v: u16)
    -> Result[void, WriteError]

fn put_le32(mut out: BulkByteWriter, v: u32)
    -> Result[void, WriteError]

fn put_le64(mut out: BulkByteWriter, v: u64)
    -> Result[void, WriteError]

fn put_words32(mut out: BulkByteWriter, words: []u32)
    -> Result[void, WriteError]

fn put_words64(mut out: BulkByteWriter, words: []u64)
    -> Result[void, WriteError]

fn put_bytes(mut out: BulkByteWriter, bytes: []u8)
    -> Result[void, WriteError]

fn zero_bytes(mut out: BulkByteWriter, count: i64)
    -> Result[void, WriteError]

fn align_to(mut out: BulkByteWriter, alignment: i64)
    -> Result[void, WriteError]

fn patch_le32(mut out: BulkByteWriter, off: i64, v: u32)
    -> Result[void, WriteError]

fn patch_le64(mut out: BulkByteWriter, off: i64, v: u64)
    -> Result[void, WriteError]

fn finish(move out: BulkByteWriter)
    -> Result[DomainBytes, WriteError]
```

### 1.6.2 Checked reservation algorithm

```text
reserve(n):
    reject poisoned or finished writer
    reject n < 0
    reject cursor > limit
    reject n > limit - cursor

    end = cursor + n

    if end > capacity:
        commit currently initialized prefix
        reserve additional capacity relative to committed length
        reacquire storage pointer and capacity
        invalidate earlier borrowed pointers

    return [cursor, end)
```

For array emission:

```text
require count <= (limit - cursor) / word_width
bytes = count * word_width
```

For alignment:

```text
require alignment > 0
require power_of_two(alignment)

padding = (alignment - (cursor % alignment)) % alignment
zero_bytes(padding)
```

For a patch:

```text
require off >= 0
require width <= cursor
require off <= cursor - width
```

Patching never increases the initialized length.

### 1.6.3 Physical implementation

- Use stack-resident `Le16`, `Le32` and `Le64` representations.
- Use a single unaligned-safe memory copy for one encoded word.
- For aligned little-endian word arrays, perform one checked bulk copy.
- For other endianness, convert into bounded stack chunks and bulk-copy each chunk.
- Use bulk zero-fill for alignment and placeholder fields.
- Require an explicit initialization commit for reserved spans.
- Never retain a backing pointer across a capacity change.
- Never expose an incomplete or poisoned buffer.
- Propagate allocation and patch errors to the CGU result.

AArch64 should accumulate a pre-sized typed `u32` instruction stream and apply label fixups to word indices. The final byte representation is produced in a single bulk operation.

x86_64 should retain variable-length instruction encoding while batching opcode prefixes and writing immediate fields through the same checked writer.

### Mandatory removals

| Existing code | Replacement |
|---|---|
| `compiler/pir/cbpir_format.kova:893-915` | Bulk LE16/32/64 |
| `compiler/direct_aarch64/arm64_isa.kova:222-235` | Typed word emission and checked patch |
| `compiler/direct_aarch64/arm64_obj.kova:36-55` | Bulk zero-fill, patch and LE helpers |
| `compiler/direct_x86_64/x64_isa.kova:212-245` | Buffered byte fragments and LE immediate writes |
| `compiler/opt/elf64_direct_writer.kova:100-131` | Shared binary writer |
| `compiler/direct_wasm32.kova:675-678` | Bulk module transfer |

The old `catch {}` emission behavior is forbidden.

---

## 1.7 Optional CBPIR v1 serialization

### Existing wire contract

Preserve the qualified wire ABI.

| Property | Value |
|---|---|
| Magic | `0x52504243` |
| Version | 1 |
| Byte order | Little-endian |
| Header | 64 bytes |
| Section directory entry | 24 bytes |
| Section count | 14 |
| Payload offset | 400 |
| Section alignment | 8 |
| None sentinel | `0xffffffff` |
| Maximum size | `0xffffffff` bytes |
| Optional digest | First 24 BLAKE3 bytes at offset 40 |
| Layout footer | `CLYT`, version 1 |

**Evidence:** `compiler/pir/cbpir_format.kova:23-37,39-55,1161-1199,1208-1236,1410-1417`.

| Section ID | Table | Stride |
|---:|---|---:|
| 1 | String bytes | 1 |
| 2 | Symbols | 16 |
| 3 | Types | 32 |
| 4 | Fields | 16 |
| 5 | Variants | 16 |
| 6 | Globals | 32 |
| 7 | Function declarations | 48 |
| 8 | Function bodies | 48 |
| 9 | Blocks | 24 |
| 10 | Instructions | 32 |
| 11 | Extra words | 4 |
| 12 | Constants | 16 |
| 13 | Spans and scopes | 8 |
| 14 | Files | 8 |

### Encoding algorithm

1. Acquire leases for the selected declarations, functions and dependent table segments.
2. Assign deterministic package-wide wire IDs.
3. Deduplicate structural types, symbols and constants.
4. Translate all local reference spaces through explicit remapping tables.
5. Flatten block instruction lists and typed operand lists into section 11.
6. Append validated cleanup bindings and encode their one-based handles.
7. Pack spans followed by scopes, rebasing `scopes_start`.
8. Move shared-mono identity to its existing wire effect bit.
9. Append the 32-bit and 64-bit type-layout trailer records.
10. Compute aligned section sizes and allocate the output once.
11. Bulk-encode header, directory and table rows.
12. Check final length and optionally fill the header checksum over bytes `[64, total_size)`.

Existing implementation details requiring parity:

- `compiler/pir/cbpir_format.kova:1313-1316` — shared-mono effect-bit translation.
- `compiler/pir/cbpir_format.kova:2269-2295` — cleanup handles.
- `compiler/pir/hir_to_cbpir.kova:1307-1320` — span/scope rebasing.
- `compiler/pir/cbpir_format.kova:3056-3062` — layout footer.

`CbpirBlob` is requested only by:

- LLVM codegen workers.
- Explicit CBPIR emission and inspection.
- External artifact interchange.
- Cross-process consumers that require v1.
- Differential validation.

The local Direct backend must have no dependency on `encode_cbpir`.

---

## 1.8 Kova-native CBPIR schema generator

**Proposed tool** `tools/cbpir_schema_gen/main.kova`

### 1.8.1 Contract

Preserve the existing three output files and marker locations.

| Output | Existing generated region |
|---|---|
| `compiler/pir/cbpir_format.kova` | `16-788` |
| `compiler/backend/llvm/bridge/cbpir_wire.h` | `14-710` |
| `compiler/direct_common/direct_cbpir.kova` | `401-565` |

Generator reference implementation:

- `scripts/gen_cbpir_schema.py:25-44`
- `scripts/gen_cbpir_schema.py:58-249`
- `scripts/gen_cbpir_schema.py:266-466`
- `scripts/gen_cbpir_schema.py:477-617`
- `scripts/gen_cbpir_schema.py:620-704`
- `scripts/gen_cbpir_schema.py:707-778`

### 1.8.2 Internal schema model

```kova
pub enum SchemaInt {
    U8,
    U16,
    U32,
    U64,
}

pub struct SchemaField {
    pub name: String,
    pub element: SchemaInt,
    pub count: u32,
    pub offset: u32,
    pub size: u32,
}

pub struct SchemaRecord {
    pub name: String,
    pub prefix: String,
    pub size: u32,
    pub align: u32,
    pub fields: Range32,
}

pub struct SchemaSection {
    pub id: u32,
    pub name: String,
    pub stride: u32,
    pub record: u32,
    pub element: u32,
}

pub struct SchemaOpcode {
    pub id: u16,
    pub name: String,
    pub group: String,
    pub operands: String,
}

pub struct SchemaValue {
    pub name: String,
    pub value: u64,
    pub emit_mask: u8,
    pub decimal: bool,
    pub private_kova: bool,
    pub alias_target: String,
    pub comment: String,
}

pub struct SchemaGroup {
    pub name: String,
    pub cpp_name: String,
    pub ty: SchemaInt,
    pub values: Range32,
    pub fields: Range32,
    pub masks: Range32,
    pub aliases: Range32,
    pub mask_name: String,
}

pub struct CbpirSchema {
    pub version: u32,
    pub sections: Vec[SchemaSection],
    pub records: Vec[SchemaRecord],
    pub fields: Vec[SchemaField],
    pub opcodes: Vec[SchemaOpcode],
    pub enums: Vec[SchemaGroup],
    pub flags: Vec[SchemaGroup],
    pub values: Vec[SchemaValue],
    pub canonical_json: Vec[u8],
    pub fingerprint: Digest256,
}
```

The parser retains a lossless, ordered representation of the input JSON for fingerprinting, including fields which currently affect only comments or generator behavior.

### 1.8.3 Fingerprint parity

The existing generator computes:

```python
canonical = json.dumps(
    schema,
    sort_keys=True,
    separators=(",", ":")
).encode("utf-8")

digest = hashlib.sha256(canonical).hexdigest()
fp64 = int(digest[:16], 16)
```

**Evidence:** `scripts/gen_cbpir_schema.py:58-62`.

The Kova implementation must reproduce:

- Lexicographically sorted object keys.
- Original array order.
- Compact separators.
- JSON string escaping equivalent to Python's default ASCII escaping.
- Lowercase hexadecimal Unicode escape digits.
- Surrogate-pair encoding of non-BMP characters.
- Canonical integer spelling.
- Literal `true`, `false` and `null`.
- No trailing newline in the hashed JSON.

Use the established SHA-256 implementation.

Pinned expected fingerprint:

```text
344ff6d5207194c7556fd878b26684f2680c26c6919821c2c8732349a9e19510
```

```text
0x344ff6d5207194c7
```

### 1.8.4 Validation rules

Reject:

- Unsupported schema version or byte order.
- Invalid alignment.
- Header/directory/payload arithmetic inconsistencies.
- Duplicate record names and field names.
- Unsupported field widths.
- Invalid fixed-array lengths.
- Noncontiguous or misaligned field offsets.
- Incorrect record size or natural alignment.
- Missing or inconsistent digest field.
- Section count, ID, stride or element mismatch.
- Nondense opcode IDs.
- Missing operand descriptions.
- Duplicate enum names or values.
- Out-of-range flag positions and values.
- Duplicate emitted target bits.
- Alias target/value mismatches.
- Duplicate JSON keys.

### 1.8.5 Deterministic renderers

Implement three explicit renderers.

**Kova renderer**

- Preserve wire constants, visible/private constants and source comments.
- Group section strides by frequency descending, then stride ascending.
- Preserve opcode group boundaries and blank lines.
- Honor `kova_private`, `kova_exports`, `kova_type` and `decimal`.
- Emit record size/offset constants and `@repr(.c)` declarations.

**C++ renderer**

- Preserve fixed-width integer spelling.
- Preserve numeric suffixes and hexadecimal width.
- Emit typed enums, flags and masks in existing order.
- Emit all `sizeof` and `offsetof` assertions.
- Emit the 8-byte span/scope union.

**Direct renderer**

Keep the existing decoder order:

```text
type_row
field_row
variant_row
global_row
func_row
pod_row
block_row
inst_row
extra_at
const_row
```

Preserve the type-kind guard, index conversion and diagnostic strings.

**Evidence:** `scripts/gen_cbpir_schema.py:301-310,378-415,620-696`.

Preserve the existing generated banner text during byte-parity qualification, including its Python generator reference. Change the banner only through a subsequent intentionally versioned golden update.

### CLI and promotion

Support:

```text
kova-cbpir-schema --schema PATH
                  --kova PATH
                  --cpp PATH
                  --direct PATH
                  --check
                  --print-fingerprint
```

Exit codes:

| Code | Meaning |
|---:|---|
| 0 | Successful generation or exact parity |
| 1 | Invalid schema or generated drift |
| 2 | Invalid CLI |
| 3 | I/O or publication failure |

All outputs are rendered and checked before writing any replacement. Use LF line endings.

The generator runs as a host tool using the qualified previous compiler. Bootstrap consumes the checked-in generated files and remains offline-capable.

Delete `scripts/gen_cbpir_schema.py` after three-artifact byte parity, negative fixture parity and Stage-2/3 fixed-point qualification.

---

# 2. `CguPlanSummary` and summary-driven reachability

**Logical package** `kova.codegen.plan`  
**Architecture layer** L6

## 2.1 Current planning defect

The existing query build opens CBPIR artifacts before whole-program reachability, performs filtered partitioning and ABI validation, computes shard body digests, and subsequently consults the object cache.

**Evidence:**

- `compiler/kova_query_build.kova:3881-3912`
- `compiler/kova_query_build.kova:4040-4075`
- `compiler/pir/cbpir_cgu.kova:982-1015`
- `compiler/pir/abi_consistency_gate.kova:146-209`

The summary becomes the complete persisted planning input. Every planning decision must be derivable from its rows and the selected build configuration.

---

## 2.2 Stable identifiers and hashing

Use BLAKE3-256 for v2 compiler identities and content digests, except for established wire-specific formats such as the CBPIR schema fingerprint and Mach-O code signature.

Define canonical framed hashing.

```text
H(domain, fields...) =
    BLAKE3(
        LE32(byte_len(domain)) ||
        UTF8(domain) ||
        LE32(field_count) ||
        for each field:
            U8(type_tag) ||
            LE64(payload_length) ||
            canonical_payload
    )
```

Canonical payloads use little-endian integers, raw digest bytes, explicitly counted ordered arrays and UTF-8 strings.

Booleans are exactly `0` or `1`.

Never hash:

- Native struct padding.
- Pointer values.
- Process-local table IDs.
- Worker counts.
- Scratch capacities.
- Scheduling order.
- Unnormalized temporary paths.

```text
StableDefKey =
    H("kova.def.v2",
      stable_package_key,
      namespace,
      declaration_path,
      declaration_kind,
      stable_disambiguator)

InstanceKey =
    H("kova.instance.v2",
      stable_definition,
      structural_type_arguments,
      comptime_arguments,
      effect_arguments,
      implementation_evidence)
```

Keep implementation identity separate from body and emission digests.

---

## 2.3 In-memory schema

The following schema uses interned indices inside one validated summary.

A digest index resolves through `digests`. A symbol index resolves through `symbols`. A node index resolves through `nodes`.

```kova
package kova.codegen.plan

@repr(.c)
pub struct PlanSymbol {
    pub text: Range32,
    pub flags: u32,
    pub reserved: u32,
}

@repr(.c)
pub struct PlanNode {
    pub key: u32,
    pub definition: u32,
    pub instance: u32,
    pub kind: u32,

    pub name: u32,
    pub link: u32,
    pub export_name: u32,
    pub flags: u32,

    pub effects: u64,

    pub traits: u32,
    pub stackless_role: u32,
    pub parent: u32,
    pub code_digest: u32,

    pub layout_digest: u32,
    pub debug_digest: u32,
    pub proof_digest: u32,
    pub abi: u32,

    pub instruction_weight: u32,
    pub capabilities: u32,
    pub edges: Range32,
    pub proof_uses: Range32,
}

@repr(.c)
pub struct PlanRoot {
    pub node: u32,
    pub kind: u32,
    pub modes: u32,
    pub auxiliary: u32,
}

@repr(.c)
pub struct PlanEdge {
    pub source: u32,
    pub kind: u32,
    pub target_kind: u32,
    pub target: u32,
    pub symbol: u32,
    pub auxiliary: u32,
    pub operation: u32,
    pub expected_abi: u32,
    pub flags: u32,
    pub reserved: u32,
}

@repr(.c)
pub struct PlanAbi {
    pub node: u32,
    pub link_symbol: u32,
    pub role: u32,
    pub flags: u32,
    pub fingerprint: u32,
    pub layout_digest: u32,
    pub descriptor: Range32,
}

@repr(.c)
pub struct PlanMono {
    pub node: u32,
    pub instance: u32,
    pub template_package: u32,
    pub implementation: u32,
    pub odr_digest: u32,
    pub owner_package: u32,
    pub owner_node_key: u32,
    pub flags: u32,
}

@repr(.c)
pub struct PlanProofUse {
    pub node: u32,
    pub kind: u32,
    pub operation: u32,
    pub site: u32,
    pub vc: u32,
    pub environment: u32,
    pub provider: u32,
    pub policy: u32,
    pub cleanup: u32,
    pub conclusion: u32,
    pub projection: u32,
    pub flags: u32,
}

@repr(.c)
pub struct PlanDependency {
    pub node: u32,
    pub kind: u32,
    pub key: u32,
    pub value: u32,
}

@repr(.c)
pub struct CandidateShard {
    pub id: u32,
    pub count: u32,
    pub policy: u32,
    pub flags: u32,
    pub members: Range32,
    pub weight: u64,
}

@repr(.c)
pub struct ShardMember {
    pub node: u32,
    pub role: u32,
}

@repr(.c)
pub struct PlanCapabilities {
    pub node: u32,
    pub aarch64: u32,
    pub x86_64: u32,
    pub wasm32: u32,
}

@repr(.c)
pub struct PlanObjectRef {
    pub shard: u32,
    pub backend: u32,
    pub flags: u32,
    pub reserved: u32,
    pub object_bytes: u64,
    pub dwo_bytes: u64,
    pub action: Digest256,
    pub object: Digest256,
    pub graph: Digest256,
    pub dwo: Digest256,
    pub evidence: Digest256,
}

pub struct CguPlanSummary {
    pub package: StablePkgKey,
    pub recipe: Digest256,
    pub configuration: Digest256,
    pub schema: Digest256,
    pub compiler: Digest256,
    pub plan_digest: Digest256,

    pub digests: FrozenRows[Digest256],
    pub bytes: FrozenBytes,
    pub symbols: FrozenRows[PlanSymbol],
    pub nodes: FrozenRows[PlanNode],
    pub roots: FrozenRows[PlanRoot],
    pub edges: FrozenRows[PlanEdge],
    pub abi: FrozenRows[PlanAbi],
    pub monos: FrozenRows[PlanMono],
    pub proof_uses: FrozenRows[PlanProofUse],
    pub dependencies: FrozenRows[PlanDependency],
    pub candidates: FrozenRows[CandidateShard],
    pub members: FrozenRows[ShardMember],
    pub capabilities: FrozenRows[PlanCapabilities],
    pub objects: FrozenRows[PlanObjectRef],
}
```

The object-reference section is a replaceable publication product. Its contents are excluded from the plan digest and from CGU action identity.

---

## 2.4 Binary format `KCGS v1`

### 2.4.1 Header

All integers are little-endian. The header occupies exactly 256 bytes.

| Offset | Size | Field |
|---:|---:|---|
| 0 | 4 | ASCII `KCGS` |
| 4 | 2 | Major version, `1` |
| 6 | 2 | Minor version, `0` |
| 8 | 4 | Header size, `256` |
| 12 | 4 | Section count, `14` |
| 16 | 8 | Exact file length |
| 24 | 8 | Directory offset, `256` |
| 32 | 32 | Stable package key |
| 64 | 32 | Summary producer recipe |
| 96 | 32 | Configuration digest |
| 128 | 32 | Summary schema digest |
| 160 | 32 | Compiler identity |
| 192 | 32 | Plan digest |
| 224 | 32 | File integrity digest |

### 2.4.2 Directory

```kova
@repr(.c)
pub struct PlanSection {
    pub kind: u32,
    pub stride: u32,
    pub offset: u64,
    pub count: u64,
    pub byte_length: u64,
}
```

Directory length is `14 × 32 = 448` bytes.

Payload starts at offset `704`.

Each section begins at an 8-byte-aligned offset. Alignment bytes are zero.

### 2.4.3 Sections

| ID | Section | Stride |
|---:|---|---:|
| 1 | Digest pool | 32 |
| 2 | Byte pool | 1 |
| 3 | Symbols | 16 |
| 4 | Nodes | 96 |
| 5 | Roots | 16 |
| 6 | Edges | 40 |
| 7 | ABI descriptors | 32 |
| 8 | Shared monomorphizations | 32 |
| 9 | Proof consumption | 48 |
| 10 | Dependencies | 16 |
| 11 | Candidate shards | 32 |
| 12 | Shard members | 8 |
| 13 | Backend capabilities | 16 |
| 14 | Object references | 192 |

All fields occur in declaration order. The wire encoder writes fields explicitly and never depends on host `sizeof` without corresponding assertions.

### 2.4.4 Canonicalization

- Digest pool sorted lexicographically by raw digest bytes.
- Symbols sorted by byte spelling and symbol flags.
- Nodes sorted by stable node key.
- Roots sorted by `(kind, stable node key, modes, auxiliary)`.
- Edges sorted by `(source, kind, resolved target identity, operation, auxiliary)`.
- ABI records sorted by `(link symbol, role, node)`.
- Shared mono records sorted by `(instance, node)`.
- Proof records sorted by `(node, operation, kind)`.
- Dependencies sorted by `(node, kind, key)`.
- Candidates sorted by stable shard ID.
- Members sorted by `(role, stable node key)`.
- Object references sorted by `(shard, backend, action)`.

Duplicate edges may be merged only if their semantic flags, expected ABI and operation identity are identical.

### 2.4.5 Integrity and validation

```text
plan_digest =
    H("kova.cgu-plan.v1",
      package,
      recipe,
      configuration,
      schema,
      compiler,
      canonical sections 1..13)

file_digest =
    BLAKE3(complete file with bytes [224,256) zeroed)
```

The digest pool and byte pool contain planning information only. Object digests reside inline in section 14, preventing object publication from changing plan identity.

The reader rejects:

- Unknown major or minor version.
- Unknown section IDs or strides.
- Duplicate or overlapping sections.
- Misalignment.
- Incorrect file length.
- Any `count × stride` overflow.
- Any row count exceeding the local index space.
- Out-of-range indices and invalid optional sentinels.
- Invalid UTF-8 symbol text.
- Malformed ABI descriptors.
- Unsorted or inconsistent node adjacency.
- Missing required roots or helper relationships.
- Reserved fields with nonzero values.
- Producer, configuration or checksum mismatches.

Initial maximum summary artifact size is 256 MiB per package. Larger packages use independently validated partitions under a package manifest.

Corruption invalidates the artifact. It must never result in an empty or partially trusted reachability graph.

---

## 2.5 Node, root and edge taxonomy

### 2.5.1 Node kinds

| Value | Kind |
|---:|---|
| 1 | Function definition |
| 2 | Imported declaration |
| 3 | External C declaration |
| 4 | Global |
| 5 | Vtable |
| 6 | TLS cell |
| 7 | Observation descriptor |
| 8 | Coroutine helper |
| 9 | Multiversion dispatcher |
| 10 | Multiversion implementation |
| 11 | Closure or ABI adapter |
| 12 | Package activation node |
| 13 | Runtime/linker synthetic definition |
| 14 | Address-taken dispatch set |

### 2.5.2 Root kinds

| Value | Root | Activation rule |
|---:|---|---|
| 1 | Explicit entry | Selected entry package |
| 2 | `main` | Selected entry package |
| 3 | `keel_vthread_entry` | Selected executable entry |
| 4 | `keel_vthread_entry$sl_init` | Stackless executable entry |
| 5 | Test | Test selection |
| 6 | Export | Always for retained input package |
| 7 | Pinned | Always |
| 8 | Observation descriptor | Observation-enabled retained package |
| 9 | Public package ABI | Library/package-object mode |
| 10 | Required runtime entry | Relevant runtime mode |
| 11 | Linker-retained symbol | Explicit retention configuration |
| 12 | Startup/termination callback | Relevant output mode |
| 13 | Package activation | Explicitly retained package |
| 14 | Shared specialization provider | Library or external consumer requirement |

Root mode flags:

```text
0x01 executable
0x02 test
0x04 archive
0x08 shared
0x10 package object
0x20 runner
0x40 hot reload
0x80 wasm
```

The selected entry package is authoritative. Imported packages containing their own `main` do not automatically become entry packages.

For test compatibility, retain all defined functions in an entry package when the current test mode requires the existing broad root behavior. Narrowing to individually selected test roots requires a separate complete test-discovery certificate.

**Source finding:** `compiler/pir/cbpir_cgu.kova:1221-1225` describes pinned roots, but the actual whole-program predicate at `1399-1405` contains entry, test, export and observation conditions without an explicit pinned condition.

SDD-05 makes `PINNED` an explicit root. Differential validation must include this intentional semantic correction.

### 2.5.3 Edge kinds

| ID | Edge | Extraction rule |
|---:|---|---|
| 1 | Direct call | `CALL`, `CALL_RESOLVED`, `MUST_TAIL_CALL` without `AUX_A` |
| 2 | Symbolic call | Same opcodes with `AUX_A` |
| 3 | Import resolution | Declaration to resolving definition |
| 4 | Address of | `ADDRESS_OF` target symbol |
| 5 | Function pointer | `FN_ADDR` declaration or symbol |
| 6 | Closure | Lifted function and adapter |
| 7 | Closure invoke | Known closure target or compatible address set |
| 8 | Spawn | Every relevant tagged spawn symbol |
| 9 | Spawn initializer | Spawn target's stackless initializer |
| 10 | Vtable reference | `MAKE_DYN` to vtable global |
| 11 | Vtable slot | Vtable to every present method target |
| 12 | Dynamic dispatch | Trait/slot to compatible vtable implementations |
| 13 | TLS reference | Function or global to TLS cell |
| 14 | TLS destructor | Cell or declaration to destructor |
| 15 | Coroutine parent | Helper to originating function |
| 16 | Coroutine child | Originating function to helper |
| 17 | Cross-package stackless ABI | Imported suspension target to `$sl_init` |
| 18 | Orphan helper retention | Package activation to orphan helper |
| 19 | Global initializer | Global to referenced function/global |
| 20 | Observation | Descriptor, probe and associated generated definition |
| 21 | Multiversion variant | Dispatcher to implementation |
| 22 | Multiversion cache | Dispatcher to cache global |
| 23 | Inline-body dependency | Consumer to locally emitted inline body |
| 24 | Shared monomorphization | Consumer to selected owner |
| 25 | Cleanup | Cleanup/drop/defer to referenced callee |
| 26 | Runtime helper | Expanded operation to required runtime symbol |
| 27 | ABI adapter | Caller to trampoline or wrapper |
| 28 | Package activation | Reachable definition to package activation node |
| 29 | Address-set member | Compatible indirect target set to address-taken function |
| 30 | Retained metadata | Compiler-generated table to referenced symbol |

`target_kind` values:

```text
1 local node index
2 global stable node key digest
3 symbolic reference
4 indirect dispatch set
5 external link dependency
```

Every edge has a defined target interpretation. A symbolic edge stores its spelling, expected ABI and operation identity. The graph resolver records both successful and unsuccessful lookups.

### Extraction requirements

The implementation must match the current operand conventions:

- Calls resolve `op2`.
- `ADDRESS_OF` uses `op0`.
- `FN_ADDR` uses `op0` with the symbolic alternative in `op1`.
- `CLOSURE` uses the lifted function in `op0` and environment in `op1`.
- Spawn tagged operands advance by three words for `XTAG_BINDING`, otherwise two words.
- A spawn symbol also induces a potential `$sl_init` edge.
- Dynamic-call operands encode trait symbol, slot constant, result type and argument values.
- Vtable entries are function IDs.
- Every generated coroutine role has an explicit stable parent edge.

**Evidence:**

- `compiler/pir/cbpir_cgu.kova:1450-1473,1485-1543,1545-1605`
- `compiler/pir/abi_consistency_gate.kova:174-205`
- `compiler/pir/hir_to_cbpir_expr.kova:2327-2342`

An unresolved indirect call conservatively retains all ABI-compatible address-taken targets in its dispatch domain. If compatibility cannot be established, retain a broader target set or reject the unsupported lowering.

Never infer absence of a dependency from an unknown opcode or unsupported operand shape.

---

## 2.6 Summary production

A summary is generated from the verified in-memory builder and frozen PIR products. It requires no CBPIR cursor.

Produce the following facts incrementally while generating each definition:

```text
DefPlanFacts =
    stable identities
    referenced declarations
    defined and referenced symbols
    direct/symbolic call edges
    address-taken and callback facts
    generated helper family
    referenced globals and vtables
    TLS destructor references
    ABI descriptors
    code digest
    debug digest
    proof consumption
    relevant projection dependencies
    target capability decisions
    instruction weight
```

At package publication:

1. Merge definition facts by stable identity.
2. Add synthetic package activation and dispatch nodes.
3. Resolve local references.
4. Compute package-level mono ownership candidates.
5. Generate candidate shard assignments.
6. Canonicalize rows.
7. Validate graph completeness.
8. Freeze and atomically store the summary.

The producer recipe binds all semantic projection dependencies actually consumed, including implementation, template, layout, borrow, effect, contract and proof dependencies.

When unchanged summaries exist, query validation uses their dependency records before requesting `DefPir`.

On a missing summary, first consult the recipe-indexed summary manifest and its associated object-set manifest. A confirmed summary-production miss permits fresh lowering. This is a separate cache miss category from an ordinary individual CGU miss.

---

## 2.7 ABI fingerprints

The current ABI gate gathers called, addressed, raw-SSA and vtable facts by scanning instructions.

**Evidence:** `compiler/pir/abi_consistency_gate.kova:32-51,146-209`.

Move that fact production to PIR verification and freeze.

### Physical ABI descriptor

```kova
pub struct AbiValueDescriptor {
    pub type_digest: Digest256,
    pub layout_digest: Digest256,
    pub size: u64,
    pub align: u32,
    pub passing_kind: u16,
    pub extension: u8,
    pub pointer_depth: u8,
    pub flags: u32,
    pub pieces: Range32,
}

pub struct AbiSignatureDescriptor {
    pub target: Digest256,
    pub calling_convention: u16,
    pub stackless_role: u8,
    pub hidden_result: u8,
    pub flags: u32,
    pub result: AbiValueDescriptor,
    pub params: FrozenRows[AbiValueDescriptor],
    pub c_plan_digest: Digest256,
    pub callback_digest: Digest256,
}
```

`passing_kind` covers zero-sized, direct scalar, direct aggregate lanes, indirect by-reference, indirect result and compact result cases.

The fingerprint includes:

- Canonical target, ABI family and pointer width.
- Return layout and hidden result conventions.
- Ordered parameter layouts.
- Aggregate classification and physical register pieces.
- Scalar extension and signedness.
- Borrow-by-reference and scoped-mut semantics.
- Mutable receiver representation.
- C ABI wrappers and callback environment.
- Stackless initialization, output and continuation protocol.
- Vtable slot contract.
- Final package ABI flags.

The existing shared policy remains authoritative.

**Evidence:**

- `compiler/pir/abi_table.kova:29-83`
- `compiler/pir/c_abi_plan.kova:1-7,58-103`
- `compiler/pir/abi_consistency_gate.kova:213-250,332-405`

Use the complete canonical descriptor when resolving a suspected digest collision.

Cross-package validation preserves existing explicit-C participation and unused-import treatment.

**Evidence:** `compiler/pir/abi_consistency_gate.kova:427-453`.

No ABI decision may depend on a body being present in a particular shard.

---

## 2.8 Shared monomorphization ownership

The existing implementation uses a dedicated mono shard and removes repeated definitions by link name.

**Evidence:** `compiler/kova_query_build_cas.kova:351-403`.

Retain the dedicated shard ID:

```text
MONO_SHARD = 0x80000000
```

Replace order-sensitive ownership with deterministic selection.

```text
candidates(instance) =
    all compatible definition providers

owner(instance) =
    minimum candidate by:
        1. defining template package preference
        2. owning namespace preference
        3. stable package key
        4. stable definition key
```

All candidates for one shared instance must agree on:

- Structural instance identity.
- Template body and implementation evidence.
- Target ABI.
- ODR-equivalent code digest.
- Layout and proof-consumption semantics.

Conflicting providers produce a diagnostic.

Ownership changes invalidate:

- The previous owning shard.
- The newly owning shard.
- Consumer shards whose symbol linkage or physical declaration changes.
- Dependent inline and coroutine-family assignments.

A consumer emits only the declaration of a shared instance unless its selected role explicitly requires an inline copy.

---

## 2.9 Whole-program reachability

### 2.9.1 Symbol resolution

Construct:

```text
LocalSymbols[package, spelling]
StrongDefinitions[link_name]
WeakDefinitions[link_name]
ExportAliases[export_name]
MonoOwners[instance]
DispatchSets[trait, slot, abi]
```

Resolution precedence:

1. Exact package-local symbol.
2. Package-local `kova_fn_` symbol alternative.
3. Strong global definition or export alias.
4. Selected weak global definition.
5. Qualified external dependency.
6. Diagnostic for a required unresolved internal target.

The current local and cross-package resolver follows the same essential ordering.

**Evidence:** `compiler/pir/cbpir_cgu.kova:1183-1218,1309-1334`.

Multiple incompatible strong definitions are errors. Weak ownership uses stable deterministic ranking.

Every lookup records its resolution bucket, including negative results, so a newly introduced definition invalidates prior resolution decisions.

### 2.9.2 Package activation

Create a synthetic node `Activate(P)`.

```text
every reachable definition in P → Activate(P)

Activate(P) →
    all retained vtable targets
    all TLS destructors
    orphan coroutine helpers
    required package initializers
    retained metadata providers
```

This encodes the current first-package-activation semantics directly into the graph.

**Evidence:** `compiler/pir/cbpir_cgu.kova:1481-1529`.

### 2.9.3 Full closure

```text
reachable = empty dense bitset
queue = ordered active roots

while queue is not empty:
    n = queue.pop_front()

    if reachable[n]:
        continue

    reachable[n] = true

    for e in resolved_outgoing[n]:
        queue.push_back(e.target)
```

Complexity is `O(V + E)`.

If executable mode discovers no roots, preserve the existing conservative entry-package fallback and issue a planning diagnostic identifying the missing explicit entry.

**Evidence:** `compiler/pir/cbpir_cgu.kova:1414-1434`.

### 2.9.4 Incremental cyclic reachability

Naive incoming-reference counts are prohibited. Unreachable cycles can retain each other indefinitely after the last external path is removed.

Use an exact affected-region recomputation.

```kova
pub struct ReachabilityIndex {
    pub live: FrozenRows[u64],
    pub outgoing_offsets: FrozenRows[u32],
    pub outgoing_targets: FrozenRows[u32],
    pub incoming_offsets: FrozenRows[u32],
    pub incoming_sources: FrozenRows[u32],
    pub roots: FrozenRows[u64],
    pub node_keys: FrozenRows[Digest256],
    pub graph_digest: Digest256,
}
```

For old graph `G0` and new graph `G1`:

```text
D =
    changed root nodes
    added and removed nodes
    targets of inserted edges
    targets of deleted edges
    old and new targets of changed symbol resolutions

A = forward_closure(D, E0 union E1)
```

`A` includes deleted nodes temporarily as tombstones.

Then:

```text
new_live[outside A] = old_live[outside A]
new_live[inside A] = false

seed =
    active new roots in A
    union
    targets in A of incoming edges from live nodes outside A

BFS(seed, restricted to G1[A])

discard tombstones
publish new_live
```

**Soundness argument.** A reachability change can propagate only from a changed root or a changed edge destination along an old or new outgoing path. Every such destination lies in `A`. Reachability outside `A` is therefore unchanged. Recomputing from real roots and live incoming boundary edges cannot preserve a disconnected cycle.

Example:

```text
Before                  After removing R → A

R → A → B               R     A → B
    ↑   │                     ↑   │
    └───┘                     └───┘
```

`A` and `B` are cleared and receive no new boundary seed. Both become unreachable.

Adding a new root edge to either member makes both reachable again.

### Performance policy

- Use touched-word bitsets.
- Keep reverse adjacency in compact CSR form.
- Maintain changed-edge overlays between compactions.
- Compact when overlay edges exceed 12.5% of the base graph.
- Use full closure when affected nodes exceed 40% of the graph or a graph-generation mismatch prevents safe incremental reuse.

These thresholds affect work selection only. Both algorithms must return identical live sets.

---

## 2.10 Candidate shard planning

Shard membership is determined solely from validated summary facts and stable policy.

```text
ordinary shard ID = 0 .. shard_count-1
shared mono shard = 0x80000000
```

The initial deterministic policy:

1. Pin entry points, package globals and vtable ownership to shard zero.
2. Place each coroutine family as one indivisible assignment group.
3. Place multiversion dispatchers with their required local implementation family.
4. Assign ordinary groups by stable hash of their assignment key.
5. Add required inline copies through a summary-level local closure.
6. Move eligible shared instances to the mono shard.
7. Remove unreachable members.
8. Validate exactly one owner for every strong emitted symbol.
9. Compute the final member digest in canonical role/key order.

Profile-guided clustering requires its own policy version and profile digest.

Do not derive partition count from current worker occupancy. Worker concurrency may change scheduling, while output identities remain stable.

**Evidence:** `compiler/pir/cbpir_cgu.kova:1668-1742`.

---

## 2.11 Exact `CguKey` and CAS-first execution

```kova
pub struct CguKey {
    pub digest: Digest256,
}

pub struct CguArtifact {
    pub key: CguKey,
    pub object: Digest256,
    pub atom_graph: Digest256,
    pub split_dwarf: Digest256,
    pub evidence: Digest256,
    pub object_size: u64,
    pub split_dwarf_size: u64,
    pub producer: Digest256,
}
```

### Configuration digest

```text
BackendConfigDigest =
    H("kova.backend-config.v2",
      compiler_identity,
      codegen_schema,
      backend_implementation_version,
      backend_capability_version,
      canonical_target_triple,
      architecture,
      os,
      abi,
      pointer_width,
      object_format,
      cpu,
      normalized_cpu_features,
      relocation_model,
      code_model,
      optimization_level,
      size_optimization,
      sanitizer_mask,
      memory_sanitizer_mode,
      coverage_mode,
      pgo_mode,
      matched_pgo_plan,
      coroutine_mode,
      checked_only_mode,
      proof_policy,
      translation_validation_policy,
      runtime_abi,
      allocator_mode,
      crt_mode,
      debug_mode,
      split_dwarf_mode,
      normalized_debug_path_policy,
      hot_reload_mode,
      export_mode,
      output_kind,
      partition_policy_version)
```

This subsumes the current key dimensions at `compiler/kova_query_build_cas.kova:315-344`.

### Member digest

For every emitted member, hash:

```text
MemberDigest =
    H("kova.cgu-member.v2",
      instance_key,
      emission_role,
      code_digest,
      abi_digest,
      layout_digest,
      proof_consumption_digest,
      generated_family_digest,
      referenced_constant_digest,
      relevant_dependency_projection_digest,
      conditional_debug_digest)
```

### Final action key

```text
CguKey =
    H("kova.cgu-action.v2",
      BackendConfigDigest,
      stable_package_key,
      resolved_backend,
      shard_id,
      shard_count,
      shard_policy_digest,
      entry_mode,
      test_mode,
      defines_vtables,
      globals_digest,
      ordered_member_digests,
      ordered_external_abi_dependencies,
      ordered_inline_body_dependencies,
      selected_mono_ownership_digest,
      required_runtime_imports_digest,
      proof_authorization_digest)
```

Do not include output object content digests in the action key.

The resolved backend is essential. A CGU falling back to LLVM receives an LLVM action identity. It cannot publish LLVM bytes under a Direct key.

### Execution algorithm

```text
1. Validate semantic dependency projections.
2. Resolve recipe-indexed package summaries.
3. Recompute affected summary producers only on confirmed misses.
4. Resolve symbol ownership and current proof authority.
5. Update reachability from summary edges.
6. Validate summary ABI descriptors.
7. Determine final shard membership and backend.
8. Compute every CguKey.
9. Probe and pin every required object artifact.
10. Request DefPir only for unresolved CGU jobs.
11. Generate missing graphs or objects.
12. Validate bytes, receipts, digests and sidecars.
13. Publish artifact references atomically.
14. Link using ordered artifact manifests.
```

For eligible Runner or incremental disk builds, an atom-graph CAS hit is sufficient even when `.o` bytes have never been produced.

Object generation can occur later from the graph if a disk fallback requires it.

### All-hit acceptance gate

```text
summary_producer_misses             == 0
reachability_instruction_visits     == 0
abi_instruction_visits              == 0
planning_pir_materializations       == 0
planning_cbpir_validations          == 0
planning_cbpir_decodes              == 0
codegen_jobs_started                == 0
```

These counters must be incremented by the actual readers and producers.

A cache-hit percentage or a zero compiled-CGU count is insufficient.

---

# 3. Unified backend and Direct Native fast path

**Logical packages**

```text
kova.backend.common
kova.backend.abi
kova.backend.aarch64
kova.backend.x86_64
kova.backend.wasm
kova.backend.llvm
```

## 3.1 Exact backend contract

```kova
package kova.backend.common

pub enum BackendKind {
    DirectAarch64,
    DirectX86_64,
    DirectWasm32,
    Llvm,
}

pub enum TargetArch {
    Aarch64,
    X86_64,
    Wasm32,
    Wasm64,
}

pub enum TargetOs {
    MacOS,
    Linux,
    Windows,
    Wasi,
    Freestanding,
}

pub enum ObjectFormat {
    MachO64,
    Elf64,
    Coff64,
    Wasm,
}

pub enum TargetAbi {
    Aapcs64Darwin,
    Aapcs64Linux,
    SysVAmd64,
    Win64,
    Wasm32,
    Wasm64,
}

pub enum Capability {
    Lower,
    Expand,
    Fallback,
    Reject,
}

pub enum BackendMode {
    LlvmOnly,
    DirectFallback,
    DirectStrict,
}

pub struct BackendTarget {
    pub arch: TargetArch,
    pub os: TargetOs,
    pub abi: TargetAbi,
    pub format: ObjectFormat,
    pub triple: String,
    pub cpu: String,
    pub features: String,
    pub pointer_bytes: u8,
    pub little_endian: bool,
    pub stack_alignment: u32,
    pub page_bytes: u32,
    pub relocation_model: u8,
    pub code_model: u8,
    pub layout_digest: Digest256,
    pub runtime_abi: Digest256,
    pub feature_digest: Digest256,
}

pub struct ShardMembership {
    pub universe: u32,
    pub words: FrozenRows[u64],
}

pub struct BackendJob {
    pub key: CguKey,
    pub backend: BackendKind,
    pub target: BackendTarget,
    pub membership: ShardMembership,
    pub ordered_instances: FrozenRows[InstanceKey],
    pub defines_vtables: bool,
    pub emit_entry: bool,
    pub export_only: bool,
    pub hot_reload: bool,
    pub debug_mode: u8,
    pub profile_digest: Digest256,
    pub abi_digest: Digest256,
    pub proof_digest: Digest256,
    pub tv_policy: u8,
}

pub enum BackendError {
    Unsupported(String),
    InvalidPir(String),
    InvalidAbi(String),
    InvalidProof(String),
    InvalidTranslation(String),
    InvalidRelocation(String),
    Encode(String),
    Allocation(String),
    Io(String),
    Cancelled,
}
```

The native entry point:

```kova
fn emit_native(
    job: BackendJob,
    bodies: []DefPirOwner,
    mut scratch: BackendScratch
) -> Result[AtomGraphOwner, BackendError]
```

The LLVM entry point:

```kova
fn emit_llvm(
    job: BackendJob,
    bodies: []DefPirOwner,
    mut worker: LlvmCodegenService
) -> Result[CguArtifact, BackendError]
```

The Direct backend consumes the frozen body leases. The LLVM adapter explicitly requests CBPIR encoding and communicates with its codegen service.

The backend capability provider operates during summary production or planning. Unknown opcode or ABI information cannot be treated as Direct support.

---

## 3.2 Capability and fallback policy

The current capability table already distinguishes the four necessary outcomes.

**Evidence:** `compiler/direct_common/direct_caps.kova:11-24,135-153`, `compiler/direct_common/direct_types.kova:167-186`.

| Result | Meaning | Required action |
|---|---|---|
| `Lower` | Supported machine lowering | Emit directly |
| `Expand` | Supported multi-instruction or runtime-helper expansion | Validate helper ABI and emit expansion |
| `Fallback` | Valid PIR unsupported by this backend | Select another authorized backend |
| `Reject` | Invalid or forbidden input | Fail compilation |

Capability aggregation precedence:

```text
Reject > Fallback > Expand > Lower
```

The eligibility rules remain:

```text
optimization level == 0
supported target
shared == false
sanitizer == 0
memory sanitizer == false
qualified ABI and feature set
```

**Evidence:** `compiler/llvm_lower_cgu.kova:517-549`, `compiler/kova_query_build_cas.kova:272-291`.

Additional policies:

- `DirectStrict` converts `Fallback` into a user-visible unsupported-feature diagnostic.
- `DirectFallback` can route a valid unsupported CGU to LLVM.
- Invalid PIR, ABI, proof or translation validation never triggers silent backend substitution.
- Allocation failure and I/O failure propagate.
- Capability decisions are cached by implementation version and full capability-relevant inputs.
- Late unsupported discoveries discard the entire unpublished CGU and compute a new LLVM key.
- No mixed partial object is published.

The current Win64 legacy selection becomes unnecessary after qualification of the unified pipeline. Remove `KOVA_DIRECT_WIN64_LEGACY` from the production contract.

**Evidence:** `compiler/direct_x86_64/x64_lower.kova:72-88`.

---

## 3.3 `AtomGraph`

### 3.3.1 Existing object-unit capabilities

`ObjUnit` already represents:

- Text, read-only data and writable data.
- Local, global, weak and undefined symbols.
- Symbol visibility.
- Architecture-specific relocations with addends.
- Unwind operations.
- Frame events.
- Debug files, source lines and local variables.

**Evidence:** `compiler/direct_common/direct_obj.kova:16-84,94-119,147-198`.

SDD-05 promotes this information into an immutable graph before object serialization.

### 3.3.2 Exact graph structures

```kova
package kova.backend.common

pub struct AtomId {
    pub digest: Digest256,
}

pub struct LinkSymbolId {
    pub digest: Digest256,
}

pub enum AtomKind {
    Function,
    Thunk,
    Constant,
    StringLiteral,
    ReadOnlyData,
    WritableData,
    ZeroFill,
    Vtable,
    Tls,
    DispatchSlot,
    Initializer,
    Unwind,
    Debug,
    Metadata,
    Padding,
}

pub enum AtomSection {
    Text,
    Rodata,
    Data,
    Bss,
    TlsData,
    TlsBss,
    Unwind,
    Debug,
    Metadata,
}

pub enum AtomBinding {
    Local,
    Global,
    Weak,
    External,
}

pub enum AtomVisibility {
    Default,
    Hidden,
    Internal,
    Protected,
}

pub enum AtomRelocKind {
    A64Call26,
    A64Jump26,
    A64Page21,
    A64PageOff12,
    A64Prel32,
    A64GotPage21,
    A64GotLo12,
    X64Pc32,
    X64Plt32,
    X64Rel32,
    X64Addr32Nb,
    X64GotPcRel,
    X64GotPcRelX,
    X64RexGotPcRelX,
    Abs64,
}

pub struct Atom {
    pub id: AtomId,
    pub owner: InstanceKey,
    pub kind: AtomKind,
    pub section: AtomSection,
    pub alignment: u32,
    pub flags: u32,
    pub bytes: Range32,
    pub memory_size: u64,
    pub symbols: Range32,
    pub relocations: Range32,
    pub unwind: Range32,
    pub debug: Range32,
    pub group: u32,
    pub content_digest: Digest256,
    pub abi_digest: Digest256,
}

pub struct AtomSymbol {
    pub id: LinkSymbolId,
    pub name: Range32,
    pub binding: AtomBinding,
    pub visibility: AtomVisibility,
    pub atom: u32,
    pub offset: u64,
    pub size: u64,
    pub abi_digest: Digest256,
    pub flags: u32,
}

pub struct Relocation {
    pub source_atom: u32,
    pub source_offset: u32,
    pub target_symbol: u32,
    pub kind: AtomRelocKind,
    pub addend: i64,
    pub width: u8,
    pub scale: u8,
    pub flags: u16,
    pub pair_id: u32,
}

pub struct AtomGroup {
    pub key: Digest256,
    pub members: Range32,
    pub selection: u8,
    pub associative_parent: u32,
}

pub struct AtomUnwind {
    pub atom: u32,
    pub begin: u32,
    pub end: u32,
    pub prologue_bytes: u32,
    pub frame_bytes: u64,
    pub saved_gprs: u32,
    pub saved_fprs: u32,
    pub frame_register: u8,
    pub frame_offset: u8,
    pub flags: u16,
    pub events: Range32,
    pub operations: Range32,
}

pub struct AtomDebug {
    pub atom: u32,
    pub start: u32,
    pub end: u32,
    pub file: u32,
    pub line: u32,
    pub name: u32,
    pub location_kind: u8,
    pub location: i64,
    pub flags: u32,
}

pub struct AtomGraph {
    pub version: u32,
    pub key: CguKey,
    pub target_digest: Digest256,
    pub strings: FrozenBytes,
    pub payload: FrozenBytes,

    pub atoms: FrozenRows[Atom],
    pub symbols: FrozenRows[AtomSymbol],
    pub relocations: FrozenRows[Relocation],

    pub groups: FrozenRows[AtomGroup],
    pub group_members: FrozenRows[u32],

    pub unwind: FrozenRows[AtomUnwind],
    pub frame_events: FrozenRows[ObjFrameEvent],
    pub unwind_ops: FrozenRows[ObjUnwindOp],
    pub debug: FrozenRows[AtomDebug],

    pub imports: FrozenRows[u32],
    pub exports: FrozenRows[u32],
    pub roots: FrozenRows[u32],

    pub abi_digest: Digest256,
    pub proof_digest: Digest256,
    pub content_digest: Digest256,
}

@unique
pub struct AtomGraphOwner {
    island: FrozenIsland[AtomGraph],
}
```

### Stable atom identity

```text
AtomId =
    H("kova.atom.v1",
      stable_instance_or_global_key,
      atom_kind,
      generated_role,
      stable_fragment_ordinal)
```

Content changes preserve `AtomId`.

Content identity:

```text
AtomContentDigest =
    H("kova.atom-content.v1",
      target,
      kind,
      section,
      alignment,
      flags,
      unrelocated_payload,
      symbolic_relocations,
      exported_symbol_properties,
      unwind_records,
      required_debug_records)
```

A relocation's canonical identity uses the target's stable symbol key. Graph-local numerical indices do not enter the digest.

---

## 3.4 Exact `ObjUnit → AtomGraph` conversion

### AArch64 insertion point

Current implementation:

```kova
let unit = ObjUnit.create()?
defer unit.destroy()
lower_unit(unit, addr, len, opts, hot_reload, false)?
return serialize_arm64_object(opts.target, unit, opts.source_name)
```

**Evidence:** `compiler/direct_aarch64/arm64_lower.kova:636-642`.

Replace the direct serializer return with:

```kova
let unit = ObjUnit.create()?
defer unit.destroy()

lower_native_unit(job, bodies, unit, scratch)?

let graph = freeze_atom_graph(unit, job)?

return Ok(move graph)
```

The existing `arm64_lower_to_unit` at `compiler/direct_aarch64/arm64_lower.kova:656-663` demonstrates the current pre-serialization boundary.

### x86_64 insertion point

Split `x64_emit_unit` into:

```text
x64_lower_unit
    → finalized ObjUnit

freeze_atom_graph
    → immutable AtomGraph

serialize_x64_graph
    → optional ELF64 / COFF object
```

**Evidence:** `compiler/direct_x86_64/x64_lower.kova:62-88,108-139`.

Keep Win64 COMDAT selection as an object-writing policy.

### Conversion algorithm

1. Finalize prologues, labels, branch relaxation and local instruction fixups.
2. Freeze symbol definitions and resolve all forward references.
3. Collect exact fragment boundaries from the emitter.
4. Sort fragments by `(section, offset, stable identity)`.
5. Validate nonnegative sizes, bounds and alignment.
6. Map aliases at identical addresses onto one atom with multiple symbols.
7. Represent anonymous literals, padding and zero-fill explicitly.
8. Convert section-relative relocation offsets into atom-relative offsets.
9. Map target `sym_id` values into immutable graph symbols.
10. Convert section-relative debug PCs into atom-relative PCs.
11. Transfer frame events and unwind operations.
12. Validate all groups, source ranges, relocation pairs and symbol bindings.
13. Calculate canonical graph digests and freeze.

The emitter must record explicit fragment starts and sizes for anonymous data and zero-sized symbols.

Inferring atom boundaries solely from the next symbol would be unsound for existing aliases, initially empty data definitions and dynamically appended slot tables.

**Evidence:** `compiler/direct_common/direct_obj.kova:282-299,319-347`, `compiler/direct_aarch64/arm64_hotpatch.kova:63-93`.

### Vtable ownership correction

AArch64 currently infers table ownership using entry-function membership.

**Evidence:** `compiler/direct_aarch64/arm64_lower.kova:731-743`.

Replace this with the explicit `BackendJob.defines_vtables` value. Both native backends must consume identical ownership decisions.

---

## 3.5 Relocation semantics

A relocation records its unmodified instruction or data template. Reapplication always starts from this template.

Let:

```text
P = final address of the relocation field
S = final address of the resolved symbol
A = signed canonical addend
B = image base
G = resolved GOT slot address
L = resolved PLT or import thunk address
```

Use checked widened intermediate arithmetic.

| Kind | Required result |
|---|---|
| `A64Call26` | Encode `(S+A-P)/4`, signed 26-bit branch displacement |
| `A64Jump26` | Same displacement with jump opcode |
| `A64Page21` | `page4096(S+A) - page4096(P)` |
| `A64PageOff12` | Scaled low 12 bits of `S+A` |
| `A64Prel32` | Signed 32-bit `S+A-P` |
| `A64GotPage21` | Page displacement to `G+A` |
| `A64GotLo12` | Validated scaled low offset of `G+A` |
| `X64Pc32` | Signed 32-bit `S+A-P` |
| `X64Plt32` | Signed 32-bit `L+A-P` |
| `X64Rel32` | Signed 32-bit `S+A-(P+4)` |
| `X64Addr32Nb` | Unsigned 32-bit `S+A-B` |
| `X64GotPcRel*` | Signed 32-bit `G+A-P` |
| `Abs64` | Unsigned 64-bit `S+A` |

### x86_64 addend normalization

The current x64 emitter records ELF-style `-4` addends.

**Evidence:** `compiler/direct_x86_64/x64_isa.kova:370-390,499-523`.

The shared L1 `fixup_x64_rel32` computes relative to `P+4`.

**Evidence:** `packages/kova_isa/x/isa/fixup.kova:208-224`.

Therefore:

```text
ELF PC32 canonical equality

S + A - P
    =
(S + A + 4) - (P + 4)
```

When using the L1 fixup for an ELF-style `X64Pc32`, supply the checked target `S+A+4`.

For a next-IP `X64Rel32`, supply `S+A`.

Do not subtract four twice.

The COFF object adapter already performs the corresponding addend adjustment.

**Evidence:** `compiler/opt/coff_x86_64_writer.kova:487-503`.

### AArch64 validation

- Check the original instruction opcode class before patching.
- Require aligned branch targets.
- Require signed branch displacement range.
- Use the architectural 4 KiB ADRP page regardless of OS signing page size.
- Validate the PageOff12 instruction's scaling from its actual instruction word.
- Validate paired page relocations against the same target and addend.
- Preserve signed 24-bit addend restrictions for Mach-O object relocation records.

**Evidence:**

- `packages/kova_isa/x/isa/fixup.kova:87-100,147-166,192-205`
- `compiler/direct_aarch64/arm64_obj.kova:108-143`

GOT, PLT, import thunk and dynamic-loader policy belongs to the backend/linker domains. The L1 arithmetic package handles checked machine-level encoding.

---

## 3.6 Three native graph destinations

### Destination A — isolated Runner

```text
AtomGraph
    → resolve runtime allowlist
    → reserve executable and data regions
    → apply relocations against final addresses
    → publish executable memory
    → acquire execution lease
    → enter application
```

The Runner is a separate child binary.

Ordinary `run` and `test` use a previously unexecuted generation. Mutated globals, TLS and application threads must not survive between ordinary runs.

The compiler and daemon receive no executable-memory entitlement.

### Destination B — explicit live hot reload

```text
changed AtomGraphs
    → compatibility check
    → prepare replacement implementation generation
    → resolve relocations
    → validate new dispatch generation
    → atomic generation switch
    → retire old generation after quiescence
```

Preserve the existing ARM64 slot-trampoline mechanism.

**Evidence:** `compiler/direct_aarch64/arm64_hotpatch.kova:46-53,63-93`.

The present stub consists of `ADRP`, `LDR` and `BR`, with slot-table page relocations.

The new adapter must additionally model:

- Implementation symbols.
- Stable exported trampolines.
- Generation-owned writable slot blocks.
- Outstanding execution leases.
- Transaction rollback before switching generations.

A changed public ABI, vtable layout, active coroutine frame layout or incompatible retained global requires a clean restart.

### Destination C — disk linker

The same graph supplies:

- Materialization into conventional object files.
- Full-link inputs.
- Incremental placement.
- Symbol binding.
- Dirty relocation computation.
- Debug and unwind metadata updates.
- Incremental signing.

**Evidence:** `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:124-128`.

---

## 3.7 Fused `FnAnalysis`

### 3.7.1 Existing redundant work

The current implementation performs multiple independent passes over CBPIR instruction rows.

| Analysis responsibility | Existing anchor |
|---|---|
| Opcode capability scan | `compiler/direct_common/direct_caps.kova:164-190` |
| SSA shape, maximum result and closure thunk discovery | `compiler/direct_aarch64/arm64_lower.kova:994-1021` |
| Result-to-instruction mapping | `compiler/direct_aarch64/arm64_lower.kova:1065-1073` |
| Loop and local prescan | `compiler/direct_aarch64/arm64_promotion.kova:543-557` |
| Control-flow depth and promotion analysis | `compiler/direct_aarch64/arm64_promotion.kova:328-378,609-672` |
| PHI discovery and emission-time decoding | `compiler/direct_aarch64/arm64_lower.kova:1331-1362,1375-1388` |

The precise number of traversals depends on the function shape. The replacement eliminates the individual wire-decode passes, including additional recursive cursor reads in the operation emitters.

The x64 equivalents include:

- `compiler/direct_x86_64/x64_lower_body.kova:188-205`
- `compiler/direct_x86_64/x64_promote.kova:294-367`

### 3.7.2 Analysis records

```kova
pub struct ValueFacts {
    pub definition: u32,
    pub ty: u32,
    pub uses: u32,
    pub first_use: u32,
    pub last_use: u32,
    pub flags: u32,
    pub block: u32,
}

pub struct LocalFacts {
    pub symbol: u32,
    pub ty: u32,
    pub declaration: u32,
    pub declarations: u32,
    pub reads: u32,
    pub writes: u32,
    pub escape_flags: u32,
    pub score: i64,
}

pub struct BlockFacts {
    pub instructions: Range32,
    pub successors: Range32,
    pub predecessors: Range32,
    pub phi_entries: Range32,
    pub loop_depth: u16,
    pub flags: u16,
    pub weight: u64,
}

pub struct PhiInput {
    pub predecessor: u32,
    pub successor: u32,
    pub result: u32,
    pub value: u32,
    pub ty: u32,
}

pub struct CallFacts {
    pub inst: u32,
    pub target: u32,
    pub symbol: u32,
    pub abi: u32,
    pub args: Range32,
    pub flags: u32,
}

pub struct PromotionEvent {
    pub local: u32,
    pub inst: u32,
    pub block: u32,
    pub kind: u8,
    pub base_weight: u8,
}

pub struct FnAnalysis {
    pub instance: InstanceKey,
    pub instruction_count: u32,
    pub maximum_result: u32,

    pub raw_ssa: bool,
    pub has_calls: bool,
    pub has_loops: bool,
    pub has_locals: bool,
    pub has_cleanup: bool,
    pub uses_large_abi: bool,

    pub capability: Capability,
    pub first_unsupported: u32,

    pub result_to_inst: FrozenRows[u32],
    pub values: FrozenRows[ValueFacts],
    pub locals: FrozenRows[LocalFacts],
    pub blocks: FrozenRows[BlockFacts],
    pub successors: FrozenRows[u32],
    pub predecessors: FrozenRows[u32],
    pub phi_inputs: FrozenRows[PhiInput],
    pub calls: FrozenRows[CallFacts],
    pub promotion_events: FrozenRows[PromotionEvent],
    pub closure_thunks: FrozenRows[u32],
    pub emit_order: FrozenRows[u32],

    pub estimated_code_bytes: u64,
    pub estimated_relocations: u32,
}
```

`FnAnalysis` is sealed function-local scratch. It cannot escape the lifetime of its owning analysis workspace. Its `FrozenRows` remain read-only during instruction selection.

### 3.7.3 Fused algorithm

```text
analyze(function):

    preallocate from frozen table counts

    for each block:
        register instruction membership
        register cleanup and tail references

    for each instruction exactly once:
        read typed PirInst

        validate opcode and shape
        aggregate capability

        register result definition
        record maximum result

        classify raw SSA and structured operations
        record control-flow edges
        collect PHI incoming pairs

        record direct and indirect calls
        collect closure receiver thunks

        visit every referenced operand once
        accumulate use counts and last-use positions

        update local declaration and escape facts
        emit compact promotion events

        estimate code bytes and relocation count
        record checked-operation validation candidates

    resolve forward value references
    finalize predecessor CSR
    compute graph loop weights
    score promotion events
    choose physical promotions
    construct frame plan

    return sealed FnAnalysis
```

The only permitted subsequent traversals operate over compact derived facts or the immutable typed instructions needed for actual emission.

No subsequent capability check, promotion pass or control-flow analysis may reopen CBPIR instruction records.

A CBPIR input adapter performs a single validated decode to typed PIR. A local `DefPir` input requires no wire decode.

### Raw SSA classification

Preserve:

```text
raw_ssa =
    has_phi_or_jump_or_block
    OR (has_param AND NOT has_structured_local)
```

**Evidence:** `compiler/direct_aarch64/arm64_lower.kova:997-1021`.

### Promotion safety

Disqualify a local when:

- Its address escapes.
- It appears in scoped-mut, by-reference or address-helper calls.
- It serves as an exposed place root.
- Its binding is shadowed.
- Its representation is indirect.
- It participates in a conflicting cleanup or continuation.
- The target lacks a safe callee-saved representation.

Collect scoring events during the single scan. Resolve graph or PGO weights afterward without decoding instructions again.

**Evidence:** `compiler/direct_aarch64/arm64_promotion.kova:1-15,825-887`.

### Complexity

For `I` instructions, `O` operand words, `B` blocks and `E` CFG edges:

```text
Main analysis: O(I + O + B + E)
Scratch:       O(values + locals + B + E + PHI inputs)
```

Dense result maps require a verified bounded result-ID universe. Sparse or maliciously large result IDs are rejected or normalized before allocation.

---

## 3.8 Fixed register allocator state

### 3.8.1 ARM64

The current allocator stores ten scalar state entries in a `DomainVec[i64]`, plus dynamically sized promotion and free-slot vectors.

**Evidence:** `compiler/direct_aarch64/arm64_regalloc.kova:85-104`.

Replace with:

```kova
pub struct SpillSlot {
    pub offset: i64,
    pub size: u32,
    pub align: u32,
}

pub struct RegisterHome {
    pub binding: u32,
    pub register: u8,
    pub register_class: u8,
    pub dwarf_register: u16,
}

pub struct Arm64RegAllocState {
    pub gp_used: u32,
    pub fp_used: u32,
    pub frame_used: i64,

    pub cache_valid: bool,
    pub cache_slot: i32,
    pub cache_register: u8,
    pub cache_width: u8,
    pub cache_signed: bool,

    pub slots_reused: u32,
    pub bytes_reused: u64,

    pub free_count: u8,
    pub free_slots: [64]SpillSlot,

    pub promoted_gp_count: u8,
    pub promoted_fp_count: u8,
    pub promoted_gp: [10]RegisterHome,
    pub promoted_fp: [8]RegisterHome,
}
```

Register policy:

| Purpose | Registers |
|---|---|
| Temporary GP | `x9..x13` |
| Temporary FP | `v2..v7` |
| Aggregate copy scratch | `x14,x15` |
| Reserved scratch and veneers | `x16,x17` |
| Promoted GP | `x19..x28` |
| Promoted FP | `d8..d15` |
| Indirect result | `x8` where required by ABI |

**Evidence:** `compiler/direct_aarch64/arm64_regalloc.kova:1-4,65-70,114-120`.

The state is passed by explicit `mut` borrow to every mutating emitter.

Remove negative integer sentinels from the durable promotion plan. Use typed `RegisterHome` and stack-location alternatives.

### 3.8.2 x86_64

```kova
pub struct X64RegAllocState {
    pub locals_bytes: i64,
    pub saved_gpr_mask: u16,
    pub saved_xmm_mask: u16,

    pub scratch_offset: i64,
    pub begin_offset: i64,
    pub prologue_size: u32,
    pub pushed_gprs: u32,
    pub xmm_save_bytes: u32,

    pub body_alloc_bytes: i64,
    pub total_frame_bytes: i64,
    pub incoming_stack_base: i64,
    pub entry_cfa_offset: i64,
    pub outgoing_bytes: i64,

    pub shadow_bytes: u32,
    pub uses_chkstk: bool,

    pub slots_reused: u32,
    pub bytes_reused: u64,
    pub free_count: u8,
    pub free_slots: [64]SpillSlot,

    pub promotion_count: u8,
    pub promotions: [5]RegisterHome,

    pub terminated: bool,
    pub structured_blocks: u32,
    pub raw_ssa_blocks: u32,
    pub phis_lowered: u32,
    pub first_debug_line: u32,
}
```

Preserve the existing physical constraints:

| Property | SysV | Win64 |
|---|---:|---:|
| Allowed nonvolatile GPR mask | `0xF028` | `0xF0E8` |
| Nonvolatile XMM mask | `0` | `0xFFC0` |
| Shadow space | 0 | 32 |
| Stack probe threshold | ABI policy | 4,096 |
| Promotion registers | `RBX,R12–R15` | `RBX,R12–R15` |

**Evidence:**

- `compiler/direct_x86_64/x64_frame.kova:31-65,118-158`
- `compiler/direct_x86_64/x64_lower_body.kova:89-95`
- `compiler/direct_x86_64/x64_promote.kova:5-10,34-42`

### Spill allocation

Search the bounded 64-entry free-slot array for an aligned compatible slot.

Selection order:

```text
minimum wasted bytes
then minimum required alignment adjustment
then lowest offset
```

If no reusable slot exists, allocate a checked aligned stack home.

If the free array is full, stop recording additional reusable slots. Correctness continues through ordinary stack allocation.

Invalidate cached register values at calls, aliasing stores, control-flow joins and any instruction with unknown clobber behavior.

Frame events and unwind operations remain separate pre-sized output arrays. They are variable-length products.

---

## 3.9 Borrowed strings and dense shard membership

### String views

The current `slice_str` allocates a buffer and copies string bytes individually.

**Evidence:** `compiler/direct_common/direct_cbpir.kova:305-323,389-399`.

The existing direct symbol-comparison helpers already demonstrate bounded allocation-free access.

**Evidence:** `compiler/direct_common/direct_cbpir.kova:326-386`.

Introduce:

```kova
pub struct SymbolView {
    pub symbol: u32,
    pub bytes: Range32,
    pub hash: u64,
}
```

The `SymbolView` resolves through the pinned string-table owner.

Operations:

```text
symbol_equal
symbol_equal_ascii
symbol_has_prefix
symbol_has_suffix
symbol_hash
symbol_copy_to_writer
```

Validate range and UTF-8 once during table construction or wire import.

Materialize owned `String` values only for diagnostics, externally owned API output and unavoidable platform calls.

### Shard membership

The current membership helper linearly searches shard IDs.

**Evidence:** `compiler/direct_common/direct_cbpir.kova:1068-1075`.

Replace it with:

```text
word_count = ceil(function_count / 64)

contains(id):
    require id < function_count
    return (words[id >> 6] & (1u64 << (id & 63))) != 0
```

The planner expands stackless families and required inline members before freezing the membership bitset.

Delete backend suffix-based repeated family expansion from the hot path.

**Evidence:** `compiler/direct_common/direct_cbpir.kova:1077-1107`.

---

## 3.10 Direct translation validation

The current Direct validator supports selected 32-bit and 64-bit addition and subtraction operations.

**Evidence:** `compiler/direct_common/direct_tv.kova:28-35`.

Preserve and strengthen its evidence binding.

Compile-time receipts bind:

```text
stable operation ID
target
atom ID
function-relative byte interval
operand registers
opcode and width
signedness
required runtime check
instruction digest
symbolic relocation digest
atom content digest
```

Object serialization additionally binds the final object content digest and translated offsets.

Runner and disk-link publication additionally bind final address-sensitive relocation results.

Existing object validation already binds emitted intervals and relocation-sensitive object identity.

**Evidence:** `compiler/direct_common/direct_tv.kova:293-329`, `compiler/direct_backend.kova:222-248`.

Policy:

- Required coverage missing at capability evaluation can select a qualified backend.
- A previously validated operation failing replay is a hard error.
- Incorrect instruction bytes or operand allocation are hard errors.
- Uncovered operations cannot be reported as validated.
- Compute a graph or object digest once per immutable artifact, then reuse that digest across receipts.

---

## 3.11 Wasm32 sibling backend

Wasm32 shares validated PIR, capability selection, ABI descriptors and proof policy. It has its own module and table representation.

```kova
pub struct Wasm32Backend {
    pub target: BackendTarget,
    pub memory_pages: u32,
    pub table_slots: u32,
    pub layered: bool,
    pub import_shared: bool,
    pub abi_version: u32,
}

pub struct WasmFunctionRef {
    pub instance: InstanceKey,
    pub function_index: u32,
    pub table_slot: u32,
    pub type_index: u32,
}

pub struct WasmModulePlan {
    pub functions: FrozenRows[WasmFunctionRef],
    pub table_size: u32,
    pub initial_pages: u32,
    pub type_digest: Digest256,
    pub import_digest: Digest256,
    pub export_digest: Digest256,
}

fn emit_wasm32(
    backend: Wasm32Backend,
    job: BackendJob,
    bodies: []DefPirOwner,
    plan: WasmModulePlan
) -> Result[CguArtifact, BackendError]
```

Preserve:

- 32-bit pointer representation.
- Reserved null table slot zero.
- Stackless resume/destroy indirect signature `(i32,i32) → i32`.
- Explicit stackless-split verification.
- ABI-specific capability checks.
- Explicit limitations on supported parameter and result types.

**Evidence:** `compiler/direct_wasm32.kova:590-646,653-679`.

Valid unsupported Wasm32 features can fall back to LLVM Wasm under the selected policy. Invalid stackless or physical ABI state is rejected.

The Wasm backend emits Wasm module or relocatable artifacts. Native `AtomGraph` allocation and machine fixups do not participate.

---

## 3.12 Strict `kova_isa` bootstrap boundary

The Stage-1 allowlist stays exactly:

```text
packages/kova_isa/x/isa/types.kova
packages/kova_isa/x/isa/aarch64_types.kova
packages/kova_isa/x/isa/x86_64_types.kova
packages/kova_isa/x/isa/aarch64_enc.kova
packages/kova_isa/x/isa/x86_64_enc.kova
packages/kova_isa/x/isa/fixup.kova
packages/kova_isa/x/isa/metadata_types.kova
```

**Evidence:** `cmake/KovaIsaBootstrapSources.cmake:1-26`.

Explicitly excluded:

```text
L2
    core.kova
    aarch64.kova
    x86_64.kova
    metadata.kova
    isa.kova

L3
    exec_mem.kova
    linker.kova
```

The Stage-1 compiler owns graph storage, object formats, symbol resolution and disk placement.

The isolated Runner may import L3.

`packages/kova_isa/x/isa/linker.kova:1-13` explicitly places its executable-memory and relocation lifecycle outside the Stage-1 allowlist.

---

# 4. Linker architecture A — `LinkTarget`, split bridge and isolated LLD worker

**Logical package** `kova.link`  
**Architecture layer** L8

## 4.1 Remove linker CGU construction

The current native path:

```text
qbuild_link_native
    → lil_cgu_open
        → kova_llvm_bridge_cgu_create_with_cpu
            → initialize_targets
            → createTargetMachine
    → lil_link_objects
    → worker
```

Evidence:

- `compiler/kova_query_build.kova:2925-2931`
- `compiler/llvm_lower_cgu.kova:206-247`
- `compiler/backend/llvm/bridge/llvm_bridge.cpp:900,935-945`

The existing public C bridge already states that linking operates independently of a live CGU.

**Evidence:** `compiler/backend/llvm/bridge/llvm_bridge.h:126-131`.

The Kova interface must enforce that separation.

---

## 4.2 Exact `LinkTarget`

```kova
package kova.link

pub enum LinkTargetKind {
    Native,
    Wasm32,
    Wasm64,
}

pub enum LinkOutputKind {
    Archive,
    NativeExecutable,
    NativeShared,
    WasmStandalone,
    WasmLayered,
    Relocatable,
}

pub enum LinkDriver {
    MachO,
    Elf,
    Coff,
    Wasm,
    Archive,
    AndroidNdk,
}

pub struct LinkTarget {
    pub kind: LinkTargetKind,
    pub driver: LinkDriver,
    pub arch: TargetArch,
    pub os: TargetOs,
    pub abi: TargetAbi,
    pub format: ObjectFormat,

    pub triple: String,
    pub pointer_bytes: u8,
    pub little_endian: bool,

    pub deployment_major: u16,
    pub deployment_minor: u16,
    pub deployment_patch: u16,

    pub page_bytes: u32,
    pub sdk_identity: Digest256,
    pub sysroot_identity: Digest256,
    pub runtime_abi: Digest256,
    pub toolchain_identity: Digest256,
}

pub struct LinkInput {
    pub path: String,
    pub content: Digest256,
    pub graph_content: Digest256,
    pub size: u64,
    pub kind: u8,
    pub flags: u32,
}

pub struct LinkPlan {
    pub target: LinkTarget,
    pub output_kind: LinkOutputKind,
    pub output: String,
    pub inputs: Vec[LinkInput],
    pub arguments: Vec[String],
    pub options_digest: Digest256,
    pub runtime_digest: Digest256,
    pub inputs_digest: Digest256,
    pub action: Digest256,
}
```

`LinkTarget` has no CGU handle, LLVM context, data layout object, target machine, bridge-owned strings or shared error buffer.

### Resolution

```kova
fn resolve_link_target(
    requested: String,
    output: LinkOutputKind,
    config: CompileSessionConfig,
    roots: LilRoots
) -> Result[LinkTarget, LinkError]
```

Resolution uses:

1. Explicit triple or the compiler's build-time host triple.
2. Canonical alias normalization.
3. An immutable architecture/OS/ABI table.
4. Explicit deployment settings.
5. Validated SDK and sysroot selection.
6. Runtime ABI metadata.
7. Driver qualification.

Do not call LLVM to discover an ordinary Direct target.

Retain the existing native/wasm numeric C ABI values at the bridge boundary.

| Target | C value |
|---|---:|
| Native | 1 |
| Wasm32 | 2 |
| Wasm64 | 3 |

| Output | C value |
|---|---:|
| Archive | 0 |
| Native executable | 1 |
| Native shared | 2 |
| Wasm standalone | 3 |
| Wasm layered | 4 |
| Relocatable | 5 |

**Evidence:** `compiler/backend/llvm/bridge/llvm_bridge.h:40-89`.

### Replacement signatures

```kova
fn qbuild_link_native(
    objects: []LinkInput,
    output: String,
    kind: LinkOutputKind,
    target: LinkTarget,
    options: LilBackendOptions,
    roots: LilRoots,
    mut service: LinkService
) -> Result[void, LinkError]

fn lil_link_objects(
    target: LinkTarget,
    plan: LinkPlan,
    mut service: LinkService
) -> Result[LinkResult, LinkError]

fn lil_native_inputs(
    target: LinkTarget,
    objects: []LinkInput,
    options: LilBackendOptions,
    roots: LilRoots,
    shared: bool,
    output: String,
    mut args: Vec[String]
) -> Result[void, LinkError]
```

Migrate all link-only CGU creation paths:

| File | Required change |
|---|---|
| `compiler/kova_query_build.kova:2925-2931` | Remove parent CGU |
| `compiler/llvm_lower_link.kova:395-466` | Replace link/archive/prelink CGU parameters |
| `compiler/llvm_lower_link.kova:1560-1626` | Consume `LinkPlan` |
| `compiler/llvm_lower_link.kova:1920-1935` | Remove single-object CGU |
| `compiler/llvm_lower_cgu.kova:1256-1295` | Remove sharded-link parent CGU |
| `compiler/llvm_ir_lower.kova:289-306,382-393` | Delay LLVM creation until selected LLVM emission |
| `compiler/kova_s1_driver.kova:163-167` | Replace archive CGU construction |

The existing shard-level Direct-first approach at `compiler/llvm_lower_cgu.kova:679-701` is the correct direction. Apply it consistently to unsharded and coordinator paths.

### Compatibility-sensitive linker behavior

Preserve:

- Android shared-library dispatch.
- MacOS runtime ABI embedding.
- Driver-specific input ordering.
- Linux CRT and sysroot policy.
- Windows CRT selection.
- Runtime archives and library ordering.
- Retained debug object and archive paths.
- Observation symbol extraction.
- Sanitizer and release sidecars.
- Order-file verification.

**Evidence:** `compiler/kova_query_build.kova:2882-2923`, `compiler/llvm_lower_link.kova:408-428,1148-1185,1566-1625`.

---

## 4.3 Split native bridge

### Target library topology

```text
kova / kova daemon
    │
    ├── Kova link planner
    │       │
    │       └── kova-lld-worker
    │               └── libkova_lld_bridge
    │                       ├── host LLD driver
    │                       ├── optional lldWasm
    │                       ├── lldCommon
    │                       └── required LLVM utility closure
    │
    └── LLVM codegen service, when selected
            └── libkova_llvm_codegen_bridge
                    ├── LLVM target initialization
                    ├── TargetMachine
                    ├── IRBuilder and PIR lowering
                    ├── PassBuilder
                    ├── CodeGen
                    └── optional ORC/JITLink components
```

### 4.3.1 C++ source ownership

| New source | Responsibility |
|---|---|
| `lld_bridge.h` | Versioned C ABI |
| `lld_bridge.cpp` | Target validation, driver selection and link invocation |
| `lld_arguments.cpp` | Response expansion and ordered argument validation |
| `lld_archive.cpp` | Deterministic archive creation |
| `lld_worker_main.cpp` | Process initialization, framed IPC and worker lifetime |
| `macho_stack.c` | Existing Mach-O stack adjustment and signature refresh |
| `llvm_codegen_bridge.cpp` | CGU ownership, optimization and object emission |
| `llvm_codegen_bridge.h` | LLVM codegen ABI |
| `llvm_codegen_bridge_lazy.c` | Codegen-only lazy loading |
| `lld_bridge_lazy.c` | Linker-only loading inside qualified linker process |

Existing extraction anchors:

- `compiler/backend/llvm/bridge/llvm_bridge.cpp:510-721` — driver, arguments and link execution.
- `compiler/backend/llvm/bridge/llvm_bridge.cpp:1418-1492` — archive, native and Wasm entry points.
- `compiler/backend/llvm/bridge/llvm_bridge.cpp:1533-1602` — existing one-shot worker handling.
- `compiler/backend/llvm/bridge/llvm_bridge.cpp:282-303,891-949` — codegen-specific target initialization.
- `compiler/backend/llvm/bridge/llvm_bridge.cpp:1127-1154` — machine-dependent PIR lowering and ThinLTO configuration.

### 4.3.2 C ABI

```c
#ifndef KOVA_LLD_BRIDGE_H
#define KOVA_LLD_BRIDGE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KOVA_LLD_ABI_V1 1u

typedef struct {
    const uint8_t *data;
    uint32_t length;
    uint32_t reserved;
} KovaLldStringV1;

typedef struct {
    uint32_t struct_size;
    uint32_t abi_version;
    uint32_t target_kind;
    uint32_t driver;
    uint32_t output_kind;
    uint32_t flags;

    KovaLldStringV1 triple;
    KovaLldStringV1 output;

    const KovaLldStringV1 *arguments;
    uint32_t argument_count;
    uint32_t diagnostic_limit;
} KovaLldRequestV1;

typedef struct {
    uint32_t struct_size;
    uint32_t abi_version;
    int32_t status;
    int32_t driver_exit_code;

    uint32_t can_run_again;
    uint32_t flags;

    uint64_t driver_ns;
    uint64_t postprocess_ns;

    uint8_t *diagnostics;
    uint32_t diagnostic_capacity;
    uint32_t diagnostic_length;
} KovaLldResultV1;

enum {
    KOVA_LLD_OK = 0,
    KOVA_LLD_INVALID_REQUEST = 1,
    KOVA_LLD_UNSUPPORTED_TARGET = 2,
    KOVA_LLD_LINK_FAILED = 3,
    KOVA_LLD_IO_ERROR = 4,
    KOVA_LLD_INTERNAL_ERROR = 5,
    KOVA_LLD_UNAVAILABLE = 6
};

uint32_t kova_lld_abi_version_v1(void);

int32_t kova_lld_link_v1(
    const KovaLldRequestV1 *request,
    KovaLldResultV1 *result);

int32_t kova_lld_archive_v1(
    const KovaLldRequestV1 *request,
    KovaLldResultV1 *result);

#ifdef __cplusplus
}
#endif

#endif
```

C ABI invariants:

- All pointers are caller-owned for the duration of the call.
- Strings are explicitly length-delimited.
- Embedded NULs are rejected before conversion into C strings.
- Zero-length linker arguments are rejected.
- Reserved fields are zero.
- Errors never cross the C ABI as exceptions.
- The caller allocates bounded diagnostic storage.
- `can_run_again` is initialized to zero before invocation.
- Successful archive generation preserves deterministic member names and ordering.

The existing archive policy uses `m0.o`, `m1.o` and subsequent deterministic member names.

**Evidence:** `compiler/backend/llvm/bridge/llvm_bridge.cpp:1418-1441`.

---

## 4.4 CMake specification

Replace the single combined bridge construction currently located in `cmake/KovaLlvmBridge.cmake:222-284`.

### Proposed main target construction

```cmake
set(KOVA_BRIDGE_DIR
    "${CMAKE_CURRENT_SOURCE_DIR}/compiler/backend/llvm/bridge")

if(APPLE)
    set(KOVA_LLD_NATIVE_DRIVER lldMachO)
elseif(WIN32)
    set(KOVA_LLD_NATIVE_DRIVER lldCOFF)
else()
    set(KOVA_LLD_NATIVE_DRIVER lldELF)
endif()

set(KOVA_LLD_SOURCES
    "${KOVA_BRIDGE_DIR}/lld_bridge.cpp"
    "${KOVA_BRIDGE_DIR}/lld_arguments.cpp"
    "${KOVA_BRIDGE_DIR}/lld_archive.cpp"
)

if(APPLE)
    list(APPEND KOVA_LLD_SOURCES
        "${KOVA_BRIDGE_DIR}/macho_stack.c")
endif()

set(KOVA_CODEGEN_SOURCES
    "${KOVA_BRIDGE_DIR}/llvm_codegen_bridge.cpp"
    "${KOVA_BRIDGE_DIR}/pir_types.cpp"
    "${KOVA_BRIDGE_DIR}/pir_lower.cpp"
    "${KOVA_BRIDGE_DIR}/pir_lower_expr.cpp"
    "${KOVA_BRIDGE_DIR}/pir_lower_agg.cpp"
    "${KOVA_BRIDGE_DIR}/pir_lower_control.cpp"
    "${KOVA_BRIDGE_DIR}/pir_lower_rt.cpp"
    "${KOVA_BRIDGE_DIR}/pir_dwarf.cpp"
)

set(KOVA_BRIDGE_TYPE SHARED)

if(KOVA_STATIC_TOOLCHAIN)
    set(KOVA_BRIDGE_TYPE STATIC)
endif()

add_library(kova_lld_bridge
    ${KOVA_BRIDGE_TYPE} ${KOVA_LLD_SOURCES})

add_library(kova_llvm_codegen_bridge
    ${KOVA_BRIDGE_TYPE} ${KOVA_CODEGEN_SOURCES})

foreach(target IN ITEMS
        kova_lld_bridge
        kova_llvm_codegen_bridge)
    target_include_directories(${target}
        PUBLIC "${KOVA_BRIDGE_DIR}"
        SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})

    target_compile_definitions(${target}
        PRIVATE ${LLVM_DEFINITIONS_LIST})

    set_target_properties(${target} PROPERTIES
        POSITION_INDEPENDENT_CODE ON
        CXX_VISIBILITY_PRESET hidden
        VISIBILITY_INLINES_HIDDEN ON)
endforeach()

target_include_directories(kova_lld_bridge SYSTEM PRIVATE
    ${LLD_INCLUDE_DIRS})

llvm_map_components_to_libnames(KOVA_LLD_LLVM_LIBS
    Support
    Object
    BinaryFormat
    TargetParser
    Option
    Demangle)

llvm_map_components_to_libnames(KOVA_CODEGEN_LLVM_LIBS
    Core
    Support
    Target
    TargetParser
    MC
    Object
    BitWriter
    Passes
    CodeGen
    Analysis
    TransformUtils
    ScalarOpts
    IPO
    DebugInfoDWARF
    ${KEEL_LLVM_TARGETS})

target_link_libraries(kova_lld_bridge PRIVATE
    ${KOVA_LLD_NATIVE_DRIVER}
    lldCommon
    ${KOVA_LLD_LLVM_LIBS})

if(KOVA_ENABLE_WASM_LINK)
    target_link_libraries(kova_lld_bridge PRIVATE lldWasm)
    target_compile_definitions(kova_lld_bridge PRIVATE
        KOVA_LLD_HAS_WASM=1)
endif()

target_link_libraries(kova_llvm_codegen_bridge PRIVATE
    ${KOVA_CODEGEN_LLVM_LIBS})

add_executable(kova_lld_worker
    "${KOVA_BRIDGE_DIR}/lld_worker_main.cpp")

set_target_properties(kova_lld_worker PROPERTIES
    OUTPUT_NAME "kova-lld-worker")

target_link_libraries(kova_lld_worker PRIVATE
    kova_lld_bridge)
```

This is the intended target separation. The final CMake integration must preserve the existing SDK discovery, imported-target, static archive, shared-library, runtime-library and platform-specific settings.

### Required CMake integration details

1. Split toolchain cache identities into `lld-bridge` and `llvm-codegen-bridge`.
2. Split exported symbol maps and install-name configuration.
3. Preserve the current `LLVM_ENABLE_RTTI` handling.
4. Apply LLVM-specific target registration definitions only to codegen.
5. Attach optional `llvm_bridge_jit.cpp` objects exclusively to the codegen target.
6. Keep `macho_stack.c` exclusively on the native linker side.
7. Define explicit prebuilt inputs for each bridge and reject incompatible ABI versions.
8. Update compiler and worker packaging, including relative library search paths.
9. Build the persistent worker as its own binary.
10. Add configure-time and CI link-closure checks.

### Important LLVM dependency constraint

The pinned CMake explicitly documents that distribution static `liblldELF.a` may call `llvm::InitializeAllTargets()` for LTO.

**Evidence:** `cmake/KovaLlvmBridge.cmake:89-108`.

Consequently, specifying only `Support` and `Object` in `target_link_libraries` cannot guarantee a physically minimal bridge with arbitrary upstream LLD binaries.

SDD-05 requires two distinct qualification gates:

- **Logical separation.** The linker bridge contains no CGU, TargetMachine, LLVM IRBuilder, PassBuilder or PIR codegen implementation.
- **Physical separation.** The release lightweight linker uses an LLD build with a qualified native-object-only dependency closure, or an isolated shared LLD distribution whose actual closure is recorded.

Where an SDK requires additional transitive LLVM libraries, resolve them explicitly for the worker. Do not quietly reconnect the codegen bridge.

For a strict minimal distribution, use a qualified LLD build that excludes the LTO backend path.

Native object-only links must reject unexpected bitcode inputs. LLVM release LTO is handled as a separately selected LLVM code-generation phase before the native object-only link contract.

### CMake configuration probe

Compile and link a minimal feature probe using the selected installed `lld/Common/Driver.h` to establish:

```text
lldMain available
DriverDef registration supported
Result.retCode available
Result.canRunAgain available
selected driver available
```

Persistent mode is disabled if this probe fails. The isolated one-shot path remains mandatory.

This SDD does not assume a successfully compiled `lldMain` signature for the pinned build environment because builds were explicitly excluded.

---

## 4.5 Lazy loader replacement

The current lazy shim loads both codegen and linker symbols through a shared `pthread_once` state.

**Evidence:** `compiler/backend/llvm/bridge/llvm_bridge_lazy.c:40-107,215-278,302-324,580-606`.

Implement independent loader states.

```c
typedef struct {
    void *handle;
    uint32_t abi_version;
    int initialized;
    int available;
    char error[512];
} KovaBridgeLoaderState;
```

Codegen loader:

```text
libkova_llvm_codegen_bridge.dylib
libkova_llvm_codegen_bridge.so
kova_llvm_codegen_bridge.dll
```

Linker loader:

```text
libkova_lld_bridge.dylib
libkova_lld_bridge.so
kova_lld_bridge.dll
```

Each loader requires:

- Independent one-time initialization.
- Independent function table.
- ABI-version check before resolving operational entries.
- Independent environment override.
- Relative installation-path resolution.
- Clear diagnostics for unavailable or incompatible libraries.
- Local symbol visibility.

The compiler's normal Direct path should not invoke either lazy loader. The isolated linker worker loads the linker bridge.

Additional traps to remove from the Direct path:

- Calling the LLVM host CPU profiler during cache-key construction.
- Querying a canonical layout through an LLVM CGU.
- Creating a CGU solely for inspection or sharding decisions.
- Replaying LLVM IR translation validation during Direct-only builds.
- Loading the combined worker symbol to perform native linking.

The existing `resolve_layout` helper constructs a CGU internally.

**Evidence:** `compiler/backend/llvm/bridge/llvm_bridge.cpp:738-751`.

### Hard mechanism gate

```text
direct_build && no_backend_fallback:
    llvm_target_machines_created == 0
    llvm_codegen_bridge_loads    == 0
    llvm_codegen_jobs            == 0
```

Record machine-creation attempts at the actual creation site, including worker processes.

For mixed Direct/LLVM builds, require:

```text
llvm_target_machines_created_by_link == 0
```

---

## 4.6 Persistent isolated LLD worker

### 4.6.1 Process model

```text
LinkService
    ├── bounded request queue
    ├── one active worker per qualified driver configuration
    ├── independent watchdog
    ├── isolated one-shot fallback
    └── output publication coordinator
```

Initial policy provides one persistent worker per admitted link lane. Each worker processes one request at a time.

No simultaneous `lldMain` calls within one process.

The existing LLVM worker launches a fresh process with a request file and a 1 MiB diagnostic capture limit.

**Evidence:** `compiler/llvm_worker.kova:114-138,401-423`.

The new worker uses inherited pipes or an equivalent private bidirectional process channel.

LLVM codegen workers and LLD workers have independent protocols, process lifetimes and recycling policies.

### 4.6.2 Lifecycle

```text
Absent
  → Starting
  → Handshake
  → Ready
  → Busy(request_id)
  → Ready

Busy
  → Draining
  → Reaped
  → Absent

Starting / Handshake / Ready / Busy
  → Failed
  → Draining
  → Reaped
```

A timeout requests termination. The worker slot and request backing remain owned until process termination and handle reclamation are confirmed.

---

## 4.7 Exact IPC protocol `KLW1`

### 4.7.1 Frame header

All values use little-endian encoding.

```kova
@repr(.c)
pub struct LldFrameHeader {
    pub magic: u32,
    pub version: u16,
    pub message: u16,
    pub payload_bytes: u32,
    pub flags: u32,
    pub generation: u64,
    pub request_id: u64,
    pub budget_ms: u32,
    pub reserved: u32,
}
```

| Offset | Width | Field |
|---:|---:|---|
| 0 | 4 | ASCII `KLW1` |
| 4 | 2 | Protocol version `1` |
| 6 | 2 | Message type |
| 8 | 4 | Payload byte length |
| 12 | 4 | Flags |
| 16 | 8 | Worker generation |
| 24 | 8 | Request ID |
| 32 | 4 | Remaining execution budget |
| 36 | 4 | Reserved zero |

Total header size is **40 bytes**.

Message types:

| Value | Message |
|---:|---|
| 1 | HELLO |
| 2 | HELLO_ACK |
| 3 | LINK |
| 4 | ARCHIVE |
| 5 | RESULT |
| 6 | SHUTDOWN |
| 7 | PING |
| 8 | PONG |
| 9 | PROTOCOL_ERROR |

### 4.7.2 Initial hard limits

| Resource | Limit |
|---|---:|
| Request payload | 8 MiB |
| Response payload | 1 MiB + 256 bytes |
| Expanded argument count | 32,768 |
| Individual argument | 64 KiB |
| Triple | 256 bytes |
| Output path | 32 KiB |
| Response-file recursion | 16 |
| Diagnostic capture | 1 MiB |
| Outstanding requests per worker | 1 |
| Coordinator queue | 32 |
| Handshake timeout | 5 s |
| Default Debug request timeout | 30 s |
| Default release request timeout | 120 s |
| Absolute request timeout | 600 s |
| Maximum successful requests | 256 |
| Idle retirement | 120 s |
| Soft RSS recycle threshold | 512 MiB |
| Hard worker RSS limit | 1 GiB |
| Graceful termination interval | 250 ms |
| One-shot retries | 1 |

These are proposed defaults. The governor may grant lower memory or time budgets. Semantic keys exclude these operational limits.

### 4.7.3 Handshake payload

`HELLO` is exactly 80 bytes.

| Offset | Width | Field |
|---:|---:|---|
| 0 | 32 | Compiler identity |
| 32 | 32 | Expected linker bridge identity |
| 64 | 4 | Required bridge ABI |
| 68 | 4 | Driver mask |
| 72 | 4 | Maximum response bytes |
| 76 | 4 | Required feature flags |

`HELLO_ACK` is exactly 88 bytes.

| Offset | Width | Field |
|---:|---:|---|
| 0 | 32 | Worker identity |
| 32 | 32 | Actual linker bridge identity |
| 64 | 4 | Bridge ABI |
| 68 | 4 | Available driver mask |
| 72 | 4 | Reentry-supported flag |
| 76 | 4 | Maximum request bytes |
| 80 | 8 | Bridge load duration in ns |

A worker whose identity or ABI fails validation is reaped before processing a link request.

### 4.7.4 Link request payload

Fixed prefix of 96 bytes:

| Offset | Width | Field |
|---:|---:|---|
| 0 | 4 | Target kind |
| 4 | 4 | Driver |
| 8 | 4 | Output kind |
| 12 | 4 | Request options |
| 16 | 4 | Argument count |
| 20 | 4 | Diagnostic limit |
| 24 | 4 | Triple length |
| 28 | 4 | Staging path length |
| 32 | 32 | Link action digest |
| 64 | 32 | Toolchain identity |

Following the prefix:

```text
triple[triple_length]
staging_path[path_length]

repeat argument_count:
    argument_length:u32
    argument[argument_length]
```

The payload must end exactly after the last argument.

No pointer values, serialized process handles or environment-dependent working-directory assumptions are transmitted.

### 4.7.5 Result payload

Fixed prefix of 96 bytes:

| Offset | Width | Field |
|---:|---:|---|
| 0 | 4 | Service status |
| 4 | 4 | Signed driver exit code |
| 8 | 4 | `can_run_again` |
| 12 | 4 | Flags |
| 16 | 8 | Worker RSS bytes |
| 24 | 8 | Driver duration ns |
| 32 | 8 | Postprocess duration ns |
| 40 | 8 | Output size |
| 48 | 32 | Echoed link action digest |
| 80 | 4 | Diagnostic length |
| 84 | 4 | Diagnostic truncation flag |
| 88 | 8 | Completed worker request count |

Follow with exactly `diagnostic_length` bytes.

The compiler accepts a result only when:

- Message type is correct.
- Generation and request ID match the outstanding request.
- Echoed action identity matches.
- All lengths are valid.
- Status is recognized.
- The expected staged output exists and passes format validation.
- Reentry status and process health are accounted for.

### 4.7.6 Argument and output policy

Preserve the existing response expansion and driver override protections at `compiler/backend/llvm/bridge/llvm_bridge.cpp:632-655`.

The new implementation must bound both original and expanded arguments.

Reject arguments capable of overriding the selected:

- Output path.
- Driver or flavor.
- Link mode.
- Target architecture.
- Unapproved output-producing side effects.

The exact flattened sequence that passes validation is supplied to the driver.

Native driver selection preserves existing platform arguments.

**Evidence:** `compiler/backend/llvm/bridge/llvm_bridge.cpp:1445-1492`.

---

## 4.8 `lldMain` reentry contract

The current implementation invokes a selected driver function directly.

**Evidence:** `compiler/backend/llvm/bridge/llvm_bridge.cpp:681-688,1570-1574`.

Replace persistent-mode dispatch with the SDK-qualified `lldMain` interface.

Indicative C++ adapter:

```cpp
static LinkOutcome invoke_lld(
    llvm::ArrayRef<const char *> argv,
    llvm::raw_ostream &out,
    llvm::raw_ostream &err,
    llvm::ArrayRef<lld::DriverDef> drivers)
{
    const auto result =
        lld::lldMain(argv, out, err, drivers);

    return {
        result.retCode,
        result.canRunAgain
    };
}
```

The worker:

- Initializes process-level LLVM support once.
- Registers only the qualified native and optional Wasm drivers.
- Creates request-local argument and diagnostic storage.
- Invokes `lldMain` synchronously.
- Captures `retCode` and `canRunAgain`.
- Destroys request-local storage before entering `Ready`.
- Releases memory and checks RSS between requests.

Do not manually reset arbitrary LLVM command-line globals to manufacture reentry safety.

### Result matrix

| Driver result | Worker action | Parent action |
|---|---|---|
| Success and reusable | Return success | Validate and publish |
| Ordinary link error and reusable | Return diagnostics, retire under initial policy | Return link failure |
| `canRunAgain == false` | Return terminal result and exit | Discard stage and retry once in isolation |
| Fatal signal or EOF | Process dies | Reap and retry once |
| Corrupt or truncated response | Retire | Reap and retry once |
| Timeout | Terminate and reap | Retry only within remaining deadline |
| RSS above soft threshold after success | Return result and retire | Accept validated result |
| RSS above hard threshold | Terminate and reap | Discard stage and use bounded fallback |
| User cancellation | Terminate and reap | Return cancellation |
| Invalid request | Reject | Return diagnostic |

A failed persistent worker never reuses its previous staging file for the retry.

The one-shot fallback launches the same isolated worker in single-request mode. It must work without persistent reentry support.

A deterministic link error, such as duplicate symbols or an unresolved external, is returned to the user without redundant retries.

### Mach-O postprocessing

Preserve the existing `LC_MAIN.stacksize` correction and associated signature refresh.

**Evidence:** `compiler/backend/llvm/bridge/macho_stack.c:1,24-27,45-63,78-109`.

The worker must complete such corrections before the output is accepted.

---

## 4.9 Exact link telemetry

The pinned implementation currently records aggregate link time.

**Evidence:** `compiler/kova_query_build.kova:3406-3415`.

SDD-05 standardizes the following nine microsecond fields. The middle field names are defined here because the pinned sources do not contain a complete existing nine-field schema.

```kova
pub struct LinkTimings {
    pub link_parent_cgu_us: u64,
    pub link_native_inputs_us: u64,
    pub link_worker_spawn_us: u64,
    pub link_worker_ipc_us: u64,
    pub link_bridge_load_us: u64,
    pub link_lld_us: u64,
    pub link_codesign_us: u64,
    pub link_publish_us: u64,
    pub link_total_us: u64,
}
```

| Metric | Measurement boundary |
|---|---|
| `link_parent_cgu_us` | Time spent opening parent CGUs specifically for linking. Must be zero in v2 |
| `link_native_inputs_us` | Resolve target, runtime, SDK, sysroot, ordered inputs, archive requests and link-cache eligibility |
| `link_worker_spawn_us` | Process creation and startup until bridge initialization begins |
| `link_worker_ipc_us` | Request encoding, transport, scheduling and response decoding, excluding measured worker execution |
| `link_bridge_load_us` | Worker-side bridge library load and ABI initialization |
| `link_lld_us` | Actual LLD driver invocation |
| `link_codesign_us` | Signature construction, refresh and verification, including relevant Mach-O postprocessing |
| `link_publish_us` | Output validation, sidecars, final move and publication |
| `link_total_us` | End-to-end link critical path |

Use monotonic nanosecond clocks internally. Convert to microseconds at telemetry publication.

The total is measured independently. Do not reconstruct it by summing rounded subphases.

When a phase is absent, report zero.

Record separate counters and detailed trace events for:

```text
llvm_target_machines_created
llvm_target_machines_created_by_link
llvm_codegen_bridge_loads
lld_bridge_loads
lld_worker_spawns
lld_worker_reuses
lld_worker_recycles
lld_worker_crashes
lld_worker_timeouts
lld_worker_one_shot_retries
lld_worker_peak_rss_bytes
link_incremental_attempts
link_incremental_successes
link_incremental_fallbacks
```

Incremental links additionally report internal placement, relocation, dirty-write and verification durations as nested trace events.

---

# 5. Linker architecture B — Pure-Kova incremental disk linker

**Logical packages**

```text
kova.link.incremental
kova.link.incremental.placement
kova.link.incremental.relocation
kova.link.incremental.macho
kova.link.incremental.elf
kova.link.incremental.pe
```

## 5.1 Initial support contract

The initial incremental linker is intended for qualified development builds.

Cold linking establishes a validated executable template. Eligible subsequent edits are applied entirely through Kova graph placement, relocation, metadata updates and staged publication.

| Feature | Initial policy |
|---|---|
| Direct Native Debug executable | Eligible |
| Stable target, runtime and import configuration | Required |
| Private function body change | Eligible |
| Private atom growth within qualified capacity | Eligible |
| Movable private atom with complete reverse references | Eligible |
| Unchanged dynamic import geometry | Required |
| Public ABI or layout change | Full link |
| Dynamic library set change | Full link |
| Unqualified TLS changes | Full link |
| Release optimization or sanitizers | Full link |
| Unsupported externally linked inputs | Full link |
| Unqualified debug/unwind mutation | Full link |

The initial validated seed allows the linker to delegate complex platform startup and dynamic-loader construction to the established linker while implementing the warm edit path in Kova.

---

## 5.2 Reuse boundaries

The repository contains useful relocatable object machinery.

| Component | Existing reusable responsibilities |
|---|---|
| `compiler/opt/elf64_direct_writer.kova:56-99,208-257` | ELF symbols, relocation widths and validation |
| `compiler/opt/elf64_direct_writer.kova:289-300,421` | Relocatable ELF serialization |
| `compiler/opt/coff_x86_64_writer.kova:70-140,152-191` | COFF symbols, COMDAT, unwind and checked layout |
| `compiler/opt/coff_x86_64_writer.kova:478-539` | COFF relocation translation |
| `compiler/direct_common/direct_frame.kova:10-42` | Ordered PC-indexed unwind events |
| `compiler/dev_cache/macho_adhoc_codesign.kova:43-91,387-552,803-837` | Mach-O signature geometry, staging and dirty-slot refresh |
| `packages/kova_isa/x/isa/fixup.kova:89-224` | Checked native instruction fixups |

The current ELF writer emits `ET_REL`. The COFF writer emits relocatable objects. Final executable layout, loader metadata and incremental image publication require dedicated platform-specific implementations.

Stage-1 continues to exclude both L3 executable-memory modules.

---

## 5.3 Exact incremental state

```kova
package kova.link.incremental

pub struct ImageIdentity {
    pub content: Digest256,
    pub length: u64,
    pub device: u64,
    pub file_id: u64,
    pub generation: u64,
}

pub struct ImageRegion {
    pub section: AtomSection,
    pub file_offset: u64,
    pub virtual_address: u64,
    pub file_size: u64,
    pub memory_size: u64,
    pub alignment: u32,
    pub protection: u32,
    pub flags: u32,
}

pub struct AtomPlacement {
    pub atom: AtomId,
    pub region: u32,
    pub flags: u32,

    pub file_offset: u64,
    pub virtual_address: u64,
    pub used_bytes: u64,
    pub capacity: u64,
    pub alignment: u32,

    pub content_digest: Digest256,
    pub relocation_digest: Digest256,
    pub symbol_digest: Digest256,
    pub unwind_digest: Digest256,
    pub debug_digest: Digest256,

    pub generation: u64,
}

pub struct FreeRange {
    pub region: u32,
    pub flags: u32,
    pub offset: u64,
    pub length: u64,
}

pub struct SlackAllocator {
    pub regions: FrozenRows[ImageRegion],
    pub free_ranges: FrozenRows[FreeRange],
    pub region_free_offsets: FrozenRows[u32],
    pub reserved_bytes: u64,
    pub available_bytes: u64,
}

pub struct ResolvedSymbol {
    pub symbol: LinkSymbolId,
    pub atom: AtomId,
    pub address: u64,
    pub offset: u64,
    pub size: u64,
    pub binding: AtomBinding,
    pub visibility: AtomVisibility,
    pub abi: Digest256,
    pub flags: u32,
}

pub struct RelocationSite {
    pub source: AtomId,
    pub target: LinkSymbolId,
    pub offset: u32,
    pub kind: AtomRelocKind,
    pub addend: i64,
    pub width: u8,
    pub scale: u8,
    pub flags: u16,
    pub pair_id: u32,
    pub template_word: u64,
}

pub struct ReverseRelocIndex {
    pub targets: FrozenRows[LinkSymbolId],
    pub offsets: FrozenRows[u32],
    pub sites: FrozenRows[RelocationSite],
    pub digest: Digest256,
}

pub struct SigningGeometry {
    pub kind: u8,
    pub page_shift: u8,
    pub hash_type: u8,
    pub hash_size: u8,

    pub flags: u32,
    pub minimum_code_offset: u64,
    pub signature_offset: u64,
    pub signature_length: u64,

    pub superblob_offset: u64,
    pub superblob_length: u64,
    pub code_directory_offset: u64,
    pub code_directory_length: u64,

    pub code_limit: u64,
    pub hash_offset: u64,
    pub code_slots: u32,
    pub special_slots: u32,

    pub has_cms: bool,
    pub has_alternate_directory: bool,
    pub has_scatter: bool,

    pub geometry_digest: Digest256,
}

pub struct IncrementalLinkState {
    pub version: u32,
    pub generation: u64,

    pub target_digest: Digest256,
    pub linker_version: Digest256,
    pub link_options: Digest256,
    pub runtime_digest: Digest256,
    pub sdk_digest: Digest256,
    pub import_digest: Digest256,

    pub image: ImageIdentity,
    pub image_base: u64,
    pub entry_symbol: LinkSymbolId,

    pub graph_keys: FrozenRows[Digest256],
    pub placements: FrozenRows[AtomPlacement],
    pub symbols: FrozenRows[ResolvedSymbol],
    pub allocator: SlackAllocator,
    pub reverse_relocations: ReverseRelocIndex,

    pub signing: SigningGeometry,
    pub metadata_digest: Digest256,
    pub state_digest: Digest256,
}
```

The state is immutable after publication.

A patch creates a private mutable overlay containing placement changes, free-range edits, resolved symbol changes, reverse-index edits and dirty ranges.

```kova
pub struct DirtyRange {
    pub offset: u64,
    pub length: u64,
    pub kind: u32,
}

pub struct PendingPlacement {
    pub old_index: u32,
    pub new_atom: u32,
    pub placement: AtomPlacement,
}

@unique
pub struct PatchTransaction {
    base_generation: u64,
    staging_path: String,
    staging_file_id: u64,

    placements: Vec[PendingPlacement],
    free_ranges: Vec[FreeRange],
    relocation_sites: Vec[RelocationSite],
    dirty_ranges: Vec[DirtyRange],
    dirty_signing_slots: Vec[u32],

    committed: bool,
}
```

The transaction owns its staging resources. Destruction of an uncommitted transaction closes and discards private staging output after all associated operations are quiescent.

---

## 5.4 Persistent state schema `KILS v1`

Persist state independently from executable bytes.

Use the same checked little-endian directory machinery as `KCGS`.

### Header

| Offset | Size | Field |
|---:|---:|---|
| 0 | 4 | ASCII `KILS` |
| 4 | 2 | Version `1` |
| 6 | 2 | Format flags |
| 8 | 4 | Header size `384` |
| 12 | 4 | Section count `10` |
| 16 | 8 | Total length |
| 24 | 8 | State generation |
| 32 | 32 | Target digest |
| 64 | 32 | Linker version |
| 96 | 32 | Link options digest |
| 128 | 32 | Runtime digest |
| 160 | 32 | SDK digest |
| 192 | 32 | Import digest |
| 224 | 32 | Image content identity |
| 256 | 32 | Metadata digest |
| 288 | 32 | Entry symbol ID |
| 320 | 8 | Image length |
| 328 | 8 | Image base |
| 336 | 8 | Directory offset, `384` |
| 344 | 8 | Reserved zero |
| 352 | 32 | Complete state checksum |

Section directory entries use the 32-byte `PlanSection` encoding.

Payload begins at offset `704`.

| ID | Section | Wire stride |
|---:|---|---:|
| 1 | Graph content keys | 32 |
| 2 | Image regions | 56 |
| 3 | Atom placements | 248 |
| 4 | Free ranges | 24 |
| 5 | Resolved symbols | 136 |
| 6 | Reverse targets | 32 |
| 7 | Reverse offsets | 4 |
| 8 | Relocation sites | 104 |
| 9 | Signing geometry | 128 |
| 10 | Region free offsets | 4 |

### Fixed record encodings

Use explicit encoders, with zero-filled reserved space.

**Image region, 56 bytes**

```text
section:u32, protection:u32,
file_offset:u64, virtual_address:u64,
file_size:u64, memory_size:u64,
alignment:u32, flags:u32, reserved:u64
```

**Atom placement, 248 bytes**

```text
atom:D32
region:u32, flags:u32
file_offset:u64, virtual_address:u64
used_bytes:u64, capacity:u64
alignment:u32, reserved:u32
content:D32, relocation:D32, symbol:D32
unwind:D32, debug:D32
generation:u64
```

**Resolved symbol, 136 bytes**

```text
symbol:D32, atom:D32
address:u64, offset:u64, size:u64
binding:u32, visibility:u32
abi:D32, flags:u32, reserved:u32
```

**Relocation site, 104 bytes**

```text
source:D32, target:D32
offset:u32, kind:u32, addend:i64
width:u8, scale:u8, flags:u16, pair_id:u32
template_word:u64, reserved:u64
```

**Signing geometry, 128 bytes**

```text
kind:u8, shift:u8, hash_type:u8, hash_size:u8
flags:u32
minimum_code_offset:u64
signature_offset:u64, signature_length:u64
superblob_offset:u64, superblob_length:u64
code_directory_offset:u64, code_directory_length:u64
code_limit:u64, hash_offset:u64
code_slots:u32, special_slots:u32
geometry_flags:u32, reserved:u32
geometry_digest:D32
```

Device and inode identities are live validation metadata maintained by the local artifact lease layer. They are reacquired when opening persisted state.

The state checksum covers complete canonical bytes with the checksum field zeroed.

---

## 5.5 Cold seed creation

A full LLD executable alone does not establish trustworthy atom placements.

The cold seed must preserve verifiable correspondence between graph atoms and linked byte ranges.

### Seed production

1. Select eligible movable Direct atoms and fixed anchor atoms.
2. Construct carrier object sections with explicit aligned per-atom capacity.
3. Emit deterministic local start/end markers or an equivalent linker-map identity.
4. Prevent unsupported relaxation, folding and coalescing inside mutable regions.
5. Emit complete relocation and unwind metadata for the reserved layout.
6. Link through the normal isolated LLD service.
7. Parse the final executable and linker-provided placement information.
8. Verify symbol addresses, atom extents, relocation results and metadata.
9. Build reverse relocations, available slack and signing geometry.
10. Publish a validated `IncrementalLinkState`.

Functions exposed to unknown external incoming references receive fixed anchor placement or stable trampolines. Only private atoms with complete incoming reference knowledge are movable.

An unprovable placement disables incremental linking for that image.

The linker must not infer base placements by searching for matching machine-code byte sequences.

---

## 5.6 Slack and free-range allocation

### Initial reservation policy

For an eligible movable atom:

```text
alignment =
    max(atom.alignment, platform_minimum)

slack =
    min(4096,
        max(section_minimum_slack,
            ceil(used_bytes / 4)))

capacity =
    align_up(used_bytes + slack, alignment)
```

Initial minimums:

| Section | Minimum alignment | Minimum slack |
|---|---:|---:|
| ARM64 text | 16 | 64 |
| x86_64 text | 16 | 64 |
| Read-only data | 8 | 32 |
| Writable data | 8 | 32 |
| Mutable metadata | 8 | 32 |

Reserve an additional 10% regional free pool where executable layout permits it.

Cap aggregate discretionary slack at 35% of the eligible atom payload plus bounded per-region alignment overhead.

The allocator may reduce individual initial slack to meet the aggregate budget.

### Allocation policy

1. Retain existing placement when `new_size <= capacity`.
2. Expand into a directly adjacent compatible free range if possible.
3. Search free ranges in the same qualified region.
4. Use best fit, then smallest alignment waste, then lowest file offset.
5. Validate both file and virtual alignment.
6. Check all incoming and outgoing relocation ranges before committing a move.
7. Split residual free ranges.
8. Coalesce adjacent free ranges with identical region and protection properties.
9. Release old private ranges only after the complete move plan is established.
10. Return full-link fallback on exhaustion or unsupported movement.

Never overlap regions. Never repurpose non-executable storage as executable memory.

Unused executable space is filled with qualified safe padding. ARM64 text padding uses aligned instruction words. x86_64 text padding uses the target's validated padding encoding.

A placement with an externally observable address remains pinned unless an explicit trampoline contract permits movement.

---

## 5.7 Reverse relocation index

The reverse index is CSR ordered by stable target symbol identity.

```text
targets  = [S0, S1, S2, ...]
offsets  = [0, 3, 5, ...]
sites    = [r0, r1, r2, r3, r4, ...]
```

Incoming references to symbol `i`:

```text
sites[offsets[i] .. offsets[i+1])
```

Required invariants:

- `offsets.len == targets.len + 1`.
- `offsets[0] == 0`.
- Final offset equals site count.
- Offsets are nondecreasing.
- Targets are sorted and unique.
- Each site matches one forward relocation.
- Each paired relocation is complete.
- Each source offset and width lies within its atom.
- Each relocation stores the original instruction or data template.

### Dirty relocation set

```text
dirty_relocations =
    all outgoing relocations of changed atoms
    union
    all outgoing relocations of moved atoms
    union
    all incoming relocations to moved symbols
    union
    all relocations to rebound aliases
    union
    all dependent paired relocations
    union
    all address-sensitive metadata references
```

A movement changes the address `P` of every outgoing PC-relative relocation. Therefore patching only incoming references is insufficient.

Deduplicate by:

```text
(source_atom, source_offset, relocation_kind, pair_id)
```

Rebuild the affected reverse-index buckets from the new graph. Remove obsolete outgoing sites before inserting replacement sites.

---

## 5.8 Mach-O ARM64 signing

The existing signer exposes the required geometry, policy and staging checks.

**Evidence:**

- `compiler/dev_cache/macho_adhoc_codesign.kova:25-41`
- `compiler/dev_cache/macho_adhoc_codesign.kova:289-335`
- `compiler/dev_cache/macho_adhoc_codesign.kova:453-535`
- `compiler/dev_cache/macho_adhoc_codesign.kova:793-837`

### Eligibility

Require:

- `MH_MAGIC_64`.
- ARM64 executable.
- Valid `LC_CODE_SIGNATURE`.
- Exactly one supported primary CodeDirectory.
- Ad-hoc signing.
- No hardened runtime flags.
- No nonempty CMS signature.
- No alternate CodeDirectory.
- No unsupported scatter layout.
- Hash type SHA-256.
- Hash size 32.
- Page shift 12 or 14.
- `code_limit == signature_offset`.
- Valid hash table geometry.
- A fresh staging inode.

An empty supported CMS wrapper remains eligible under the existing parser behavior.

### Dirty signing slots

For an edited nonempty byte range `[off, off+len)`:

```text
page_bytes = 1 << page_shift

first = off >> page_shift
last  = (off + len - 1) >> page_shift
```

Deduplicate the complete union of changed slots using a dense bitmap.

For each dirty slot:

```text
start = slot * page_bytes
end   = min(start + page_bytes, code_limit)

digest = SHA256(image[start .. end])

hash_location =
    code_directory_offset
    + hash_offset
    + slot * 32
```

Write the replacement hash to the staging image.

Dirty accounting includes:

- Machine code.
- Relocation fields.
- Read-only literals.
- Data initializers.
- Trampolines.
- Released-range padding.
- Updated qualified metadata.

Generalize the existing instruction-specific `MachoCodeEdit` interface into validated arbitrary dirty ranges. Retain the existing geometry parser and same-inode protection.

The signing layer must not confuse the OS signing page size with the 4 KiB AArch64 ADRP page.

---

## 5.9 Exact 10-step atomic incremental patch algorithm

### Step 1 — Acquire and validate the base generation

Acquire an exclusive output-publication transaction and pin:

- Current executable identity.
- Current state checksum.
- Graph manifests.
- Object leases where required.
- Target, runtime, SDK and import identities.

Verify that all references belong to the same generation.

Compare the actual executable content through a trusted immutable artifact lease or a validated content identity. A stale filesystem timestamp alone is insufficient.

On mismatch, select a full link.

### Step 2 — Compute the atom diff

Sort old and new atoms by `AtomId`.

Perform a linear merge producing:

```text
unchanged
payload changed
relocation changed
metadata changed
added
removed
ABI changed
```

Classify all public ABI, symbol-binding, import, TLS, coroutine and platform-loader changes.

Any unsupported difference selects a full link before staging writes.

### Step 3 — Build a private placement plan

Use the slack allocator to:

- Retain fitting atoms.
- Extend eligible ranges.
- Relocate necessary private atoms.
- Allocate supported new atoms.
- Release removed atom ranges.
- Preserve pinned and externally visible addresses.

Validate the entire new layout, including alignment and region protection.

The live state remains unchanged.

### Step 4 — Resolve symbols and relocation closure

Construct the new symbol-resolution overlay.

Compute the complete dirty relocation set using both the previous and updated reverse indices.

For every affected relocation:

1. Resolve final `S`, `P`, `A` and any GOT/PLT indirection.
2. Validate the source template.
3. Check widened intermediate arithmetic.
4. Compute the final machine encoding with the L1 fixup layer.
5. Reject unsupported displacement, opcode or alignment.
6. Record the staged patch.

Validate all relocation results before performing irreversible publication.

### Step 5 — Create a fresh staging image

Create a private file in the output filesystem.

Use clone/reflink when qualified, otherwise bounded file copying.

Require:

```text
staging identity != live identity
staging length == validated base length
```

Hard links to the live image are prohibited.

Revalidate the base generation after cloning.

### Step 6 — Apply payload and relocation changes

Write changed payloads, relocated atoms, padding and computed fixups into the staging image.

Use checked bulk writes.

Coalesce adjacent writes by region and bounded page clusters.

Preserve untouched contents.

Record every written byte range, including released storage.

### Step 7 — Rebuild affected metadata

Update all qualified address-dependent metadata:

- Symbol values and sizes.
- Function range metadata.
- Unwind entries.
- Exception handling records.
- Debug line and location data.
- Runtime observation tables.
- Entry-point references.
- Platform-specific base relocation information.

An address-sensitive metadata reference with unknown ownership selects a full link.

The new state must match the complete staged image.

### Step 8 — Refresh platform integrity

For Mach-O:

1. Parse the staging signature geometry.
2. Verify immutable layout fields against the base.
3. Compute the dirty slot bitmap.
4. Rehash all dirty slots.
5. Write updated CodeDirectory hashes.
6. Reparse and verify the affected signature coverage.

For applicable PE images, update qualified image checksum and relocation metadata.

For ELF images, validate segment geometry and loader invariants.

An unsupported signing policy or integrity format requires full-link fallback.

### Step 9 — Independently verify the staged result

Require all of the following:

- Valid executable header and target.
- Valid section and loader ranges.
- No overlapping live atom capacity.
- Complete symbol resolution.
- Forward/reverse relocation agreement.
- Correct independently decoded patched operands.
- Correct entry-point and ABI identity.
- Consistent unwind, debug and retained metadata.
- Verified dirty signing slots.
- Unchanged bytes outside authorized ranges.
- Validated output content identity.
- No cancellation or superseding request.

If verification fails, discard staging and use the full linker.

Do not attempt to repair a failed verification by suppressing the check.

### Step 10 — Atomically publish

1. Compute the final state checksum.
2. Store immutable state under the staged image's content identity.
3. Flush required staging contents and metadata.
4. Confirm the base generation is still current.
5. Atomically replace the executable path.
6. Complete the platform-specific directory durability operation.
7. Publish the new in-memory state generation.
8. Retire the previous generation after its leases drain.

The executable replacement is the commitment point.

A new state is discoverable through the executable content identity. This avoids relying on two independent file renames being jointly atomic.

After interruption:

- Before replacement, the old executable and its state remain authoritative.
- After replacement, the new executable selects its content-addressed state.
- If matching state is unavailable, the next operation performs a full link.
- Unreferenced staged state can be garbage-collected.

Cancellation after the commitment point is reported as a committed result with cancellation of subsequent work.

---

## 5.10 Exact fallback policy

```kova
pub enum IncrementalFallback {
    Disabled,
    UnsupportedPlatform,
    UnsupportedOutput,
    MissingState,
    CorruptState,
    BaseIdentityMismatch,
    TargetChanged,
    CompilerOrLinkerChanged,
    RuntimeChanged,
    SdkChanged,
    LinkOptionsChanged,
    InputOrderChanged,
    ImportSetChanged,
    PublicAbiChanged,
    PublicLayoutChanged,
    VtableChanged,
    ActiveCoroutineLayoutChanged,
    TlsChanged,
    UnsupportedExternalInput,
    UnsupportedRelocation,
    UnresolvedSymbol,
    UnknownIncomingReference,
    RelocationOverflow,
    InvalidRelocationPair,
    PinnedAtomGrowth,
    NoCompatibleFreeRange,
    UnsupportedUnwindChange,
    UnsupportedDebugChange,
    UnsupportedLoaderChange,
    UnsupportedSigning,
    SigningGeometryChanged,
    SameInode,
    StagingFailure,
    PostVerificationMismatch,
    PublicationConflict,
}
```

### Fallback mechanism

```text
incremental request
    → eligibility or patch failure
    → discard unpublished transaction
    → recover object bytes from validated graph CAS if necessary
    → create a fresh full-link staging destination
    → invoke isolated full linker
    → validate final output
    → atomically publish
    → optionally create new incremental seed
```

Only one incremental attempt is allowed per link request.

Repeated incremental failures cannot recursively trigger another incremental attempt.

A malformed or invalid PIR, proof receipt, ABI contract or graph requires trusted recomputation or a compiler diagnostic. Such artifacts must never be submitted directly to LLD as a recovery strategy.

User cancellation and exhausted request budgets terminate work without starting an unauthorized retry.

---

## 5.11 Platform rollout gates

### Gate A — macOS ARM64

Initial qualified profile:

- Mach-O 64-bit ARM64.
- Direct Debug executable.
- Stable runtime dylib configuration.
- Stable loader commands and external import geometry.
- Qualified ad-hoc CodeDirectory.
- Fixed entry and external anchors.
- ARM64 direct branch and page relocations.
- Certified compact unwind and debug coverage.

Required evidence:

- Correct 4 KiB and 16 KiB signing geometries.
- Same-inode prevention.
- Correct branch-range failures.
- Correct page-crossing updates.
- No stale relocated or signed bytes.
- No execution failures across 1,000 alternating edits.
- Warm link p50 ≤10 ms on the reference eligible workload.

### Gate B — ELF64

Roll out separately for Linux x86_64 and AArch64.

Add:

- Program header parsing.
- `PT_LOAD` permission and alignment validation.
- PIE and image-base rules.
- GOT and PLT ownership.
- Dynamic relocation coverage.
- `.eh_frame` consistency.
- Symbol and initialization table invariants.

Initially require invariant dynamic-loader geometry.

Dynamic symbol table growth, changed shared-library dependencies, unsupported TLS and loader-relocation requirements trigger full linking.

### Gate C — COFF/PE

Initial scope is x86_64 Windows.

Add:

- PE optional-header parsing.
- RVA/file-offset translation.
- Import address table ownership.
- Base relocation block handling.
- `.pdata` ordering.
- `.xdata` regeneration.
- COMDAT and weak-external selection.
- Win64 shadow-space, `__chkstk` and SEH consistency.
- Platform-qualified executable replacement.

Signed or protected images outside the qualified development-signing model require the full platform link path.

Each platform is independently enabled. Qualification of one platform cannot silently enable another.

---

# 6. Backend and linker verification suite

All tests in this section are required implementation deliverables. They were not executed during this read-only design task.

## 6.1 Verification layers

| Layer | Test family | Required oracle |
|---|---|---|
| V1 | PIR ownership | Worker scratch reclamation after publication |
| V2 | Mid-end correctness | Checked execution and structural verification |
| V3 | CBPIR equivalence | Canonical logical PIR and semantic equivalence |
| V4 | Plan correctness | Independent full reachability and ABI scanner |
| V5 | Backend correctness | Direct versus LLVM |
| V6 | Object graph correctness | Object and graph relocation agreement |
| V7 | Worker correctness | One-shot versus persistent LLD |
| V8 | Disk patch correctness | Clean LLD executable behavior |
| V9 | Bootstrap correctness | Stage-2/3 fixed point and closed ISA boundary |
| V10 | Performance | Actual counters, latency distributions and process-tree RSS |

---

## 6.2 `DefPir` ownership and pass tests

### Required tests

| Test | Expected result |
|---|---|
| `pir_freeze_reset_worker` | Frozen rows remain valid after scratch reset |
| `pir_freeze_reject_foreign_backing` | Publication fails |
| `pir_freeze_release_order` | Dependencies retained until last lease |
| `pir_cancel_before_freeze` | No partial query publication |
| `pir_cancel_after_freeze` | Unpublished owner reclaimed |
| `pir_invalid_phase_order` | Executor rejects illegal transition |
| `pir_pass_invalidation` | Invalidated facts cannot be consumed |
| `pir_no_wire_local_direct` | Zero mandatory CBPIR encode/decode |
| `pir_cleanup_without_wire` | Cleanup verification operates on typed records |
| `pir_origin_after_clone` | Stable operation provenance remains reconstructible |

### Coroutine tests

Exercise:

- Zero suspension.
- One and multiple suspension states.
- Recursive suspension SCCs.
- Removal of a suspension edge.
- Runtime suspension primitives.
- Direct and dynamic dispatch.
- Stackless closure invocation.
- Mutable arguments held across suspension.
- Deferred cleanup.
- Cancellation during child activation.
- Destruction before first resume.
- Embedded child success and rejection.
- Alignment larger than 16.
- Cleanup sites numbering `0, 1, 63, 64, 65, 127, 128, 129`.

Mutation tests must independently corrupt:

- One `FrameLayout` offset.
- One physical mapping.
- One continuation target.
- One cleanup word.
- One cleanup mask.
- One child-storage size.
- One emitted helper digest.
- One output pointer contract.

Each corruption must produce a verification failure.

### Proof authority tests

| Mutation | Expected behavior |
|---|---|
| Changed dominating guard | Local range proof rejected |
| Hidden aliasing store | Bounds check retained |
| Changed signedness | PCO rejected |
| Changed bit width | PCO rejected |
| Bounded solver result | No exact PCO authority |
| Changed provider implementation | Manager specialization rejected |
| Revoked manager provider | Conservative route |
| Changed cleanup path | Manager authorization rejected |
| Imported report claiming authority | Rejected |
| Stale optimized object with revoked authority | Object reuse rejected |
| Checked-only compilation | No unauthorized elision |

---

## 6.3 Schema-generator qualification

### Differential procedure

For every fixture:

1. Copy the three pinned input artifacts into isolated test output paths.
2. Run the original Python generator on one set.
3. Run the Kova generator on a second set.
4. Compare the complete files byte-for-byte.
5. Compare fingerprint strings and truncated 64-bit fingerprints.
6. Run `--check` against unchanged files.
7. Introduce one-byte drift into each generated region independently.
8. Require nonzero exit status without rewriting.
9. Confirm unchanged text outside generated markers.
10. Repeat with locale and platform newline variations.

Required fixture families:

- Every scalar width.
- Fixed-size byte arrays.
- Type-layout records.
- Private Kova constants.
- Target-specific flags.
- Flag aliases.
- Derived masks.
- Decimal versus hex fields.
- Unicode comments.
- Invalid alignments.
- Duplicate record members.
- Invalid enum counts.
- Noncontiguous opcodes.
- Missing and reversed markers.

Promotion criterion:

```text
three complete artifacts byte-identical
fingerprint exact
negative fixtures rejected
offline bootstrap successful
Stage-2 == Stage-3
```

---

## 6.4 CBPIR versus `DefPir` parity

For each accepted fixture:

```text
A = HIR → DefPir

B = HIR → DefPir → CBPIR → validated DefPir
```

Compare:

- Canonical declaration identities.
- Function bodies.
- CFG and PHI edges.
- Operand references.
- Globals and vtables.
- Constants.
- ABI descriptors.
- Type layouts.
- Cleanup obligations.
- Coroutine helper graph.
- Code digest.
- Debug digest where representable.
- Emitted object semantics.

Proof-authority and origin metadata that v1 cannot represent must be carried in independently authenticated sidecars or reconstructed conservatively.

A wire round trip cannot recreate live proof authority.

### Fuzz boundaries

Exercise:

- `ID_NONE`.
- Maximum valid index.
- Invalid operand-list length.
- Truncated tagged binding.
- Invalid scope reference.
- Malformed type-layout footer.
- Invalid shared-mono encoding.
- Corrupt cleanup handle.
- Integer-overflowing section size.
- Invalid checksum.
- Unknown opcode and flags.

---

## 6.5 Summary reachability differential

Maintain an independent whole-program reference scanner using the existing implementation plus the explicit v2 pinned-root correction.

The reference scanner is test-only after migration.

For each generated program:

```text
reference_live = full_instruction_graph(program)
summary_live = summary_graph(program)

assert stable_keys(reference_live) == stable_keys(summary_live)

assert reference_abi == summary_abi
assert reference_owners == summary_owners
assert reference_shards == summary_shards
```

Differences resulting from intentional conservative retention must be classified explicitly. No required definition may be absent from the summary result.

### Mandatory 19-mutation matrix

| # | Mutation | Required observation |
|---:|---|---|
| 1 | Leaf function constant change | Only affected code identity changes |
| 2 | Direct call insertion | New target retained |
| 3 | Direct call deletion | Dead target removed |
| 4 | Remove final external edge into cycle | Entire disconnected SCC removed |
| 5 | Insert edge into dead cycle | Entire reachable SCC restored |
| 6 | Symbolic target rebinding | New provider selected |
| 7 | Introduce stronger definition | Weak owner replaced |
| 8 | Remove shared mono owner | Deterministic owner reassignment |
| 9 | Change generic template body | Affected instances invalidated |
| 10 | Change ABI-sensitive root layout | All ABI-dependent consumers invalidated |
| 11 | Add or remove export | Root set updated |
| 12 | Add pinned-only function | Function retained |
| 13 | Change test selection | Correct test roots retained |
| 14 | Add observation descriptor | Descriptor and dependencies retained |
| 15 | Change vtable slot target | Old/new method reachability updated |
| 16 | Add or replace TLS destructor | Destructor retained |
| 17 | Add closure/address-taken target | Indirect target set updated |
| 18 | Change spawn or coroutine helper family | Correct init/resume/destroy closure |
| 19 | Revoke consumed proof authority | Optimized object reuse rejected |

For every mutation, compare incremental and clean builds.

Additional randomized testing:

- At least 10,000 graph mutations.
- Graphs containing self-loops and multi-package cycles.
- Random root removals.
- Random symbolic-resolution changes.
- Random mixtures of added and deleted edges.
- Repeated reconstruction from serialized summaries.

The incremental graph result must equal a freshly computed closure after every mutation.

---

## 6.6 Direct versus LLVM differential

### Target matrix

| Target | ABI | Object format |
|---|---|---|
| macOS ARM64 | Darwin AAPCS64 | Mach-O |
| Linux AArch64 | Linux AAPCS64 | ELF64 |
| Linux x86_64 | SysV AMD64 | ELF64 |
| Windows x86_64 | Win64 | COFF |
| Wasm32 | Qualified Wasm ABI | Wasm |

Build each eligible fixture through:

```text
DirectStrict + DefPir
DirectStrict + CBPIR adapter
LLVM -O0
LLVM optimized reference
```

Compare defined program behavior:

- Process exit status.
- Standard output and error.
- Deterministic observable results.
- Checked arithmetic failures.
- Panic and bounds behavior.
- Explicit cleanup order.
- Coroutine cancellation and destruction.
- ABI-sensitive data passed through C interoperability.
- Unwind behavior.
- Debug source locations.
- Exported symbol contracts.

Do not require LLVM and Direct object bytes to be identical.

### Mandatory ABI fixtures

- Zero-sized values.
- Signed and unsigned scalar extension.
- Mutable receivers.
- `scoped_mut`.
- Borrowed large parameters.
- Aggregate sizes `1, 2, 4, 8, 9, 15, 16, 17, 63, 64, 65`.
- Nested aggregates and enums.
- Packed and explicitly aligned fields.
- Homogeneous floating-point aggregates.
- Indirect return.
- Compact results.
- Function pointers and closure environments.
- Dynamic vtable calls.
- C callbacks.
- Cross-shard calls.
- Win64 shadow space.
- Win64 4 KiB stack-probe boundary.
- x86_64 PHI cycles.
- ARM64 promoted FP and GP register combinations.
- Calls spanning register spills.
- Stackless result pointers.

The existing ABI-policy anchors are `compiler/pir/abi_table.kova:61-83` and `compiler/pir/abi_consistency_gate.kova:332-405`.

---

## 6.7 `AtomGraph` and relocation verification

### Graph reconstruction

For each native CGU:

```text
ObjUnit
    → AtomGraph
    → native object

ObjUnit
    → existing object writer reference
```

Compare normalized:

- Section contents.
- Symbol binding and visibility.
- Alias grouping.
- Relocation kinds.
- Relocation targets.
- Addends.
- Function ranges.
- DWARF register mappings.
- Frame events.
- Unwind metadata.
- COMDAT membership.

### Boundary tests

| Fixup | Accepted boundaries | Rejected cases |
|---|---|---|
| AArch64 B26 | `-134217728`, `134217724` | Misalignment or exceeded range |
| AArch64 ADRP | `-1048576..1048575` pages | Page overflow |
| AArch64 PageOff12 | Valid scale 0–4 | Misaligned operand or unknown opcode |
| x64 REL32 | Signed 32-bit displacement | Overflow |
| ABS64 | Valid unsigned address | Negative or overflowing result |
| COFF ADDR32NB | Valid 32-bit RVA | Image-base mismatch or overflow |
| Mach-O ADDEND | Signed 24-bit | Overflow |

Also test:

- Relocation at exact last valid field offset.
- Relocation crossing atom boundary.
- Duplicate relocation.
- Missing page-relocation partner.
- Wrong branch instruction class.
- Moved symbol with unchanged caller.
- Moved caller with unchanged callee.
- Simultaneous source and target movement.
- Nonzero symbol-relative offset.
- Weak-to-strong rebinding.

All destinations must produce equivalent resolved machine behavior for their supported relocation cases.

---

## 6.8 Isolated LLD worker verification

### Functional equivalence

For each supported linker fixture, compare:

```text
one-shot isolated link
persistent worker link
persistent worker after recycling
```

Verify executable behavior and normalized link metadata.

Include:

- Static archives.
- Duplicate symbols.
- Undefined symbols.
- Response files.
- Invalid output-selection arguments.
- Runtime dylib ABI metadata.
- Object ordering.
- Mach-O stack-size correction.
- ELF CRT handling.
- Windows PE freshness validation.
- Wasm standalone and layered links.

### Reentry stress

Run:

```text
10,000 sequential valid links
1,000 alternating valid/invalid links
1,000 alternating driver configurations
1,000 worker recycle cycles
```

Inject:

- Worker signal termination.
- Process exit before response.
- EOF after partial frame header.
- Truncated payload.
- Oversized payload.
- Incorrect request ID.
- Incorrect generation.
- Incorrect bridge identity.
- `canRunAgain == false`.
- Hung driver.
- Soft RSS exhaustion.
- Hard RSS exhaustion.
- Diagnostic overflow.
- Output creation failure.
- Stale file at staging destination.

Required outcomes:

```text
compiler_process_crashes       == 0
daemon_process_crashes         == 0
published_partial_outputs      == 0
accepted_stale_responses       == 0
worker_reuse_after_terminal    == 0
orphan_worker_processes        == 0
unreclaimed_request_leases     == 0
```

Every fatal worker condition must demonstrate confirmed process termination before storage reuse.

---

## 6.9 Incremental linker versus LLD executable parity

For every supported edit sequence:

```text
A = clean full build through LLD
B = previous qualified seed + incremental patch

compare executable semantics(A, B)
compare normalized loader and ABI state(A, B)
verify independent relocation correctness(B)
verify platform integrity(B)
```

A and B may differ in address placement, padding and build metadata.

Compare:

- Exported symbol contracts.
- Dynamic dependencies.
- Entry-point behavior.
- Runtime ABI fingerprint.
- Global initializers.
- Function-pointer identity semantics.
- Vtable dispatch.
- Branch and data relocation targets.
- Panic and return behavior.
- Unwind information.
- Observation metadata.
- Platform signature validity.

### Edit matrix

| Edit | Expected path |
|---|---|
| Immediate-value change | Incremental |
| Same-size branch change | Incremental |
| Body growth inside slack | Incremental |
| Body shrink | Incremental |
| Supported private movement | Incremental |
| Literal change in reserved range | Incremental |
| Compatible internal call insertion | Incremental |
| Incompatible movement range | LLD |
| Public calling-convention change | LLD |
| Import table growth | LLD |
| Unqualified runtime change | LLD |
| TLS mutation | LLD |
| Missing reverse relocation | LLD |
| Corrupt state checksum | LLD |
| Signing geometry change | LLD |
| Hardened image | Full qualified platform link |
| Same-inode staging | Reject stage and full link |
| Unsupported unwind mutation | LLD |
| Metadata verification mismatch | LLD |
| Stale base generation | Replan or full link |

### Atomicity fault injection

Terminate or interrupt patch execution at:

1. Base acquisition.
2. Diff completion.
3. Placement completion.
4. Relocation planning.
5. Staging creation.
6. Payload write.
7. Metadata write.
8. Partial signing.
9. Staged verification.
10. State persistence.
11. Immediately before replacement.
12. Immediately after replacement.

After each interruption, restart the compiler and require exactly one coherent executable generation.

The recovery process must never consume a mismatched state and image pair.

### Long-running qualification

```text
1,000 alternating edits
    steady-state process-tree growth ≤32 MiB

10,000 cancellation cycles
    leaked artifact leases == 0
    leaked staging handles == 0

all unsupported edit classes
    correct full-link routing == 100%

all accepted incremental patches
    clean-link behavioral parity == 100%
```

---

# 7. Performance budgets and acceptance criteria

## 7.1 Direct Native CGU budget

The baseline blueprint reports approximately 7.5 ms per Direct CGU and approximately 21 ms per LLVM `-O0` CGU on its B10 reference workload.

**Evidence:** `docs/architecture/compiler-v2-query-mem-blueprint.md:14-17`.

Proposed warm Direct CGU engineering budget:

| Subphase | Target |
|---|---:|
| Acquire frozen PIR and ABI views | 0.10 ms |
| Fused analysis and reference collection | 0.35 ms |
| Promotion and frame planning | 0.25 ms |
| Instruction selection and emission | 1.05 ms |
| Graph conversion and fixups | 0.30 ms |
| Object serialization when requested | 0.40 ms |
| Validation and publication | 0.25 ms |
| **Total** | **2.70 ms** |

These allocations are targets for the reference CGU distribution. Large functions receive separate instruction-normalized measurements.

Required mechanism counters:

```text
direct_wire_decodes_per_local_function == 0
direct_primary_analysis_scans          == 1
direct_instruction_redecodes           == 0
direct_linear_shard_membership_scans   == 0
direct_string_copy_bytes_for_lookup    == 0
direct_regalloc_state_allocations      == 0
word_emission_byte_pushes              == 0
ignored_emission_errors                == 0
```

## 7.2 Warm incremental disk-link budget

| Subphase | Target |
|---|---:|
| Base-state acquisition and identity | 0.40 ms |
| Atom diff and eligibility | 0.45 ms |
| Placement and relocation closure | 0.65 ms |
| Fresh staging image | 1.50 ms |
| Payload and relocation writes | 1.20 ms |
| Metadata updates | 0.70 ms |
| Dirty-slot signature refresh | 1.30 ms |
| Independent verification | 1.30 ms |
| Publication and state commit | 1.20 ms |
| **Total** | **8.70 ms** |

The remaining 1.30 ms provides execution variance headroom.

The ≤10 ms gate applies to qualified warm edits on the reference environment. A full file-copy fallback, large metadata rewrite or extensive dirty-page set may exceed this budget and must be reported separately.

## 7.3 Benchmark methodology

Measure:

- P50, P90, P95 and P99.
- Cold versus warm process.
- Warm daemon.
- Warm object CAS.
- Cross-worktree restore.
- Leaf edit.
- ABI-sensitive root edit.
- Full rebuild.
- Eligible incremental edit.
- Unsupported edit routed to LLD.

Use identical source revisions, toolchain revisions, CPU targets, optimization levels and runtime configuration across comparisons.

Collect process-tree RSS including workers.

Preserve the blueprint's overall gates.

| Workload | Required target |
|---|---:|
| B10 20-package leaf edit, Core | ≤90–120 ms |
| B10 20-package second worktree, Core | ≤30–55 ms |
| B10 20-package cold, Core | ≤230–320 ms |
| B10 500-package leaf edit, Core | ≤400 ms |
| B10 500-package daemon leaf edit, Full | ≤150 ms |
| B10 500-package daemon no-op, Full | ≤25 ms |
| Direct CGU median | 2–3 ms |
| Warm eligible incremental link | ≤10 ms |

**Evidence:** `docs/architecture/compiler-v2-query-mem-blueprint.md:104-108`.

---

# 8. Implementation sequence and deletion plan

The implementation uses breaking internal contracts from the first integration point. Temporary differential oracles remain available exclusively for qualification.

## 8.1 Reviewable checkpoints

| ID | Implementation unit | Required completion gate |
|---|---|---|
| 05.01 | Introduce checked bulk binary writer | LE and bounds differential suite |
| 05.02 | Replace CBPIR and native word-emission helpers | Byte parity and zero word-byte pushes |
| 05.03 | Introduce frozen PIR tables and function ownership | Scratch reset and lifetime tests |
| 05.04 | Introduce pass contracts and initial verification | Phase and invalidation tests |
| 05.05 | Separate PCO and local range authority | Proof mutation suite |
| 05.06 | Extract six coroutine products | Coroutine certificate differential |
| 05.07 | Implement optional CBPIR encoder/import adapter | Wire and typed PIR parity |
| 05.08 | Implement Kova schema generator | Exact three-file parity |
| 05.09 | Implement `KCGS` summary codec | Corruption and deterministic encoding tests |
| 05.10 | Implement summary extraction and ABI records | Full-scanner differential |
| 05.11 | Implement cyclic incremental reachability | Randomized graph equivalence |
| 05.12 | Implement deterministic ownership, shards and `CguKey` | All-hit zero-PIR path |
| 05.13 | Implement validated backend input and capability selection | Strict fallback matrix |
| 05.14 | Introduce `AtomGraph` and object adapters | Normalized object parity |
| 05.15 | Fuse ARM64 analysis and fixed allocator state | Direct/LLVM and scan counters |
| 05.16 | Fuse x64 analysis and fixed allocator state | SysV/Win64 parity |
| 05.17 | Move Wasm32 to sibling backend contract | Wasm differential |
| 05.18 | Replace all link-only `LilCgu` dependencies | Zero link machine creation |
| 05.19 | Split C++ bridge libraries and loaders | Dependency closure and bootstrap |
| 05.20 | Introduce framed isolated LLD service | One-shot equivalence |
| 05.21 | Enable persistent LLD and worker recycling | Crash/reentry stress |
| 05.22 | Introduce incremental state and placement allocator | Layout and reverse-index verification |
| 05.23 | Implement Mach-O seed and staged patch | Signing, parity and interruption suite |
| 05.24 | Qualify ELF64 incremental linking | ELF loader and relocation suite |
| 05.25 | Qualify PE incremental linking | PE, unwind and publication suite |
| 05.26 | Delete compatibility paths and redundant scanners | Complete regression and bootstrap gates |

Each unit is independently reviewable and suitable for its own implementation commit.

## 8.2 Permanent deletion targets

After the corresponding qualification gate:

- Delete the mandatory `TypedHir → serialized CBPIR → Direct` path.
- Delete cleanup verification through serialized structured PIR.
- Delete serialized-PIR ownership detachment.
- Delete whole-program instruction scanning from normal cache-hit planning.
- Delete pre-cache CBPIR ABI instruction scans.
- Delete whole-blob shard identity as the normal v2 action key.
- Delete Direct cursor rescans for capability, SSA mapping and promotion analysis.
- Delete linear shard-membership searches.
- Delete handle-backed scalar register allocator state.
- Delete byte-at-a-time word writing and unchecked emission failures.
- Delete link-only `lil_cgu_open` calls.
- Delete native linker interfaces accepting `LilCgu`.
- Delete the combined LLVM/LLD production bridge.
- Delete the per-link `link-bridge-v1` request-file protocol.
- Delete duplicate native relocation implementations after graph parity.
- Delete the Python schema generator after deterministic Kova generator promotion.

Preserve explicit CBPIR import/export functionality, qualified LLVM optimization, isolated one-shot linking and independent test oracles.

## 8.3 Final release blockers

The following conditions block promotion regardless of apparent speedup:

```text
published_worker_scratch_references    != 0
mandatory_local_direct_cbpir_encodes   != 0
mandatory_local_direct_cbpir_decodes   != 0
all_hit_reachability_instruction_visits != 0
all_hit_abi_instruction_visits          != 0
direct_only_llvm_target_machines       != 0
link_created_llvm_target_machines      != 0
ignored_word_emission_errors           != 0
unsupported_edit_fallback_failures     != 0
incremental_semantic_mismatches        != 0
invalid_proof_elisions                 != 0
published_partial_executables          != 0
stage1_isa_allowlist_file_count        != 7
```

Additionally require:

- Offline bootstrap.
- Qualified previous-compiler feature probes.
- Stage-2/3 fixed-point parity.
- Complete 19-mutation incremental equivalence.
- Successful backend and linker differential suites.
- Explicit platform qualification before incremental-link default enablement.
- Process-tree memory and latency measurements meeting the applicable release gates.

---

# 9. Final architectural disposition

SDD-05 establishes two primary immutable products:

```text
DefPir
    authoritative function-level executable IR

AtomGraph
    authoritative native machine-code and relocation graph
```

And two independently consumable persisted planning products:

```text
CguPlanSummary
    authoritative pre-codegen planning information

IncrementalLinkState
    validated executable placement and patch state
```

The three expensive optional boundaries are invoked only when demanded:

```text
CBPIR serialization  → explicit interchange or LLVM consumer
LLVM TargetMachine   → selected LLVM code generation
LLD invocation       → full linking or incremental fallback
```

The resulting qualified local development path is:

```text
semantic delta
    → immutable DefPir delta
    → summary delta
    → CGU CAS probe
    → missing Direct AtomGraphs
    → staged incremental disk patch
    → atomic executable publication
```

This is the intended breaking upgrade. The architecture removes mandatory wire round trips, repeated instruction decoding and linker-side LLVM machine creation while preserving independent correctness checks and a complete full-link recovery path.