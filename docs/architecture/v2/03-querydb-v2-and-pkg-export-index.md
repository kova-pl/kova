# SDD-03 — Kova Compiler v2
## QueryDb v2 Fine-Grained Hybrid Query Engine & PkgExportIndex (KQEX v2)

| Document property | Value |
|---|---|
| Status | Detailed design proposed for implementation |
| Repository revision | `30b0659ada4e5d5712a3aa9e89b92d16df6f14cb` |
| Architecture baseline | Compiler v2 Part 1 and Part 2 blueprints |
| Compatibility policy | Breaking replacement, no legacy readers or dual execution paths |
| Primary implementation language | Kova |
| Persistent export format | `KQX2`, schema 2, proposed semantic epoch 34 |
| Integrity algorithm | BLAKE3-256 |
| Scope | Query engine, semantic dependency tracking, binary exports, scheduling, persistence, correctness qualification |

**Inspection boundary.** This specification was prepared against the pinned checkout through read-only source inspection. No repository files were changed, and no builds or tests were executed. The proposed types, wire assignments, algorithms, and mutation fixtures are normative design decisions for implementation. They have not been compiler-validated.

The blueprints establish the architecture and require a 19-mutation parity suite, but do not enumerate those mutations. Section 10 defines that suite explicitly. The B10 oracle extends the actual checked-in benchmark generator.

---

# 1. Architectural decision

## 1.1 Replace the unit of incremental execution

`QueryDb v2` shall use five distinct units of work.

| Unit | Responsibility | Persistent identity |
|---|---|---|
| File | Source acquisition, parsing, declaration outline | `StableFileKey` |
| Package | Declaration publication, namespace and coherence indexing | `StablePkgKey` |
| Definition | Signature, body resolution, type checking, borrow analysis, facts, PIR | `StableDefKey` |
| SCC | Recursive effects, recursive layout and recursive semantic summaries | Canonical member-set identity |
| CGU and graph | Reachability, specialization ownership, object generation, linking | `CguKey`, `GraphKey` |

A definition query remains independently verifiable even when 32 definition providers execute in one native worker batch.

The following operations remain ordinary local algorithms inside providers.

- Token scanning and parser cursor advancement.
- Unification and inference-variable substitution.
- CFG construction and local dataflow.
- Individual loan and place checks.
- Effect worklist iteration inside one SCC.
- Instruction selection, register allocation and encoding.

These boundaries implement the direction in `docs/architecture/compiler-v2-query-mem-blueprint.md:19-21,49-51,76-92` and `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:97-107,155-159`.

## 1.2 Mandatory deletion inventory

The following paths must disappear from the production compiler.

| Existing implementation | Source anchor | Required replacement |
|---|---|---|
| Coarse integer query kinds and state flags | `compiler/kova_query_model.kova:20-33` | Exhaustive `QueryKey` and `QueryEntry` ADTs |
| Single `u64` dependency digest | `compiler/kova_query_model.kova:229-262` | Ordered typed edges and independent projection stamps |
| Package-owned HIR and export result tables | `compiler/kova_query_graph.kova:290-308` | Sparse query entries with independently owned payloads |
| Qualified body-text hashes driving apparent incremental execution | `compiler/kova_query_scan.kova:195-257` | Parsed per-definition inputs with stable identities |
| Whole-package HIR digest based partly on table lengths | `compiler/kova_query_model.kova:876-895` | Canonical semantic result digests |
| `query_clone_pkg_exports` | `compiler/kova_query_model.kova:897-903` | Immutable export leases |
| `PkgExports.merge_from` | `compiler/kova_hir_pool.kova:2635-2722` and remaining method body | Delete the method and its callers |
| Serial transitive export merging | `compiler/kova_query_graph.kova:1365-1395,1704-1714,1884-1892` | Indexed dependency views |
| Package-sized template lookup arrays | `compiler/kova_query_dag.kova:1190-1215,1300-1312` | Sparse `(package, definition)` lookups |
| Eager parallel export assembly | `compiler/kova_query_dag.kova:1281-1336` | Per-element lazy resolution |
| Template discovery and whole-package lowering retries | `compiler/kova_query_dag.kova:855-1053,1190-1236` | Direct `GenericTemplate` demands |
| Serialization used solely for lifetime detachment | `compiler/kova_query_dag.kova:1395-1426` | Freeze-on-publication |
| Post-hoc `rechecked_fns` calculation | `compiler/kova_query_dag.kova:1153-1167` | Counter at actual body type-check entry |
| Eager hydration of imported types, traits, impls and functions | `compiler/kova_hir_resolve_exports.kova:3260-3284,3488-3492,3612-3676,3794-3896` | Typed lazy records |
| KQEX v15 sidecar encoder and decoder | `compiler/kova_query_cache.kova:18-32,201-404,408-516` | KQX2 only |
| JSON `.bmeta` source reconstruction | `compiler/kova_query_graph.kova:47-56` | Binary package input |
| Declaration text parsing and JSON binding reconstruction | `compiler/kova_query_scan.kova:3253-3326` | Manifest-bound KQX2 reader |
| JSON callable fact production and import | `compiler/kova_hir_bmeta.kova:173-222,274-331` | Binary semantic records |
| Legacy fact-wire value reconstruction | `compiler/hir_facts/fact_wire.kova:707-835,982-1059,1140-1222,1310-1346` | Typed bounded decoders |

Retain the semantic rules implemented by `hir_facts`. Replace their persistence and provider integration.

`TypedHir` may survive as a local implementation resource during individual provider execution. It must have no package-count-sized result table, no transitive imported HIR population and no role as the persistent semantic interface.

## 1.3 Module ownership

Follow the dependency inversion specified in `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:54-72`.

| Proposed module | Layer | Responsibility |
|---|---|---|
| `query/api.kova` | L0 | IDs, keys, projections, outcomes |
| `query/identity.kova` | L0 | Canonical identity contracts |
| `query/runtime.kova` | L2 | Entry state machine, demand, verification |
| `query/deps.kova` | L2 | Ordered dependency logs and reverse indexes |
| `query/scheduler.kova` | L2 | Coordinator, batches, waits and cancellation |
| `query/persist.kova` | L2 | Persistent metadata and artifact validation |
| `exports/schema.kova` | L3 | Export model and wire constants |
| `exports/cursor.kova` | L3 | Checked binary kernels |
| `exports/reader.kova` | L3 | Immutable indexed views |
| `exports/writer.kova` | L3 | Canonical binary publication |
| `sema/providers.kova` | L4 | Definition-level semantic providers |
| `sema/effects/scc.kova` | L4 | Effect graph and fixed points |
| `sema/borrow/publication.kova` | L4 | Borrow and cleanup projections |
| `sema/coherence/index.kova` | L4 | Coherence buckets and method resolution |
| `sema/mono/instances.kova` | L4 | Instance identity and substitution |
| `pir/providers.kova` | L5 | PIR, proof consumption and summaries |
| `codegen/providers.kova` | L6–L8 | CGU planning, object and link providers |
| `host/query_registration.kova` | L9 | Exhaustive provider registration |

The runtime has no imports of HIR, PIR, Z3, LLVM or native backends. The composition root installs a provider implementation for every non-input `QueryKey` variant.

---

# 2. QueryDb v2 core data model

## 2.1 Identity types

The existing compiler uses session-local `u32` IDs in `compiler/kova_hir_pool.kova:29-36`. Preserve their compactness.

A persisted identity must never contain one of those session-local integers.

The following are proposed Kova declarations. Named structs represent the requested `Revision(u64)` and `QueryTicket(Revision, u64)` product types.

```kova
pub type FileId = u32
pub type PkgId = u32
pub type DefId = u32
pub type SymId = u32
pub type TypeId = u32
pub type ScopeId = u32
pub type SccId = u32
pub type LookupId = u32
pub type InstanceId = u32
pub type CtInvocationId = u32
pub type CtReadId = u32
pub type ObligationId = u32
pub type CguId = u32

pub type EntryId = u32
pub type DepLogId = u64
pub type DiagBatchId = u64
pub type PayloadId = u64
pub type ArtifactId = u64
pub type RequestId = u64
pub type PinId = u64

pub type Digest = [32]u8

pub struct Revision {
    pub value: u64,
}

pub struct QueryTicket {
    pub revision: Revision,
    pub serial: u64,
}

pub struct StableFileKey {
    pub digest: Digest,
}

pub struct StablePkgKey {
    pub digest: Digest,
}

pub struct StableDefKey {
    pub digest: Digest,
}

pub struct GraphKey {
    pub digest: Digest,
}

pub struct CguKey {
    pub digest: Digest,
}

pub struct InstanceKey {
    pub definition: StableDefKey,
    pub type_args: Digest,
    pub comptime_args: Digest,
    pub effect_args: Digest,
    pub impl_evidence: Digest,
    pub target_abi: Digest,
}
```

`Revision.value` starts at 1. Zero is reserved for unverified metadata.

`QueryTicket.serial` is a process-wide monotonically increasing counter. It never resets when a revision changes. Overflow requires draining the query runtime and creating a fresh database generation.

### Durable key construction

Section 4 defines the canonical hash function `H`.

```text
StableFileKey =
    H("file",
      workspace_identity,
      package_source_identity,
      normalized_logical_path)

StablePkgKey =
    H("package",
      manifest_package_id,
      declared_namespace,
      source_origin,
      resolved_version,
      logical_package_disambiguator,
      enabled_semantic_features)

StableDefKey =
    H("definition",
      StablePkgKey,
      lexical_owner_chain,
      declaration_kind,
      canonical_declared_name,
      declaration_disambiguator)

GraphKey =
    H("graph",
      workspace_identity,
      sorted_root_package_keys,
      command_kind,
      target_family,
      output_kind,
      test_selection)

CguKey =
    H("cgu",
      StablePkgKey,
      partition_algorithm_version,
      stable_partition_identity)
```

Rules for `declaration_disambiguator` are exact.

1. Ordinary unique top-level declarations use zero.
2. Methods include their canonical receiver declaration and trait identity.
3. Impl declarations include the canonical impl head and generic binder shape.
4. Explicitly overloaded declarations include the language-level overload discriminator.
5. Generated declarations include the generating definition key, expansion identity and deterministic expansion ordinal.
6. Local anonymous definitions use their enclosing definition key and structural child path.
7. Ambiguous duplicate definitions produce diagnostics. File traversal order cannot disambiguate them.

Stable package keys exclude body hashes, absolute checkout paths, timestamps and dependency export contents.

The current `scan_package_identity` combines source hashes and transitive package identities at `compiler/kova_query_scan.kova:3359-3391`. Preserve such a digest as an **input-content identity** where required for validation. It cannot serve as the definition namespace identity.

Similarly, replace the session-ID-based monomorphization key builder at `compiler/kova_hir_pool.kova:159-175`.

Every durable digest-keyed intern table retains the canonical key material or an independently verified canonical key record. A digest collision between unequal preimages is a fatal cache-identity error.

## 2.2 Exhaustive query key

```kova
pub enum InputKind {
    Workspace,
    Manifest,
    Lockfile,
    DirectoryListing,
    PackageBinding,
    Compiler,
    Target,
    Features,
    SemanticPolicy,
    TrustedFfi,
    TrustedSdk,
    ProofPolicy,
    Solver,
    CtPolicy,
    BackendPolicy,
    LinkPolicy,
    RuntimeArchive,
    ExternalArtifact,
    DebugPolicy,
}

pub struct InputKey {
    pub kind: InputKind,
    pub identity: Digest,
}

pub enum UnitKey {
    Definition(DefId),
    Instance(InstanceId),
}

pub enum LookupKind {
    Name,
    Method,
    TraitImpl,
    Reexport,
    Attribute,
    Directory,
    Comptime,
}

pub struct LookupKey {
    pub kind: LookupKind,
    pub scope: ScopeId,
    pub subject: Digest,
    pub name: SymId,
    pub context: Digest,
}

pub struct ImplBucketKey {
    pub trait_key: StableDefKey,
    pub receiver_head: Digest,
    pub visibility_domain: Digest,
}

pub struct ExportElementKey {
    pub package: PkgId,
    pub section: u8,
    pub identity: Digest,
}

pub enum QueryKey {
    FileText(FileId),
    Input(InputKey),
    FileAst(FileId),
    FileOutline(FileId),
    FileDiagnostics(FileId),

    PkgFiles(PkgId),
    PkgImports(PkgId),
    PackageGraph(GraphKey),
    PkgDeclIndex(PkgId),
    PkgExportIndex(PkgId),
    PkgBinary(PkgId),
    ExportElement(ExportElementKey),

    Namespace(ScopeId),
    NameBucket(LookupId),
    LookupName(LookupId),
    ResolveReexport(LookupId),

    DefDecl(DefId),
    DefBodyInput(DefId),
    DefSig(DefId),
    DefResolve(DefId),
    DefBodyHir(DefId),
    DefTypecheck(DefId),

    TypeShape(TypeId),
    LayoutGraph(PkgId),
    LayoutScc(SccId),
    TypeLayout(TypeId),
    TypeOwnership(TypeId),

    TraitDef(DefId),
    ImplHeader(DefId),
    ImplBucket(ImplBucketKey),
    CoherenceBucket(ImplBucketKey),
    LookupImpl(LookupId),
    LookupMethod(LookupId),

    DefCallEdges(UnitKey),
    EffectGraph(PkgId),
    EffectSeed(UnitKey),
    EffectScc(SccId),
    DefEffects(UnitKey),
    EffectCheck(UnitKey),

    BorrowGraph(PkgId),
    BorrowScc(SccId),
    BorrowCheck(UnitKey),
    BorrowProjection(UnitKey),
    CleanupPlan(UnitKey),
    DefFacts(UnitKey),

    ConstValue(DefId),
    CtRead(CtReadId),
    ComptimeEval(CtInvocationId),
    ExpandDecls(DefId),
    GenericTemplate(DefId),
    Instantiate(InstanceId),
    InstanceRequests(UnitKey),
    MonoClosure(GraphKey),
    InstanceOwner(InstanceId),

    DefContract(UnitKey),
    ProofObligations(UnitKey),
    ProofEnvironment(GraphKey),
    ProofResult(ObligationId),
    ProofFacts(UnitKey),
    PcoPlan(GraphKey),

    DefPir(UnitKey),
    DefCodegenSummary(UnitKey),
    CguPlanSummary(PkgId),
    PkgExportArtifact(PkgId),
    Reachability(GraphKey),
    AbiPlan(GraphKey),
    CguPlan(GraphKey),
    CguObject(CguId),
    LinkPlan(GraphKey),
    FinalBin(GraphKey),
}
```

The declaration order above assigns persistent query tags starting at 1, encoded as `u16`. Schema changes that reorder variants require a query metadata schema change.

`LookupId`, `InstanceId`, `SccId`, `CtReadId`, `CtInvocationId`, `ObligationId` and `CguId` index interned descriptors. Each descriptor has an exhaustive stable serialization.

For example, an SCC descriptor stores its analysis kind and sorted stable member identities. A lookup descriptor stores the complete `LookupKey` with session IDs expanded to canonical keys.

A `QueryDb` instance belongs to one logical graph namespace. Requests with incompatible target or semantic configuration cannot share a mutable entry table.

## 2.3 Projections, stamps and dependencies

```kova
pub enum Projection {
    NameSet,
    Signature,
    Layout,
    Ownership,
    Borrow,
    Effect,
    Template,
    ImplSet,
    Contract,
    Proof,
    Body,
    Codegen,
    Debug,
}

pub struct ValueStamp {
    pub digest: Digest,
    pub changed_at: Revision,
}

pub enum DepEdge {
    Value(QueryKey, ValueStamp),
    Projected(QueryKey, Projection, ValueStamp),
    Namespace(QueryKey, Projection, ValueStamp),
    Negative(QueryKey, LookupKey, ValueStamp),
}

pub struct VerifiedSlot {
    pub verified_at: Revision,
    pub value: ValueStamp,
    pub projections: [13]Option[ValueStamp],
    pub dependencies: DepLogId,
    pub diagnostics: DiagBatchId,
    pub payload: Option[PayloadId],
    pub artifact: Option[ArtifactId],
    pub payload_bytes: u64,
    pub last_access: u64,
    pub authority_scope: Option[RequestId],
}

pub enum QueryEntry {
    Vacant,
    Computing(QueryTicket),
    Verified(VerifiedSlot),
    Failed(DiagBatchId),
    Retired,
}

pub struct QueryCell {
    pub key: QueryKey,
    pub entry: QueryEntry,
}

pub enum DemandMode {
    Validate,
    Value,
    Projection(Projection),
}

pub enum QueryFailure {
    Cancelled,
    Superseded,
    Cycle(DiagBatchId),
    Semantic(DiagBatchId),
    InvalidArtifact,
    ResourceExhausted,
    InternalInvariant,
}
```

Projection indices are zero-based, in the enum order shown.

An unavailable projection is `None`. An empty valid projection has the digest of its canonical empty representation. Those two states are distinct.

### Edge semantics

| Edge | Observation represented |
|---|---|
| `Value` | Complete logical result, including success/error outcome |
| `Projected` | One specifically selected semantic projection |
| `Namespace` | Membership, visibility or candidate-set observation |
| `Negative` | A particular lookup returned absence under a recorded namespace or world state |

A negative edge requires both a stable lookup descriptor and an observed absence stamp. A zero digest cannot encode absence.

The current `QueryDep` at `compiler/kova_query_model.kova:229-246` has insufficient information to distinguish these observations.

## 2.4 Runtime-owned auxiliary records

```kova
pub enum FlightPhase {
    Verifying,
    Executing,
    Rehydrating,
    Waiting,
    Cancelling,
    Draining,
}

pub struct Flight {
    pub ticket: QueryTicket,
    pub entry: EntryId,
    pub phase: FlightPhase,
    pub previous: Option[VerifiedSlot],
    pub owner: RequestId,
    pub subscribers: u32,
    pub cancel_requested: bool,
}

pub struct WaitEdge {
    pub from: QueryTicket,
    pub to: QueryTicket,
    pub verification_only: bool,
}

pub struct FailureRecord {
    pub revision: Revision,
    pub diagnostics: DiagBatchId,
    pub dependencies: DepLogId,
    pub previous: Option[VerifiedSlot],
}

pub struct QueryDb {
    pub revision: Revision,
    pub next_ticket: u64,
    pub access_clock: u64,
    pub graph: GraphKey,

    pub entry_index: DomainMap[String, u32],
    pub entries: DomainVec[QueryCell],

    pub flight_index: DomainMap[u64, u32],
    pub flights: DomainVec[Flight],
    pub waits: DomainVec[WaitEdge],

    pub failure_index: DomainMap[u64, u32],
    pub failures: DomainVec[FailureRecord],
}
```

The runtime additionally owns segmented dependency logs, immutable payload storage, intern tables, diagnostic batches, leases and reverse-edge indexes. Their identifiers are generation-checked handles.

`entry_index` uses the canonical binary query key encoded as lowercase hexadecimal in the initial implementation. Interned structural keys replace repeated key encoding on the hot path.

Only the query coordinator mutates the tables above. Workers submit immutable messages and completed candidates. This establishes one linearization point for entry transitions, wait edges, superseding and publication.

Mutable capacity-growing tables live in reclaimable owned storage. The memory policy follows `docs/architecture/compiler-v2-query-mem-blueprint.md:62-74`.

---

# 3. Query graph and execution algorithms

## 3.1 Provider DAG

The arrows below mean that a provider may demand the result to its right.

```text
FileAst              → FileText
FileOutline          → FileAst
PkgFiles             → directory, manifest and workspace inputs
PkgImports           → PkgFiles, FileOutline, binding inputs
PackageGraph         → PkgImports, manifest and lockfile inputs

PkgDeclIndex         → PkgFiles, FileOutline, ExpandDecls
PkgExportIndex       → PkgDeclIndex, PkgImports
PkgBinary            → ExternalArtifact, package binding, target, compiler
ExportElement        → PkgBinary, independently bound foreign artifacts

Namespace            → declaration indexes, binding inputs
NameBucket           → Namespace
LookupName           → NameBucket, ResolveReexport
ResolveReexport      → declaration indexes, NameBucket

DefDecl              → PkgDeclIndex
DefBodyInput         → FileAst, selected declaration body
DefSig               → DefDecl, LookupName, TypeShape, ConstValue
DefResolve           → DefBodyInput, DefSig, LookupName
DefBodyHir           → DefResolve
DefTypecheck         → DefBodyHir, DefSig, LookupImpl, LookupMethod

TypeShape            → declaration shapes
LayoutGraph          → TypeShape, target-independent containment edges
LayoutScc            → member TypeShape, predecessor LayoutScc, target
TypeLayout           → LayoutScc
TypeOwnership        → TypeShape, ownership evidence, applicable impls

TraitDef             → DefDecl, DefSig
ImplHeader           → DefDecl, TypeShape, TraitDef
ImplBucket           → matching declaration headers
CoherenceBucket      → ImplBucket, ownership and visibility inputs
LookupImpl           → CoherenceBucket
LookupMethod         → NameBucket, CoherenceBucket, DefSig

DefCallEdges         → checked body or instantiated body
EffectSeed           → checked body, declared effects, relevant FFI inputs
EffectGraph          → definition membership, DefCallEdges
EffectScc            → EffectGraph membership, EffectSeed, callee SCCs
DefEffects           → EffectScc
EffectCheck          → DefEffects, declared guarantees

BorrowGraph          → checked call edges and ownership flow
BorrowScc            → member local transfer functions,
                       predecessor borrow summaries, DefEffects
BorrowCheck          → BorrowScc, ownership, validation obligations
CleanupPlan          → BorrowCheck, DefEffects, lifecycle obligations
BorrowProjection     → BorrowScc, CleanupPlan
DefFacts             → DefSig, BorrowProjection, DefEffects, contracts

GenericTemplate      → declared signature, normalized template,
                       resolved free references
Instantiate          → GenericTemplate, type arguments, constant arguments,
                       concrete effects, selected impl evidence
InstanceRequests     → checked body or instantiated body
MonoClosure          → roots, InstanceRequests, Instantiate
InstanceOwner        → MonoClosure

DefContract          → resolved contract AST, referenced signatures
ProofObligations     → checked body, DefContract, required semantic facts
ProofEnvironment     → compiler, solver, target, policy and trust inputs
ProofResult          → obligation, ProofEnvironment
ProofFacts           → admitted proof results
PcoPlan              → ProofFacts, complete live operation set, policy

DefCodegenSummary    → checked body, facts, cleanup, ABI and proof decisions
CguPlanSummary       → definition summaries and specialization requests
Reachability         → CguPlanSummary, MonoClosure
AbiPlan              → reachable ABI facts and TypeLayout
CguPlan              → Reachability, AbiPlan, InstanceOwner
CguObject            → CGU action inputs and object CAS
                       → DefPir only on object miss
LinkPlan             → ordered object content refs and runtime inputs
FinalBin             → LinkPlan and final-artifact CAS
```

`PkgExportArtifact` is a terminal serialization provider. The in-process semantic graph cannot demand its own serialized artifact.

`ComptimeEval` may be demanded at any permitted semantic stratum. Section 7.5 defines the stage restrictions that prevent it from bypassing the DAG.

## 3.2 Two-stage package publication

The blueprint explicitly requires this split at `docs/architecture/compiler-v2-query-mem-blueprint.md:76-81`.

### Stage A — Declaration publication

`pkg_export_index(P)` publishes an immutable `PkgDeclRoot`.

```kova
pub enum DeclKind {
    Function,
    Struct,
    Enum,
    Trait,
    Impl,
    Constant,
    TypeAlias,
    Module,
    Reexport,
}

pub struct DeclHandle {
    pub package: PkgId,
    pub definition: DefId,
    pub kind: DeclKind,
}

pub struct DeclShape {
    pub definition: DefId,
    pub owner: Option[DefId],
    pub name: SymId,
    pub kind: DeclKind,
    pub visibility: u8,
    pub generic_arity: u16,
    pub parameter_count: u16,
    pub unresolved_shape: Digest,
    pub attributes: Digest,
}

pub struct PkgDeclRoot {
    pub package: PkgId,
    pub namespace_index: PayloadId,
    pub declarations: PayloadId,
    pub unresolved_refs: PayloadId,
    pub reexports: PayloadId,
    pub impl_headers: PayloadId,
}
```

Stage A may publish:

- Binding identity and visibility.
- Declared generic parameter and bound syntax.
- Unresolved nominal references.
- Function parameter roles and declared type expressions.
- Explicit effect and ownership annotations.
- Reexport routes.
- Unresolved impl heads.
- Handles for later semantic element lookup.

Stage A cannot demand `DefSig`, `DefBodyHir`, `DefTypecheck`, `DefFacts`, inferred effects, inferred borrow summaries, layouts or PIR.

Materialization of a declaration record is independent of semantic resolution.

### Stage B — Semantic fact publication

A declaration handle becomes the entry point to lazy semantic queries.

```text
DeclHandle
    ├── DefSig
    ├── TypeLayout
    ├── TypeOwnership
    ├── DefEffects
    ├── BorrowProjection
    ├── GenericTemplate
    └── DefContract
```

For a binary package, `ExportElement` obtains the corresponding record from KQX2. For a source package, its registered provider computes the record.

Both paths return the same canonical semantic representation.

### Acyclicity proof

Assign the following ranks.

| Rank | Product |
|---:|---|
| 0 | Source, manifests, trusted inputs |
| 1 | AST and outline |
| 2 | Declaration index and unresolved identity |
| 3 | Resolved signature/type head |
| 4 | Resolved body |
| 5 | Type-checked body and local transfer functions |
| 6 | Condensed recursive semantic solutions |
| 7 | Final facts and cleanup |
| 8 | Serialization, proofs and backend results |

Every ordinary dependency goes to a lower rank or a strictly earlier node in an already constructed condensation DAG.

The following dependencies are rejected by provider registration and debug-time demand checks.

```text
PkgExportIndex → DefSig
PkgExportIndex → DefBodyHir
PkgExportIndex → DefFacts
DefSig         → DefBodyHir
DefSig         → DefFacts
DefBodyHir     → another definition's DefFacts
```

Nominal recursion resolves through declaration identity. Recursive semantic inference resolves through SCC providers. Language constructs requiring mutually inferred signatures must use a separate local signature constraint solve over their declaration group before publishing any final signature. They cannot introduce an implicit body-to-signature query edge.

Declaration-generating comptime operations execute against a preceding declaration environment. A generated declaration cannot participate in constructing the environment that generated it. Repeated expansion without a finite stage produces a deterministic expansion-cycle diagnostic.

Therefore, no path exists from a stage-A declaration provider through the semantic stages back into itself.

## 3.3 `demand` algorithm

Each demand carries:

```text
(request, pinned_revision, query_key, demand_mode, parent_ticket)
```

The coordinator performs admission and state transitions atomically.

```text
demand(ctx, key, mode):

  1. Check cancellation and pinned revision.

  2. Reject a demand for a query already on the local provider stack,
     subject to the speculative-verification rule in §3.6.

  3. Obtain or create the sparse QueryCell for key.

  4. Match its entry.

     Vacant
       Allocate a fresh ticket.
       Install Computing(ticket).
       Create Flight(previous = None, phase = Executing).
       Dispatch the provider.

     Verified(old)
       If old.verified_at == ctx.revision and authority is current:
           Return observe(old, mode), rehydrating if required.

       Otherwise:
           Allocate a fresh ticket.
           Save old in Flight.previous.
           Install Computing(ticket).
           Enter Verifying.

     Computing(ticket)
       Verify the ticket belongs to the pinned revision.
       Register the requester as a subscriber.
       Add a checked wait edge when this is a nested demand.
       Suspend the logical continuation.

     Failed(batch)
       If the failure belongs to this revision:
           Return its sealed failure.

       Otherwise:
           Restore its previous candidate if present.
           Start verification or fresh execution.

     Retired
       Return Superseded.

  5. On completion, record exactly the observation consumed by the parent.
```

`observe` has three modes.

- `Validate` obtains metadata without requiring a resident payload.
- `Projection(p)` obtains the requested projection stamp and the selected data if needed.
- `Value` obtains a pinned immutable payload.

A provider must not observe fields outside the projection declared by its edge. Production APIs expose restricted projection views to enforce this rule.

### Input queries

Inputs are installed from the immutable request snapshot.

Each input has an exact canonical digest. A change updates only that input's `changed_at`. Unchanged inputs retain their previous stamp.

No provider can read the live filesystem, environment, clock, search path or solver configuration behind the query runtime.

## 3.4 Ordered red-green verification

The current `verify_deps_green` compares current digests at `compiler/kova_query_graph.kova:1179-1188`.

V2 recursively verifies the dependencies that were actually observed during the previous execution, in their recorded execution order.

```text
try_verify_green(ctx, old):

  if old.authority_scope is present and differs from ctx.request:
      return Red

  for edge in old.dependencies, in recorded order:

      check_cancel_and_revision(ctx)

      match edge:

          Value(child, seen):
              current = demand(child, Validate)
              observed = current.value

          Projected(child, p, seen):
              current = demand(child, Validate)
              observed = current.projections[p]
              if observed is absent:
                  return Red

          Namespace(child, p, seen):
              current = demand(child, Validate)
              observed = current.projections[p]
              if observed is absent:
                  return Red

          Negative(child, lookup, seen):
              current = demand(child, Validate)
              if current no longer represents absence for lookup:
                  increment negative_dep_invalidations
                  return Red
              observed = current.absence_stamp(lookup)

      if observed.digest != seen.digest:
          if edge is Negative:
              increment negative_dep_invalidations
          return Red

  return Green
```

If a dependency is invalid, unresolvable or cannot be verified, the parent executes its provider. Cancellation propagates directly.

The verifier stops at the **first changed observation**. It does not verify later historical edges speculatively.

For example, a provider previously evaluated a condition, then resolved method `A`. The new condition selects method `B`. Once the condition changes, historical `A` dependencies become irrelevant. Replaying them could introduce spurious cycles or unnecessary computation.

During provider execution, dependency recording follows these rules.

1. Append observations when the provider consumes their results.
2. Preserve execution order across nested demands.
3. For logically parallel reads, assign deterministic request ordinals before dispatch and append in ordinal order.
4. Retain the first identical observation of a repeated edge.
5. Preserve distinct projections of the same child.
6. Reject conflicting observations within one pinned revision.
7. Replace the old dependency log atomically at successful publication.

Reverse edges are optimization indexes. Their contents never independently establish correctness.

## 3.5 Backdating and projection-level early cutoff

When a provider executes successfully, it produces a candidate containing a complete logical value digest, zero or more projection digests, an ordered dependency log and sealed diagnostics.

```text
backdate(previous_stamp, new_digest, revision):

    if previous_stamp exists
       and previous_stamp.digest == new_digest:
        return previous_stamp

    return ValueStamp(new_digest, revision)
```

Apply `backdate` independently to the logical result and each projection.

```text
new.verified_at = current_revision

new.value =
    backdate(old.value, candidate.value_digest, current_revision)

for p in 0..13:
    if candidate publishes p:
        new.projections[p] =
            backdate(old.projections[p],
                     candidate.digest[p],
                     current_revision)
    else:
        new.projections[p] = None
```

A removed projection makes previous projected edges red.

Example:

| Result | Revision 100 | Revision 101 after private implementation edit |
|---|---:|---:|
| `verified_at` | 100 | 101 |
| `BodyDigest.changed_at` | 100 | 101 |
| `SignatureDigest.changed_at` | 80 | 80 |
| `BorrowDigest.changed_at` | 94 | 94 |
| `EffectDigest.changed_at` | 92 | 92 |
| `CodegenDigest.changed_at` | 100 | 101 |

A signature-only consumer remains green. The changed function's object-generating unit becomes red.

Within one database lineage, `child.changed_at <= parent.verified_at` is an optional fast path after the child has been verified. Digest equality remains the authoritative comparison across restored metadata and graph generations.

Never use a revision from another process as a freshness proof.

### Green-verification soundness argument

Assume deterministic providers, complete input recording, correct projection contracts and collision-resistant canonical digests.

Base case: an input query is green precisely when its canonical observation is unchanged.

Inductive case: an ordinary provider is green when every observation it previously consumed is unchanged. Determinism implies that execution would take the same branches and produce the same result.

SCC cases are established separately by the fixed-point arguments in Section 7.

Negative observations cover the absence of formerly unresolvable candidates. This closes the dependency gap that exists when only positive definition references are recorded.

## 3.6 Cycle detection

### Local cycles

Each logical provider continuation owns a stack of frames.

```kova
pub struct ProviderFrame {
    pub key: QueryKey,
    pub ticket: QueryTicket,
    pub phase: FlightPhase,
    pub next_dependency: u32,
}
```

Before a nested demand:

1. Search the continuation's stack for the target key.
2. If absent, continue ordinary admission.
3. If present, extract the suffix beginning at its first appearance.
4. If a speculative verification edge occurs on the suffix, abort that verification attempt and re-execute the corresponding provider with a fresh dependency recorder.
5. If all edges are actual provider demands, report a real query cycle.

Restarting verification is permitted once per `(ticket, historical dependency ordinal)`. A repeated provider cycle terminates with a diagnostic.

### Cross-worker cycles

The coordinator owns a directed wait-for graph whose vertices are active tickets.

A synchronous parent-to-child demand inserts `parent → child`, even when both run on the same worker. A wait on an already running provider uses the same mechanism.

Before inserting `A → B`:

```text
if A == B:
    cycle

if reachable(B, A):
    cycle

otherwise:
    insert A → B
```

Run iterative DFS with a generation-stamped visited array. Visit outgoing edges in canonical query-key order.

All edge insertion, reachability checking and completion removal occur in the same coordinator transaction.

On detection:

1. Construct the actual cycle.
2. Prefer aborting a speculative verification edge.
3. Otherwise rotate the cycle to the lexicographically least stable query key.
4. Emit a canonical primary diagnostic and ordered dependency-chain notes.
5. Fail all participating logical continuations that require the cycle.
6. Remove their wait edges and wake subscribers.
7. Drain running work before reusing its resources.

For scheduling-dependent competing cycle witnesses, reproduce the diagnostic from the same immutable inputs with deterministic single-coordinator traversal.

### Legitimate recursion

| Recursion | Routing |
|---|---|
| Mutually recursive functions | `EffectScc` |
| Recursive returned-view or capture summaries | `BorrowScc` |
| Recursive nominal layout | `LayoutScc` |
| Recursive generic instances | `MonoClosure` visited-set traversal |
| Recursive trait selection | Local trait solver with canonical obligation stack and existing recursion policy |
| Recursive package imports | Deterministic package-cycle diagnostic |
| Recursive constant evaluation | Explicit constant-evaluation cycle diagnostic |

The package-cycle implementation at `compiler/kova_query_scan.kova:661-735,912-927` supplies an existing deterministic diagnostic model.

An SCC provider may never recursively demand its own per-member result query. It obtains local input rows directly and iterates inside the SCC.

### Deadlock argument

The wait-for graph initially has no edges. An insertion is permitted only when the target has no path back to the source. This preserves acyclicity inductively.

Logical waits release their worker execution grants. Consequently, an acyclic pending demand chain cannot deadlock solely through worker-slot exhaustion.

## 3.7 Cancellation and superseding

The lifecycle follows `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:74-93`.

### Revision publication

When a new snapshot `r+1` becomes active:

1. Close admission for `r`.
2. Atomically publish the new snapshot and revision.
3. Mark obsolete flights cancelled.
4. Detach old computing entries from the new active entry generation.
5. Preserve their last successfully verified slots as verification candidates.
6. Wake obsolete subscribers with `Superseded`.
7. Let running native and external jobs enter `Draining`.
8. Release their arenas, slots and leases only after quiescence.

An old reader may retain its immutable snapshot lease. It receives no authority to publish results into the active snapshot.

### Commit predicate

Every publication passes one coordinator-owned compare-and-commit operation.

```text
can_commit(candidate, cell, flight, db) =

    db.revision == candidate.ticket.revision
    AND cell.entry == Computing(candidate.ticket)
    AND flight.ticket == candidate.ticket
    AND flight.cancel_requested == false
    AND candidate.snapshot_generation == active_generation
    AND candidate.dependencies_valid
    AND candidate.ownership_valid
    AND candidate.authority_current
```

The predicate and installation of `Verified` or `Failed` form one indivisible transaction.

```text
commit(candidate):

    enter coordinator transaction

    if !can_commit(...):
        record stale_commit_rejected
        retire candidate payload
        preserve any newer entry
        leave transaction
        return Superseded

    install frozen result
    replace dependency and reverse-edge indexes
    publish sealed diagnostic batch
    wake subscribers
    remove flight and wait edges

    leave transaction
```

A cancelled provider cannot publish a semantic failure, a negative cache entry, a current action-key mapping or a final executable result.

Content-addressed bytes already written are harmless orphan candidates until an authorized manifest commit makes them reachable.

### Singleflight cancellation

Cancellation of one follower removes that subscriber. Shared work continues while any live subscriber still requires it.

Cancel the underlying execution when:

- Its revision is superseded.
- Its last subscriber detaches.
- The owning scope fails irrecoverably.
- The host begins teardown.

Timeout requests cancellation. It never proves worker quiescence.

### Stale-publication proof

Consider a candidate carrying ticket `(r, t)`.

If revision superseding linearizes first, the revision equality check fails.

If the old commit linearizes first, it belongs to snapshot `r` and is subsequently retained only as a previous candidate for `r+1`.

Ticket serial uniqueness prevents ABA reuse within a revision.

There is no interleaving in which a candidate from `r` installs a verified result in `r+1`.

## 3.8 Eviction and rehydration

The existing AST and HIR eviction methods destroy resident values while preserving some metadata at `compiler/kova_query_graph.kova:2320-2366`.

V2 makes payload residency independent of verification.

```text
Verified {
    verified_at = r,
    projections = valid,
    dependencies = present,
    payload = None,
    artifact = Some(a)
}
```

This is a valid green entry.

On a validation-only demand, no rehydration is performed.

On a value demand:

1. Verify metadata using the ordinary red-green algorithm.
2. Acquire a singleflight rehydration ticket.
3. If an artifact reference exists, acquire its lease.
4. Validate schema, identities, integrity digest, canonical logical result digest and selected projection digests.
5. Decode only the requested record or payload.
6. Freeze a new independently owned payload.
7. Commit using the same ticket predicate as ordinary execution.
8. Preserve the previous `changed_at` values.

If hydration fails, discard the invalid artifact reference and execute the source provider.

When a green metadata candidate must be recomputed because no valid payload exists, compare its recomputed result to the stored stamp. A mismatch indicates stale metadata, corrupt persistence or incomplete dependency recording. Invalidate the affected persistence generation, restart the request cold and emit an internal consistency event.

A pinned payload cannot be evicted. Eviction ordering is deterministic for equal-access ticks using the stable query key.

---

# 4. Canonical serialization and the 13 projections

## 4.1 Canonical hash grammar

All semantic identities and projections use BLAKE3-256 with an explicit domain prefix.

```text
H(domain, fields...) =
    BLAKE3(
        ASCII("KOVA-QDB2")
        || u16le(2)
        || u32le(34)
        || string(domain)
        || canonical(fields...)
    )
```

The semantic epoch in this specification is 34.

The old cache epoch is 33 at `compiler/kova_query_cache.kova:28-32`. The new epoch and changed magic make the compatibility break explicit.

### Scalar grammar

| Value | Encoding |
|---|---|
| `u8`, `u16`, `u32`, `u64`, `u128` | Fixed-width little-endian |
| Signed integers | Fixed-width two's-complement little-endian |
| Boolean | Exactly one byte, 0 or 1 |
| Enum | Explicit schema tag, independent of native enum layout |
| `Option[T]` | `0x00` or `0x01 || encode(T)` |
| Byte vector | `u32le(length) || bytes` |
| String | `u32le(UTF8 byte length) || UTF8 bytes` |
| Digest | Exactly 32 bytes |
| Ordered sequence | `u32le(count)` followed by elements in semantic order |
| Set | Canonical element serialization, sorted bytewise and deduplicated |
| Map | Canonical key order, followed by key/value pairs |
| Structural type | Canonical type constructor and recursively encoded arguments |
| Nominal type | Stable defining identity and canonical generic arguments |
| Floating-point constant | Exact IEEE bit representation and width |
| Arbitrary integer constant | Sign, minimum-length unsigned magnitude, explicit type |

Zero has a unique arbitrary-integer representation with a zero sign and empty magnitude.

Identifiers preserve the frontend's language-defined equality rules. Serialization cannot introduce an additional Unicode normalization or case-folding rule.

Paths are workspace-relative logical paths using `/`, with `.` and `..` eliminated by resolution. Source-origin identities distinguish unrelated package instances.

Source positions appear only in `DebugDigest`, diagnostic identities and language constructs that explicitly observe source coordinates.

The following must never enter semantic hashes.

- Memory addresses.
- Intern-table row numbers.
- Worker identifiers or completion order.
- Current revision or ticket serial.
- Wall-clock timestamps.
- Hash-map iteration order.
- Absolute paths of equivalent worktrees.
- Solver elapsed time.
- Temporary filenames.
- JIT code addresses.

The existing short BLAKE3 and fallback hashing at `compiler/kova_query_model.kova:93-107` cannot establish persistent semantic identity in V2.

## 4.2 Projection field definitions

Each projection is independently domain-separated.

```text
ProjectionDigest(p, owner, data) =
    H("projection/" + projection_name,
      canonical_owner_identity,
      canonical(data))
```

Only fields listed for that projection enter its hash.

### P0 — `NameSetDigest`

Canonical sorted sequence of:

```text
namespace identity
declared name
declaration kind
stable defining key
lexical owner
visibility and access-domain identity
reexport kind
reexport destination
alias identity
shadowing priority
openness or evolution mode
availability feature predicate
```

Include empty namespaces explicitly.

Exclude function bodies, layouts and inferred effects.

### P1 — `SignatureDigest`

```text
stable definition key
receiver identity and receiver role
ordered generic binders
generic parameter kinds
generic default expressions
canonical bounds and where clauses
ordered parameter types
argument labels where language-observable
parameter transfer modes
self, static, mutable, move and scoped roles
callback send, sync and escape restrictions
return type
error/return convention
calling convention
extern and variadic status
explicit ABI symbol
declared callable effect contract
effects_of parameter binding
declaration attributes affecting overload or type resolution
```

Nominal arguments reference their definition identities. Their physical layout is a separate observation.

Existing imported argument-role reconstruction at `compiler/kova_hir_resolve_exports.kova:3803-3829` becomes explicit typed fields.

### P2 — `LayoutDigest`

```text
target ABI identity
nominal or structural type identity
representation mode
size
alignment
stride
explicit packing and alignment
ordered physical fields
field identities, offsets, sizes and alignments
field layout digests
ghost-field erasure decisions
enum tag representation
discriminants
variant payload layouts
niche encoding
padding ranges
ABI passing classification
aggregate return classification
vtable slot layout when applicable
layout-relevant generic arguments
```

An embedded nominal includes the embedded type's `LayoutDigest`. An indirect pointer includes pointer layout and address-space information without requiring the pointee's physical layout.

The existing layout descriptor appears at `compiler/kova_hir_pool.kova:395-423`.

### P3 — `OwnershipDigest`

```text
defining package and symbol
copy capability and evidence completeness
unique status
hidden non-copy containment
top-level Drop presence
clone kind
clone bounds
generic value-sensitivity mask
generic send and sync sensitivity
parameter passing mode
send, sync and thread-bound capabilities
must-consume status
invariant seal
capability known-mask
capability granted-mask
ownership-relevant field summaries
reexport defining-origin identity
```

Physical size and copy byte cost remain in layout/cost observations.

This preserves the semantic distinction in `compiler/hir_facts/fact_contract.kova:535-550,562-597,614-625`.

### P4 — `BorrowDigest`

```text
defining package and symbol
ordered parameter roles
return origin kind
return source parameter or conditional source mapping
return public projection path
selected variant restrictions
ownership-forwarding behavior
access permission
keepalive domain
range and symbolic interval transformation
invalidation mask
caller preconditions
handoff responsibilities
capture order and capture source
capture call permissions
release owner
suspension restrictions
migration and Send requirements
pin and generation requirements
normal/error/cancel/unwind exit masks
initialized-prefix obligations
cleanup ordering
drop responsibilities
external-write settlement
cancel quiescence
unknown and incomplete-evidence flags
```

An independent owned return, a borrow of parameter zero and an externally forwarded projection of parameter zero produce distinct digests.

The required existing semantic fields are anchored in `compiler/hir_facts/fact_contract.kova:259-310,392-485`, `compiler/hir_facts/borrow_views.kova:105-158` and `compiler/hir_facts/drop_quiescence.kova:230-278`.

### P5 — `EffectDigest`

```text
five inferred may-effect bits
five conservative unknown bits
declared negative guarantees
declared positive effect markers
effects_of formal mask
five symbolic callback-dependency masks
may_block
trap_free evidence state
allocation upper bound
copy-byte upper bound
scoped mutable callback mask
effect-policy/declaration interpretation version
```

Exclude the member list of the computing SCC and the internal call-graph topology. Callers consume the resulting effect summary.

### P6 — `TemplateDigest`

```text
stable template definition
signature digest
ordered generic binder descriptors
canonical unsubstituted body tree
ordered free-reference binding identities
constant substitutions captured by the template
generic constraint records
default arguments
effect-polymorphism substitution recipe
impl selection obligations
template-visible ownership and borrow requirements
local expansion identity
specialization algorithm version
```

A private generic implementation edit is observable to every specialization consuming that template.

### P7 — `ImplSetDigest`

For one `(TraitKey, ReceiverHead, VisibilityDomain)` bucket:

```text
trait identity
receiver-head identity
visibility domain
sorted applicable impl identities
canonical impl heads
ordered trait arguments
generic binders and normalized constraints
polarity
associated type and constant bindings
specialization priority where supported
method identities and signature digests
negative or sealed restrictions
orphan/coherence authority identity
canonical reexport owner
candidate ambiguity state
```

An empty bucket has a stable, non-sentinel digest.

### P8 — `ContractDigest`

```text
stable subject identity
normalized requires expressions
normalized ensures expressions
invariants
ghost declarations and expressions
frame and modifies clauses
termination obligations
trusted assumptions
contract-relevant constants
referenced contract identities
contract visibility
contract-language semantic version
```

Bound-variable identities use lexical binder ordinals. Alpha-renaming that preserves binding structure produces the same canonical formula.

### P9 — `ProofDigest`

```text
proof obligation identity
normalized verification condition
contract digest
relevant implementation digest
dependency-environment digest
target and layout fingerprints
compiler digest
solver executable digest and version
solver options and encoding version
proof kind
coverage
verdict
premise consistency
trust mode
trusted FFI policy
manager implementation/evidence identities
quarantine and canary policy
operation identity
proof consumption decision
validated certificate digest, when present
```

This digest records proof-related semantic observations. It grants no live authority.

### P10 — `BodyDigest`

```text
stable definition identity
canonical expanded body syntax
literal kind and exact literal value
operator and expression tags
ordered statements and control-flow structure
lexical references by binder identity
resolved free-definition identities
explicit argument roles
pattern and branch structure
closure captures
body-local attributes
comptime expansion results
semantically observable source-coordinate values
```

Whitespace, ordinary comments and non-observable span movement are excluded.

A lexical token hash may accelerate body extraction. It cannot replace this digest.

### P11 — `CodegenDigest`

```text
stable unit identity
body digest
canonical typed lowering inputs
concrete type substitution
selected call targets
consumed callee signature/ABI fingerprints
consumed layouts
ownership transfer decisions
borrow-derived lowering decisions
effect-dependent coroutine decisions
cleanup plan digest
runtime check decisions
proof consumption digest
specialization ownership and symbol identity
reachable helper requirements
target CPU and ABI
backend and optimization policy
instrumentation and sanitizer policy
compiler lowering semantic version
```

Only facts actually consumed in code generation enter the digest. Inferred facts that have no lowering consequence can cut off before object generation.

### P12 — `DebugDigest`

```text
logical source identities
debug format and version
remapped source paths
source checksums when emitted
declaration coordinates
canonical statement-to-location mappings
lexical scope mappings
local variable names and visibility
inlining location chains
macro or comptime expansion location chains
debug-type mapping
coverage and source-map configuration
```

A debug-disabled object action does not observe `DebugDigest`.

## 4.3 Invalidation matrix

The table describes the directly changed projections and mandatory downstream demands. Derived projections change only when their newly computed canonical content differs.

| Edit | Directly affected projections | Mandatory downstream work |
|---|---|---|
| Ordinary whitespace or comment | Debug | Location rendering and debug-emitting objects |
| Private arithmetic body change | Body | Edited body typecheck, local facts, PIR, owning CGU |
| Public body with unchanged exported facts | Body | Same local execution, caller semantic cutoff |
| Add public declaration | NameSet | Matching lookup and negative-lookup consumers |
| Remove or rename declaration | NameSet, Signature availability | Referencing resolution and type checking |
| Change parameter type or role | Signature | Call-site binding, type checking, ABI |
| Change declared effect annotation | Signature, Effect | Effect checking and affected callback consumers |
| Add or reorder physical fields | Layout, relevant declaration shape | Embedded layouts, ABI consumers and dependent CGUs |
| Hidden `@unique` field | Ownership, potentially Layout | Copy, move, clone and cleanup consumers |
| Add or remove top-level `Drop` | Ownership | Cleanup, effect seeds and lowering |
| Change returned-view source | Borrow | Borrow and lifetime checking at callers |
| Change cancel cleanup or pin obligation | Borrow | Cleanup, suspension and coroutine planning |
| Change an inferred effect | Effect | Affected SCC predecessors and effect-sensitive callers |
| Change generic template body | Template, Body | Instantiations using that definition |
| Add applicable impl | ImplSet | Positive and negative selection consumers |
| Change associated type | ImplSet, relevant Signature | Selected projections and dependent type resolution |
| Change public constant | Whole `ConstValue` result | Only consumers of that value, including CT reads |
| Change contract | Contract | Obligations, verification and affected lowering |
| Change solver or proof policy | Proof | Proof admission, PCO and consuming objects |
| Change optimization setting | Codegen | Object production and linking |
| Change a debug remap | Debug | Debug-emitting objects only |
| Change target pointer width | Layout, Codegen, target-sensitive results | Target-sensitive semantic and backend queries |

A constant does not require a fourteenth projection. Its independently keyed `ConstValue` query already supplies the precise value observation.

---

# 5. KQEX v2 binary wire format

## 5.1 Format rules

The file name extension is `.kqx2`. A sysroot container may store the identical byte sequence as a bounded module slice.

The format is inspired by indexed compiler export data with relocations. All layouts below are new assignments for Kova.

- Magic bytes are `4b 51 58 32`, ASCII `KQX2`.
- All integers are little-endian.
- File offsets are absolute from the beginning of the KQX2 slice.
- Section-local element offsets are relative to their section payload.
- All top-level tables and section payloads begin at 8-byte-aligned offsets.
- Elements themselves are tightly packed and may be unaligned.
- All padding bytes are zero.
- No native Kova struct representation is written directly.
- Maximum artifact size is `268435456` bytes, preserving the existing limit at `compiler/kova_query_cache.kova:32`.
- Every count and offset is validated using widened arithmetic.
- No compression is permitted in schema 2. A containing artifact store may compress the complete file externally.

## 5.2 `Kqex2Header`

The fixed header is exactly **256 bytes**.

```kova
pub struct Kqex2Header {
    pub magic: [4]u8,
    pub schema_version: u16,
    pub header_bytes: u16,
    pub semantic_epoch: u32,
    pub flags: u32,

    pub compiler_identity: Digest,
    pub target_identity: Digest,
    pub feature_identity: Digest,
    pub package_identity: Digest,
    pub action_identity: Digest,

    pub section_count: u16,
    pub external_package_count: u16,
    pub element_count: u32,
    pub lookup_count: u32,

    pub directory_offset: u32,
    pub package_table_offset: u32,
    pub lookup_offset: u32,
    pub file_bytes: u32,
    pub key_pool_offset: u32,
    pub key_pool_bytes: u32,
    pub element_offsets_offset: u32,
    pub payload_offset: u32,
    pub reserved: u32,

    pub integrity: Digest,
}
```

These are logical fields. Their wire offsets are authoritative.

| Offset | Bytes | Field | Required value or interpretation |
|---:|---:|---|---|
| 0 | 4 | `magic` | `KQX2` |
| 4 | 2 | `schema_version` | 2 |
| 6 | 2 | `header_bytes` | 256 |
| 8 | 4 | `semantic_epoch` | 34 |
| 12 | 4 | `flags` | 0 |
| 16 | 32 | `compiler_identity` | Full compiler compatibility digest |
| 48 | 32 | `target_identity` | Target ABI fingerprint |
| 80 | 32 | `feature_identity` | Enabled language and semantic features |
| 112 | 32 | `package_identity` | `StablePkgKey.digest` |
| 144 | 32 | `action_identity` | Expected package export action key |
| 176 | 2 | `section_count` | 16 |
| 178 | 2 | `external_package_count` | Number of foreign package rows |
| 180 | 4 | `element_count` | Sum of all section counts |
| 184 | 4 | `lookup_count` | Name lookup row count |
| 188 | 4 | `directory_offset` | 256 |
| 192 | 4 | `package_table_offset` | 768 |
| 196 | 4 | `lookup_offset` | Computed below |
| 200 | 4 | `file_bytes` | Exact slice length |
| 204 | 4 | `key_pool_offset` | Beginning of lookup-key bytes |
| 208 | 4 | `key_pool_bytes` | Exact byte length |
| 212 | 4 | `element_offsets_offset` | Beginning of all end-offset tables |
| 216 | 4 | `payload_offset` | Beginning of first section payload |
| 220 | 4 | `reserved` | 0 |
| 224 | 32 | `integrity` | BLAKE3-256 of specified file representation |

The integrity digest is:

```text
BLAKE3(file[0:224] || zero_bytes(32) || file[256:file_bytes])
```

The artifact content digest used by the external CAS is separately computed over the complete file, including its stored integrity digest.

This avoids self-reference and separates artifact integrity from the action key.

### Header identity definitions

```text
compiler_identity =
    H("compiler-compat",
      compiler_executable_digest,
      query_schema,
      semantic_epoch,
      canonical_ast_schema,
      type_schema,
      fact_schema)

target_identity =
    H("target",
      target_triple,
      pointer_size,
      pointer_alignment,
      integer_and_float_layouts,
      endianness,
      calling_convention_version,
      maximum_copy_bytes,
      target_feature_set)

feature_identity =
    H("features",
      sorted_language_features,
      semantic_flags,
      edition,
      experimental_feature_policy)

action_identity =
    H("package-export-action",
      StablePkgKey,
      sorted_source_input_digests,
      manifest_and_binding_digest,
      dependency_observations,
      compiler_identity,
      target_identity,
      feature_identity,
      semantic_policy_digest)
```

Physical foreign artifact references are additionally pinned by the package table. The action manifest binds their expected content identities.

## 5.3 Section directory

Each `SectionDirectoryEntry` occupies exactly **32 bytes**.

```kova
pub struct SectionDirectoryEntry {
    pub section: u8,
    pub record_version: u8,
    pub flags: u16,
    pub element_count: u32,
    pub end_offsets_offset: u32,
    pub data_offset: u32,
    pub data_bytes: u32,
    pub first_global_element: u32,
    pub reserved0: u32,
    pub reserved1: u32,
}
```

| Relative offset | Bytes | Field |
|---:|---:|---|
| 0 | 1 | Section tag |
| 1 | 1 | Record version, 1 |
| 2 | 2 | Flags, zero |
| 4 | 4 | Element count |
| 8 | 4 | Absolute end-offset table start |
| 12 | 4 | Absolute payload start |
| 16 | 4 | Payload byte count |
| 20 | 4 | Prefix sum of preceding element counts |
| 24 | 4 | Reserved zero |
| 28 | 4 | Reserved zero |

The directory contains exactly 16 entries.

| Tag | Directory offset | Section |
|---:|---:|---|
| 0 | 256 | `Strings` |
| 1 | 288 | `NominalDefs` |
| 2 | 320 | `StructuralTypes` |
| 3 | 352 | `FnSignatures` |
| 4 | 384 | `Constants` |
| 5 | 416 | `LayoutFacts` |
| 6 | 448 | `OwnershipFacts` |
| 7 | 480 | `BorrowProjections` |
| 8 | 512 | `EffectFacts` |
| 9 | 544 | `TraitDefs` |
| 10 | 576 | `ImplRecords` |
| 11 | 608 | `GenericTemplates` |
| 12 | 640 | `PublicComptime` |
| 13 | 672 | `ContractMeta` |
| 14 | 704 | `ReexportsVisibility` |
| 15 | 736 | `CodegenSummaryRefs` |

All sections are present even when empty.

## 5.4 Foreign package table

A foreign package row occupies **96 bytes**.

| Relative offset | Bytes | Field |
|---:|---:|---|
| 0 | 32 | Foreign `StablePkgKey` |
| 32 | 32 | Foreign KQX2 content digest |
| 64 | 32 | Foreign public ABI fingerprint |

Rows are sorted lexicographically by stable package key, without duplicates.

`pkg_ref = 0` designates the current artifact. Values `1..external_package_count` select foreign row `pkg_ref - 1`.

The reader must bind every foreign package to the independently resolved package graph. A serialized package row cannot establish its own source identity, trust status or authorization.

Forwarded declarations preserve their actual defining package. This retains the two-pass owner-validation intent in `compiler/kova_query_scan.kova:3290-3299`.

## 5.5 File layout equations

Define:

```text
align8(x) = (x + 7) & ~7
```

Compute using checked `u64` arithmetic.

Let `P` be the number of external packages, `N` the name lookup row count and `K` the key-pool size.

```text
directory_offset = 256

package_table_offset =
    256 + 16 × 32
    = 768

lookup_offset =
    align8(768 + 96 × P)

key_pool_offset =
    align8(lookup_offset + 40 × N)

element_offsets_offset =
    align8(key_pool_offset + K)
```

Assign end-offset tables in section order.

```text
cursor = element_offsets_offset

for section in 0..16:
    directory[section].end_offsets_offset = cursor
    cursor = align8(cursor + 4 × section.element_count)

payload_offset = cursor
```

Assign payloads in section order.

```text
cursor = payload_offset

for section in 0..16:
    directory[section].data_offset = cursor
    cursor = align8(cursor + section.data_bytes)

file_bytes = cursor
```

The reader reconstructs these equations and requires exact equality.

This prevents overlapping regions, hidden additional payloads, ambiguous padding and offsets pointing back into metadata.

## 5.6 `ElementEndOffsets[]`

A section with `n` elements has exactly `n` packed `u32le` end offsets.

There is no leading zero entry.

```text
start(i) = 0                    if i == 0
           end_offsets[i - 1]  otherwise

end(i)   = end_offsets[i]

element(i) =
    file[data_offset + start(i) :
         data_offset + end(i)]
```

Required invariants:

```text
i < n
0 <= start(i) < end(i) <= data_bytes
end(n-1) == data_bytes             when n > 0
data_bytes == 0                    when n == 0
end(i) - start(i) >= 4
```

Every element has at least its relocation header.

Locating an element requires at most two offset reads, independent of the number of preceding elements.

## 5.7 `NameLookupIndex`

Use a sorted index in schema 2.

A row occupies exactly **40 bytes**.

```kova
pub struct NameLookupRow {
    pub namespace_hash: u64,
    pub name_hash: u64,
    pub namespace_offset: u32,
    pub namespace_bytes: u32,
    pub name_offset: u32,
    pub name_bytes: u32,
    pub element_index: u32,
    pub section: u8,
    pub flags: u8,
    pub reserved: u16,
}
```

| Relative offset | Bytes | Field |
|---:|---:|---|
| 0 | 8 | Namespace hash |
| 8 | 8 | Name hash |
| 16 | 4 | Namespace offset relative to key pool |
| 20 | 4 | Namespace length |
| 24 | 4 | Name offset relative to key pool |
| 28 | 4 | Name length |
| 32 | 4 | Section-local element index |
| 36 | 1 | Section tag |
| 37 | 1 | Flags, zero |
| 38 | 2 | Reserved, zero |

Hash construction:

```text
namespace_hash =
    low_u64le(H("lookup-namespace", namespace_bytes))

name_hash =
    low_u64le(H("lookup-name", name_bytes))
```

The hashes accelerate lookup. Exact key bytes determine equality.

### Key families

| Namespace prefix | Remaining namespace bytes | Name bytes | Target |
|---:|---|---|---|
| `0x01` | Stable scope identity, lookup category | Canonical identifier UTF-8 | Declaration or visibility record |
| `0x02` | Section tag | Stable element identity, 32 bytes | Semantic record |
| `0x03` | Stable trait identity and visibility domain | Receiver-head digest | Impl records |
| `0x04` | Stable source namespace | Reexport alias | Reexport record |
| `0x05` | Structural-type domain | Structural-type digest | Structural type |
| `0x06` | Stable scope identity | Empty | Wildcard reexport route |

Sort rows by:

```text
(namespace_hash,
 name_hash,
 namespace_bytes,
 name_bytes,
 section,
 element_index)
```

Unsigned bytewise comparison is used for the full key material.

The key pool contains the concatenated namespace/name pairs in sorted row order. The writer may reuse an identical complete byte range only if the format's canonical writer version specifies that rule. Schema 2 uses sequential concatenation without deduplication.

### Lookup algorithm

1. Compute both hashes.
2. Binary-search the first matching hash pair.
3. Binary-search within the hash collision range using complete key bytes.
4. Find the upper bound of that exact key.
5. Return the matching row range.
6. Decode only the selected records.

Complexity is `O(log N + matches)`.

A hash collision cannot produce a successful lookup of another declaration.

Every addressable semantic record has one primary identity row. Impl records additionally have bucket rows. Public bindings have name rows. Reexports have route rows.

The writer rejects a duplicate primary identity.

## 5.8 Element relocation format

Each element begins with a four-byte relocation header.

```kova
pub struct ElementRelocHeader {
    pub reloc_count: u16,
    pub reserved: u16,
}

pub struct RelocEntry {
    pub pkg_ref: u16,
    pub section: u8,
    pub flags: u8,
    pub elem_idx: u32,
}
```

### Header

| Offset | Bytes | Field |
|---:|---:|---|
| 0 | 2 | `reloc_count` |
| 2 | 2 | Reserved zero |

### Relocation entry

| Relative offset | Bytes | Field |
|---:|---:|---|
| 0 | 2 | Package reference |
| 2 | 1 | Section tag |
| 3 | 1 | Flags, zero |
| 4 | 4 | Section-local element index |

```text
reloc_table_start = 4
record_start      = 4 + 8 × reloc_count
record_bytes      = element_bytes - record_start
```

Payload references are `u16` indices into the element's relocation table.

- `0xffff` designates an absent optional reference.
- Required references cannot equal `0xffff`.
- Every present ordinal must be less than `reloc_count`.
- `section` must match the expected reference domain.
- Foreign element indices are checked against the pinned foreign directory before dereference.
- Duplicate relocation targets are interned once per element.
- Relocation ordinals are assigned in canonical first-use order while writing the payload.

Relocations can express cycles between nominal references. Loading a record must not recursively expand all its relocations.

## 5.9 Shared payload grammar

The following grammar defines exact field widths for the remaining sections.

| Symbol | Meaning |
|---|---|
| `D` | 32-byte digest or stable identity |
| `S` | Required `u16` relocation to `Strings` |
| `S?` | Optional string relocation |
| `T` | Required relocation to `StructuralTypes` |
| `T?` | Optional type relocation |
| `R(n)` | Required relocation to section `n` |
| `R?(n)` | Optional relocation to section `n` |
| `B` | Boolean encoded as `u8` |
| `Tri` | `u8`, 0 unknown, 1 false, 2 true |
| `V(X)` | `u32` count followed by that many `X` records |
| `O(X)` | `u8` presence followed by `X` when present |
| `Bytes` | `u32` byte count followed by exactly that many bytes |

All variable-length records are packed without implicit alignment.

Every non-string payload begins with a 32-byte canonical element identity.

Common records:

```text
Binder =
    name:S
    kind:u8
    flags:u8
    declared_type:T?
    default_value:R?(4)

Param =
    label:S?
    type:T
    mode:u8
    flags:u8
    default_value:R?(4)

Assoc =
    name:S
    type:T

Bound =
    subject:T
    trait:R(9)
    trait_args:V(T)
    associated:V(Assoc)
    predicate:R?(13)

PublicPathStep =
    kind:u8
    ordinal:u32
    name:S?

SourceLoc =
    logical_file:S
    line:u32
    column:u32
    byte_length:u32
```

`Binder.kind` is 0 for type, 1 for constant, 2 for effect. `flags` bit 0 indicates a variadic binder when supported. Other bits are zero.

`Param.mode` is 0 read-only borrow, 1 mutable borrow, 2 move, 3 explicit value.

`Param.flags` assigns bits 0–5 to self, static receiver, scoped, Send, Sync and non-escaping respectively.

`PublicPathStep.kind` is 0 field, 1 tuple index, 2 variant, 3 slice, 4 dereference. Field names must match the independently resolved public field identity. Private projections cannot be exposed through fabricated public paths.

## 5.10 `FnSignatures` — section 3

Offsets are relative to `record_start`.

| Offset | Bytes | Field |
|---:|---:|---|
| 0 | 32 | Stable definition key |
| 32 | 2 | `name:S` |
| 34 | 2 | `link_symbol:S?` |
| 36 | 2 | `owner_type:T?` |
| 38 | 2 | `return_type:T` |
| 40 | 1 | Calling convention |
| 41 | 1 | Receiver role |
| 42 | 2 | Function flags |
| 44 | 4 | CBPIR ABI flags |
| 48 | 1 | Declared guarantee mask |
| 49 | 1 | Positive effect marker mask |
| 50 | 2 | `effects_of` formal parameter mask |
| 52 | 2 | Generic binder count |
| 54 | 2 | Parameter count |
| 56 | 2 | Bound count |
| 58 | 2 | Reserved zero |

The fixed prefix is 60 bytes.

The tail is:

```text
generic_binders[generic_count] : Binder
parameters[parameter_count]    : Param
bounds[bound_count]            : Bound
error_type                     : T?
declaration_attributes         : V(Attribute)
location                       : O(SourceLoc)
```

```text
Attribute =
    canonical_name:S
    arguments:V(R(4))
```

Calling convention tags are 0 Kova, 1 C, 2 system, 3 wasm import.

Receiver role tags are 0 none, 1 shared self, 2 mutable self, 3 moved self, 4 static.

Function flags:

| Bit | Meaning |
|---:|---|
| 0 | Public |
| 1 | Extern |
| 2 | Variadic |
| 3 | Generic |
| 4 | Comptime callable |
| 5 | Unsafe |
| 6 | Ghost |
| 7 | Must use |
| 8 | Effect-polymorphic |
| 9 | Trait requirement |
| 10–15 | Reserved |

`effects_of` bits must refer to existing callable parameters within the first 16 positions and respect non-escape restrictions.

The current `ExportedFunc` fields appear at `compiler/kova_hir_pool.kova:2340-2356`. V2 removes textual role prefixes, string-pool ranges and embedded template offsets.

## 5.11 `BorrowProjections` — section 7

Fixed prefix:

| Offset | Bytes | Field |
|---:|---:|---|
| 0 | 32 | Subject stable definition key |
| 32 | 1 | Return origin kind |
| 33 | 1 | `captures_known:B` |
| 34 | 1 | Exit/drop mask |
| 35 | 1 | Precondition mask |
| 36 | 2 | Unknown flags |
| 38 | 2 | Source parameter ordinal or `0xffff` |
| 40 | 1 | Invalidation mask |
| 41 | 1 | Suspension requirement mask |
| 42 | 2 | Parameter count |
| 44 | 32 | Defining package key |
| 76 | 32 | Defining symbol key |

Fixed prefix length is 108 bytes.

Tail:

```text
return_path:V(PublicPathStep)
parameter_roles[parameter_count]:u8
parameter_facts[parameter_count]:ValueFact
return_fact:ValueFact
conditional_sources:O(ConditionalSources)
captures:V(Capture)
handoff_parameters:V(u16)
cleanup:V(CleanupObligation)
lifecycle:Lifecycle
```

```text
ValueFact =
    known_capabilities:u64
    granted_capabilities:u64
    storage:u8
    access:u8
    keepalive:u8
    provenance:u8
    permission:u8
    init_state:u8
    uniqueness:u8
    flags:u8
    interval:O(Interval)
    layout_witness:O(LayoutWitness)

Interval =
    source_parameter:u16
    path:V(PublicPathStep)
    low:i64
    high:i64

LayoutWitness =
    size:O(u64)
    alignment:O(u32)
    repr_c:Tri
    in_bounds:B
    aligned:B
    bit_valid:B
    frozen_backing:B

ConditionalSources =
    condition_parameter:u16
    true_sources:V(u16)
    false_sources:V(u16)

Capture =
    field_name:S
    field_known:B
    origin_kind:u8
    source_parameter:u16
    call_permission:u8
    invalidation_mask:u8
    release_owner:u8
    flags:u8
    public_path:V(PublicPathStep)

CleanupObligation =
    responsibility:u8
    exit_mask:u8
    flags:u16
    parameter:u16
    order:u16
    destructor:R?(3)
    path:V(PublicPathStep)

Lifecycle =
    initialized_prefix:O(u64)
    frozen:Tri
    cleanup_edges:u8
    cancel_quiescent:Tri
    requires_pin:B
    requires_external_write_settlement:B
    requires_explicit_quiesce:B
```

The `ValueFact` flags are bit 0 self-reference, bit 1 ABI-by-pointer, bit 2 generation check required, bit 3 non-invalidation window required. Remaining bits are zero.

Capture flags are bit 0 suspendable lease, bit 1 Send, bit 2 escaping and bit 3 pinned. Cleanup flags are bit 0 conditional initialization, bit 1 LIFO, bit 2 external pin settlement and bit 3 explicit quiescence.

Cleanup responsibility uses the existing release-owner tags.

Suspension requirement bits:

| Bit | Requirement |
|---:|---|
| 0 | Live backing |
| 1 | Non-invalidation window |
| 2 | Suspendable lease |
| 3 | Send across migration |
| 4 | Task-scope barrier |
| 5 | Pinned backing |
| 6 | No argument replay |
| 7 | Reserved |

Reuse the explicit existing numeric assignments from `compiler/hir_facts/fact_contract.kova:395-461` for parameter roles, return origins, invalidation, capture permissions, release owners, preconditions, exits and unknown flags.

Storage, access, keepalive, provenance, permission, initialization and uniqueness tags follow the declaration order at `compiler/hir_facts/fact_contract.kova:119-165,208-233`, starting at zero. Freeze those assignments in the new wire schema.

### Mandatory validation

- Parameter roles and source ordinals must fit the signature.
- The condition parameter cannot also be a returned source.
- Source sets are sorted and duplicate-free.
- A by-value local snapshot cannot become a borrowed return.
- `granted_capabilities & ~known_capabilities == 0`.
- `precondition_mask & ~31 == 0`.
- `exit_drop_mask & ~15 == 0`.
- `invalidation_mask & ~127 == 0`.
- Unknown flags outside the assigned mask are rejected.
- The legacy-format unknown bit is forbidden in schema 2.
- A missing cleanup or capture fact cannot grant an optimization.
- Serialized raw primitive authority is forbidden.

The existing conservative call checks at `compiler/hir_facts/fact_wire.kova:422-525` and derived-view validation at `compiler/hir_facts/borrow_views.kova:951-994` remain the semantic reference.

## 5.12 `EffectFacts` — section 8

| Offset | Bytes | Field |
|---:|---:|---|
| 0 | 32 | Stable definition or instance identity |
| 32 | 1 | Inferred may-effect mask |
| 33 | 1 | Unknown effect mask |
| 34 | 1 | Declared guarantee mask |
| 35 | 1 | Declared positive mask |
| 36 | 2 | `effects_of` formal mask |
| 38 | 2 | I/O callback dependency mask |
| 40 | 2 | Global mutation callback dependency mask |
| 42 | 2 | Allocation callback dependency mask |
| 44 | 2 | Suspension callback dependency mask |
| 46 | 2 | Panic callback dependency mask |
| 48 | 1 | `may_block:Tri` |
| 49 | 1 | `trap_free:Tri` |
| 50 | 2 | Reserved zero |

Tail:

```text
allocation_upper_bound:O(u64)
copy_bytes_upper_bound:O(u64)
scoped_mut_parameters:V(u16)
effect_policy_version:u32
```

Five-bit assignments:

| Bit | May effect | Guarantee |
|---:|---|---|
| 0 | I/O | No I/O |
| 1 | Global mutation | No global mutation |
| 2 | Heap allocation | No allocation |
| 3 | Cooperative suspension | No suspension |
| 4 | Panic or modeled trap | No panic |

`@pure` sets guarantee bits 0 and 1.

Unknown bits are conservatively treated as may-effects when checking guarantees.

All upper mask bits are zero.

These definitions correspond to `compiler/kova_hir_model.kova:33-60` and `docs/architecture/effects-5d-coverage.md:10-30`.

## 5.13 `ImplRecords` — section 10

| Offset | Bytes | Field |
|---:|---:|---|
| 0 | 32 | Stable impl identity |
| 32 | 32 | Defining package identity |
| 64 | 2 | `trait:R?(9)` |
| 66 | 2 | `receiver:T` |
| 68 | 32 | Receiver-head digest |
| 100 | 1 | Polarity |
| 101 | 1 | Impl flags |
| 102 | 2 | Generic binder count |
| 104 | 2 | Trait argument count |
| 106 | 2 | Bound count |
| 108 | 2 | Associated type count |
| 110 | 2 | Method count |

Fixed prefix length is 112 bytes.

Tail:

```text
binders[generic_count]:Binder
trait_arguments[trait_argument_count]:T
bounds[bound_count]:Bound
associated_types[associated_count]:Assoc
methods[method_count]:R(3)
associated_constants:V(AssociatedConstant)
coherence_domain:D
specialization_priority:u32
```

```text
AssociatedConstant =
    name:S
    value:R(4)
```

Polarity is 0 positive, 1 negative. Reject negative impls if the active language feature set does not support them.

Impl flags designate inherent, no-suspend, sealed and specialization in bits 0–3.

The receiver-head digest is recomputed from the receiver type. The reader verifies that it matches the index bucket.

Associated assignments and method identities are sorted by stable identity.

The existing impl row at `compiler/kova_hir_pool.kova:2366-2378` provides the underlying trait, target, generic and associated-binding concepts.

## 5.14 `GenericTemplates` — section 11

| Offset | Bytes | Field |
|---:|---:|---|
| 0 | 32 | Template definition identity |
| 32 | 2 | `signature:R(3)` |
| 34 | 2 | Tree encoding version, 1 |
| 36 | 4 | Template flags |
| 40 | 32 | `TemplateDigest` |
| 72 | 4 | Root node ordinal |
| 76 | 4 | Node count |
| 80 | 4 | Operand count |
| 84 | 4 | Free binding count |
| 88 | 4 | Local binder count |
| 92 | 4 | Reserved zero |

Fixed prefix length is 96 bytes.

Tail:

```text
nodes[node_count]:TemplateNode
operands[operand_count]:TemplateOperand
free_bindings[free_binding_count]:FreeBinding
local_binders[local_binder_count]:LocalBinder
constants:V(R(4))
constraints:V(Bound)
effect_substitutions:V(EffectSubstitution)
```

```text
TemplateNode =
    ast_kind:u16
    flags:u16
    operand_start:u32
    operand_count:u32
    result_type:T?
    reserved:u16

TemplateOperand =
    kind:u8
    flags:u8
    reserved:u16
    value:u32

FreeBinding =
    defining_package:D
    defining_definition:D
    kind:u8
    reserved:u8
    reference:u16

LocalBinder =
    parent_scope:u32
    lexical_ordinal:u32
    name:S?
    type:T?
    flags:u32

EffectSubstitution =
    formal_parameter:u16
    callback_argument:u16
    dimension_mask:u8
    reserved:u8
```

`TemplateNode` is 16 bytes. `TemplateOperand` is 8 bytes. `FreeBinding` is 68 bytes. `LocalBinder` is 16 bytes.

Operand kinds:

| Tag | `value` interpretation |
|---:|---|
| 0 | Empty operand, value zero |
| 1 | Earlier child-node ordinal |
| 2 | Unsigned scalar |
| 3 | String relocation ordinal |
| 4 | Type relocation ordinal |
| 5 | Constant relocation ordinal |
| 6 | Local binder ordinal |
| 7 | Free-binding ordinal |
| 8 | Generic parameter ordinal |
| 9 | Token/operator kind |
| 10 | Boolean, 0 or 1 |

The tree uses the pinned syntax node and flag assignments in `compiler/kova_syntax_arena.kova:30-183`. It introduces an explicit operand-kind classification for each legal node kind.

The implementation must generate or maintain a closed node-schema table specifying the legal operand sequence, flags and arity for every accepted node kind. Unknown node kinds, recovery nodes, invalid operand kinds and missing node-schema entries reject the artifact.

The existing `AstNode` and `AstArena` representation is visible at `compiler/kova_syntax_arena.kova:204-242`. Its session IDs, source spans, raw `extra` indices and string-table positions cannot be serialized directly.

Canonical encoding rules:

1. Visit the template root in semantic child order.
2. Emit child nodes before parents.
3. Number local binders by lexical introduction order.
4. Number free bindings by sorted stable defining identities.
5. Encode free references through the binding table.
6. Encode constants through typed constant records.
7. Keep source information in separate debug records.
8. Validate all ordinal ranges and operand sequences.
9. Recompute the template digest from decoded canonical content.
10. Require the root to reach every emitted node.

A generic template can address private implementation dependencies through non-public relocation targets. Those targets do not acquire public name-index entries.

Instantiation consumes the decoded tree directly. It cannot reconstruct declaration strings and invoke the parser.

## 5.15 Remaining section payloads

The following assignments complete the schema.

### Section 0 — `Strings`

```text
utf8:Bytes
```

`reloc_count` is zero. Strings are unique, sorted by UTF-8 bytes, and validated as UTF-8. Arbitrary byte literals use `Constants`.

### Section 1 — `NominalDefs`

```text
identity:D
name:S
kind:u8
visibility:u8
repr:u8
evolution:u8
semantic_flags:u32
requested_alignment:u32
binders:V(Binder)
fields:V(Field)
variants:V(Variant)
checked_construction_heads:V(D)
location:O(SourceLoc)
```

```text
Field =
    name:S
    type:T
    visibility:u8
    flags:u8
    reserved:u16
    alignment:u32
    cbpir_flags:u32
    default_value:R?(4)
    default_expression:R?(11)
    location:O(SourceLoc)

Variant =
    name:S
    tag:u32
    payload_kind:u8
    fields:V(Field)
```

Nominal kinds are struct, enum and alias in that order, starting at zero. Representation is native, C, packed or transparent. Evolution is open, closed, private-closed, staged or builtin-closed. It must be explicitly present.

The evolution rules originate at `compiler/kova_hir_pool.kova:248-263`. Ghost-field metadata and literal kinds must survive export, as documented in `compiler/kova_query_cache.kova:20-28`.

### Section 2 — `StructuralTypes`

```text
identity:D
kind:u8
flags:u8
tag_bits:u16
nominal:R?(1)
trait:R?(9)
generic_binder:u32
array_length:R?(4)
arguments:V(T)
parameter_modes:V(u8)
callable_effects:u8
callback_capabilities:u8
reserved:u16
```

Use the explicit `HIR_TY_*` type constructor assignments at `compiler/kova_hir_pool.kova:177-224`, frozen for this epoch.

Reject invalid, unknown, inference-variable and internal-error types.

Nominal recursion passes through `NominalDefs` identity. Structural type rows cannot form unguarded structural cycles.

The unused binder ordinal is `0xffffffff`. The constructor-specific validator requires exact argument arity and rejects nonempty fields that do not belong to that constructor.

### Section 4 — `Constants`

```text
identity:D
type:T
kind:u8
flags:u8
reserved:u16
payload:Bytes
```

The payload is encoded by kind.

| Kind | Payload |
|---:|---|
| 0 | Empty unit |
| 1 | Boolean `u8` |
| 2 | Signed integer, width `u16` and fixed-width little-endian bits |
| 3 | Unsigned integer, width `u16` and fixed-width little-endian bits |
| 4 | Float, width `u16` and IEEE bits |
| 5 | Unicode scalar `u32` |
| 6 | String relocation `u16` |
| 7 | Raw literal bytes |
| 8 | Aggregate `V(R(4))` |
| 9 | Enum discriminant `u32` followed by `V(R(4))` |
| 10 | Unevaluated constant expression `R(11)` |

Flags are zero in schema 2.

This preserves signedness, wide integers and literal-kind distinctions represented in `compiler/kova_hir_pool.kova:2380-2390`.

### Section 5 — `LayoutFacts`

```text
identity:D
type:T
repr:u8
abi_class:u8
size:u64
alignment:u32
stride:u64
field_layouts:V(FieldLayout)
variant_layouts:V(VariantLayout)
padding:V(Padding)
tag_strategy:u8
tag_offset:u64
tag_width:u16
niche:O(Niche)
layout_digest:D
```

```text
FieldLayout =
    field_ordinal:u32
    offset:u64
    size:u64
    alignment:u32
    layout_identity:D
    physical:B

VariantLayout =
    discriminant:u32
    payload_offset:u64
    fields:V(FieldLayout)

Padding =
    offset:u64
    bytes:u64

Niche =
    offset:u64
    width:u16
    first_invalid:u128
    count:u128
```

ABI classes are 0 ignore, 1 scalar, 2 scalar pair, 3 direct aggregate, 4 indirect, 5 target-specific aggregate. Target-specific details are carried by the target ABI fingerprint and codegen summary.

Tag strategies are 0 none, 1 explicit and 2 niche.

### Section 6 — `OwnershipFacts`

```text
identity:D
defining_package:D
defining_symbol:D
copy_cap:u8
clone_kind:u8
passing_mode:u8
flags:u8
value_parameter_mask:u64
send_direct_mask:u64
send_via_sync_mask:u64
capability_known:u64
capability_flags:u64
clone_bounds:V(Bound)
sensitive_parameters:V(u16)
semantic_digest:D
```

Flags assign unique, top-level Drop, hidden non-copy, complete evidence, must-consume, thread-bound and invariant-seal to bits 0–6.

The vector of sensitive parameters is authoritative for binders beyond 64. The legacy-width masks must match its representable subset.

Copy, clone and passing tags preserve the assignments at `compiler/hir_facts/fact_contract.kova:507-521`.

### Section 9 — `TraitDefs`

```text
identity:D
name:S
visibility:u8
flags:u8
binders:V(Binder)
parents:V(R(9))
methods:V(R(3))
associated_types:V(Assoc)
associated_constants:V(AssociatedConstant)
bounds:V(Bound)
```

Trait flags assign sealed and object-safe to bits 0 and 1.

### Section 12 — `PublicComptime`

```text
identity:D
callable:R(3)
template:R?(11)
result:R?(4)
invocation_kind:u8
fuel_schedule_version:u32
argument_digest:D
read_set:V(CtReadRow)
policy_digest:D
```

```text
CtReadRow =
    kind:u16
    sub_kind:u32
    target_identity:D
    present:B
    value_digest:O(D)
```

`present` must equal the presence of `value_digest`. A negative observation carries no fabricated numeric digest.

### Section 13 — `ContractMeta`

```text
identity:D
subject:D
kind:u8
visibility:u8
flags:u16
normalized_formula:Bytes
referenced_definitions:V(D)
referenced_constants:V(R(4))
assumptions:V(D)
contract_digest:D
```

`normalized_formula` uses the node and operand grammar from Section 5.14 with a contract-specific permitted node set, lexical binder ordinals and explicit logical operator tags.

Contract kinds are requires, ensures, invariant, frame, decreases and ghost predicate, starting at zero. Contract flags designate public-visible and runtime-enforced clauses.

No proof authority, live manager token or successful solver result is serialized here.

### Section 14 — `ReexportsVisibility`

```text
identity:D
declaring_package:D
declaring_scope:D
name:S
visibility:u8
route_kind:u8
target_section:u8
flags:u8
target_reference:u16
defining_package:D
defining_symbol:D
access_domains:V(D)
feature_predicate:O(D)
location:O(SourceLoc)
```

Visibility tags are private, package, public and restricted.

Route kinds are direct, explicit reexport, namespace alias and wildcard.

`target_reference` is a relocation ordinal. Its relocation section must match `target_section`. Namespace-only routes may use `0xffff` and require a separately resolved package identity.

The resolver preserves path-local shadowing and ambiguity behavior represented at `compiler/kova_hir_resolve_exports.kova:4030-4054`.

### Section 15 — `CodegenSummaryRefs`

```text
identity:D
symbol:S
abi_fingerprint:D
codegen_digest:D
debug_digest:D
proof_consumption_digest:D
summary_content_digest:D
object_content_digest:O(D)
root_mask:u32
edges:V(SummaryEdge)
instance_requests:V(D)
```

```text
SummaryEdge =
    kind:u8
    target_package:D
    target_definition:D
    required_abi:D
```

Edge kinds and corresponding root-mask bit positions cover ordinary calls, exports, tests, observation descriptors, vtable targets, TLS destructors, coroutine helpers, address-taken functions, closures, spawned functions and runtime helpers.

A referenced object is reused only through its independently validated action manifest.

---

# 6. Lazy export reader, ownership and security

## 6.1 In-memory view API

```kova
pub enum ExportBacking {
    Island(PinId),
    Artifact(PinId),
}

pub struct ElementRef {
    pub package: PkgId,
    pub section: u8,
    pub index: u32,
}

pub struct LookupRange {
    pub first: u32,
    pub count: u32,
}

pub struct ByteRange {
    pub offset: u32,
    pub bytes: u32,
}

pub struct RecordView {
    pub element: ElementRef,
    pub relocations: ByteRange,
    pub payload: ByteRange,
    pub backing_generation: u64,
}

pub struct FnSignatureView {
    pub record: RecordView,
}

pub struct StructuralTypeView {
    pub record: RecordView,
}

pub struct BorrowProjectionView {
    pub record: RecordView,
}

pub struct EffectFactsView {
    pub record: RecordView,
}

pub struct GenericTemplateView {
    pub record: RecordView,
}

pub enum ExportError {
    BadMagic,
    WrongSchema,
    WrongEpoch,
    IdentityMismatch,
    IntegrityMismatch,
    Truncated,
    Overflow,
    InvalidDirectory,
    InvalidOffset,
    InvalidLookup,
    InvalidReference,
    InvalidRecord,
    InvalidProvenance,
    MissingDependency,
    ResourceLimit,
}

@unique
pub struct PkgExportView {
    pub package: PkgId,
    pub backing: ExportBacking,
    pub generation: u64,
    pub header: Kqex2Header,
    pub sections: [16]SectionDirectoryEntry,
}
```

The following signatures specify the public module API.

```kova
pub fn lookup_name(
    view: PkgExportView,
    namespace: []u8,
    name: []u8
) -> Result[LookupRange, ExportError]

pub fn lookup_element(
    view: PkgExportView,
    section: u8,
    identity: Digest
) -> Result[ElementRef, ExportError]

pub fn load_sig(
    view: PkgExportView,
    element: ElementRef
) -> Result[FnSignatureView, ExportError]

pub fn load_type(
    view: PkgExportView,
    element: ElementRef
) -> Result[StructuralTypeView, ExportError]

pub fn load_borrow_proj(
    view: PkgExportView,
    element: ElementRef
) -> Result[BorrowProjectionView, ExportError]

pub fn load_effects(
    view: PkgExportView,
    element: ElementRef
) -> Result[EffectFactsView, ExportError]

pub fn load_template(
    view: PkgExportView,
    element: ElementRef
) -> Result[GenericTemplateView, ExportError]

pub fn lookup_impls(
    view: PkgExportView,
    key: ImplBucketKey
) -> Result[LookupRange, ExportError]
```

Implement the additional section loaders using the same contract.

A returned `RecordView` carries offsets and a generation. Every accessor borrows the owning `PkgExportView`, validates the generation and obtains a bounded byte slice.

A record view by itself cannot keep a mapping alive or dereference an address.

### Backing ownership

`Island(PinId)` references an externally owned `FrozenIsland` containing immutable rows or bytes. `Artifact(PinId)` references an externally owned `ArtifactLease`.

`PkgExportView` releases the pin through its `Drop` implementation.

Keep file descriptors and other RAII objects outside the frozen island root. The lifetime restriction is explicitly documented in `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:29-33`.

## 6.2 Checked decoder kernels

The following representative kernel uses ordinary Kova borrowed slices and performs no allocation.

```kova
@pure
@no_alloc
@no_suspend
pub fn kqx_read_u32(
    bytes: []u8,
    at: i64
) -> Result[u32, ExportError] {
    let n = bytes.len()

    if at < 0 || at > n {
        return Err(ExportError.Truncated)
    }
    if n - at < 4 {
        return Err(ExportError.Truncated)
    }

    let a = builtin.to[u32](bytes[at])
    let b = builtin.to[u32](bytes[at + 1])
    let c = builtin.to[u32](bytes[at + 2])
    let d = builtin.to[u32](bytes[at + 3])

    return Ok(a | (b << 8) | (c << 16) | (d << 24))
}
```

The checked table-range kernel avoids multiplication overflow.

```kova
@pure
@no_alloc
@no_suspend
pub fn kqx_table_end(
    start: u64,
    count: u64,
    stride: u64,
    limit: u64
) -> Result[u64, ExportError] {
    if start > limit {
        return Err(ExportError.InvalidOffset)
    }
    if stride == 0 {
        return Err(ExportError.InvalidRecord)
    }

    let available = limit - start

    if count > available / stride {
        return Err(ExportError.Overflow)
    }

    return Ok(start + count * stride)
}
```

A dense element lookup kernel uses the validated directory.

```kova
@pure
@no_alloc
@no_suspend
pub fn kqx_element_range(
    bytes: []u8,
    dir: SectionDirectoryEntry,
    index: u32
) -> Result[ByteRange, ExportError] {
    if index >= dir.element_count {
        return Err(ExportError.InvalidOffset)
    }

    let base = builtin.to[i64](dir.end_offsets_offset)
    let i = builtin.to[i64](index)
    let end = kqx_read_u32(bytes, base + i * 4)?

    let mut start: u32 = 0
    if index > 0 {
        start = kqx_read_u32(bytes, base + (i - 1) * 4)?
    }

    if end <= start || end > dir.data_bytes {
        return Err(ExportError.InvalidOffset)
    }

    if end - start < 4 {
        return Err(ExportError.InvalidRecord)
    }

    let absolute = builtin.to[u64](dir.data_offset)
                 + builtin.to[u64](start)

    let limit = builtin.to[u64](bytes.len())

    if absolute > limit {
        return Err(ExportError.InvalidOffset)
    }

    if builtin.to[u64](end - start) > limit - absolute {
        return Err(ExportError.Truncated)
    }

    return Ok(ByteRange {
        offset: builtin.truncate[u32](absolute),
        bytes: end - start,
    })
}
```

The last narrowing conversion relies on the validated maximum artifact size precondition.

Implement equivalent kernels for `u8`, `u16`, `u64`, `u128`, fixed digests, vector bounds, optional values, relocation resolution, binary search and UTF-8 range validation.

Allocation-capable operations such as interning, creating a semantic object or collecting decoded vectors run outside these kernels.

### Kernel proof obligations

For a decoder accepting `(base, length, cursor, count, stride)`:

```text
0 <= cursor <= length

count <= (length - cursor) / stride

therefore

cursor + count × stride <= length
```

Every indexed byte read is preceded by a proof that its maximum offset is within the supplied slice.

The division kernel checks `stride > 0` explicitly. It cannot rely solely on a `@no_panic` annotation, given the documented coverage caveats in `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:34-35`.

The checked arithmetic at `compiler/kova_query_dag.kova:584-597` provides an existing local precedent.

## 6.3 Open-time and lazy validation

### Open-time validation

Perform in this order.

1. Check minimum length and maximum artifact size.
2. Check magic, schema, header size, epoch and reserved fields.
3. Check exact file length.
4. Compare compiler, target, features, package and expected action identities.
5. Verify the full integrity digest.
6. Verify the external CAS content identity.
7. Validate the directory and all layout equations.
8. Validate package-table ordering and independent package bindings.
9. Validate end-offset monotonicity and range containment.
10. Validate name-index ordering, key ranges, target section/index bounds and primary-key uniqueness.
11. Publish a read-only view.

Open-time validation may scan metadata and hash bytes. It cannot allocate or materialize every exported semantic object.

### Lazy element validation

On the first selected record demand:

1. Locate its bounded element range.
2. Validate relocation header and table length.
3. Validate referenced section kinds and package bindings.
4. Validate the fixed prefix.
5. Walk each counted tail using the checked cursor.
6. Validate constructor-specific invariants.
7. Require exact payload exhaustion.
8. Recompute and compare the semantic record's expected identity.
9. Intern or freeze the resulting immutable record.
10. Publish the decoded record in the sparse payload cache.

The decoded-element cache key is:

```text
(artifact_content_digest, section, element_index)
```

Its payload lifetime belongs to the query memory manager.

A record requiring expansion of another type or fact issues an independent query demand. Loading a function signature cannot recursively decode all templates or imported functions.

## 6.4 Trust and manager provenance

The current compiler explicitly identifies `verified_std_mem` as query-local source evidence in `compiler/kova_hir_pool.kova:2392-2397`. Manager implementation evidence is session-local at `compiler/kova_hir_pool.kova:454-456`.

Preserve and strengthen those boundaries.

The following values have **no wire representation**:

```text
verified_std_mem
verified_packages
trusted SDK source authorization
manager trait authorization
manager implementation authorization
ManagerProviderAuthority
live proof admission token
one-shot proof consumption token
raw memory primitive authority
```

A package claiming to be `std.mem` receives no additional rights.

The host computes trusted provenance from:

- Compiler-owned SDK identity.
- Resolved canonical source or independently validated distribution manifest.
- Expected package-resolution binding.
- Exact verified source or separately trusted artifact content identity.
- Applicable compiler and policy context.

The existing source-verification paths are `compiler/kova_query_graph.kova:399-439` and `compiler/kova_query_scan.kova:3547-3577`.

```kova
pub enum SourceAuthority {
    Untrusted,
    VerifiedSdk(PinId),
    VerifiedManager(PinId),
}
```

The payload behind a `PinId` in this ADT is created by the trusted host only.

BLAKE3 integrity detects accidental corruption and validates content against a previously established identity. A self-consistent digest supplied by an untrusted artifact cannot establish semantic provenance.

Untrusted external exports require an independently authorized content binding or revalidation from source before their semantic claims can be reused.

## 6.5 Failure behavior

| Failure | Action |
|---|---|
| Legacy `KQEX` or `.bmeta` input | Reject and rebuild from source |
| Wrong schema or semantic epoch | Cold rebuild |
| Compiler, target or feature mismatch | Cold rebuild |
| Wrong package or dependency binding | Reject candidate and cold rebuild |
| Invalid integrity digest | Quarantine artifact and cold rebuild |
| Bad index, offset, relocation or semantic record | Invalidate the artifact generation and restart affected work |
| Missing foreign package | Resolve independently or rebuild |
| Unsupported proof or trust claim | Remove authorization and retain checks |
| Source unavailable | Explicit incompatible/corrupt artifact diagnostic |

No branch invokes an old reader.

---

# 7. Kova-specific incremental soundness protocols

## 7.1 Five-dimensional effect SCC invalidation

### Local model

The effect lattice consists of five independent may-effect dimensions, identified in `docs/architecture/effects-5d-coverage.md:10-30`.

```kova
pub struct EffectSummary {
    pub may: u8,
    pub unknown: u8,
    pub guarantees: u8,
    pub positive: u8,
    pub effects_of: u16,
    pub callback_dependencies: [5]u16,
    pub may_block: u8,
    pub trap_free: u8,
}

pub struct EffectArc {
    pub caller: UnitKey,
    pub callee: UnitKey,
    pub site: Digest,
    pub callback_binding: Digest,
}

pub struct EffectSeed {
    pub unit: UnitKey,
    pub direct_may: u8,
    pub direct_unknown: u8,
    pub callback_dependencies: [5]u16,
}
```

Include ordinary calls, selected trait targets, generic instances, invoked closures, compiler-generated cleanup calls, destructors, coroutine helpers and known indirect targets.

Unknown calls contribute conservative may-effects for every dimension lacking a valid guarantee.

Preserve the separate `may_block` observation. Blocking FFI and cooperative suspension have different semantics, as recorded in `docs/architecture/effects-5d-coverage.md:65-73`.

### Transfer equation

For a function `f`:

```text
E(f) = Seed(f)
       ∪ ⋃ Transfer(callsite, E(callee))
```

The join is bitwise OR independently over the five may bits, five unknown bits and symbolic callback-dependency masks.

For a callback-dependent dimension `d`:

```text
Transfer_d(site, callee) =
    callee.direct_may_d
    OR ⋁ effect_d(actual_callback_i)
       for every i in callee.callback_dependencies[d]
```

An unresolved substituted callback contributes conservative unknown for that dimension.

Symbolic dependencies on caller formals propagate through the call site's formal-to-actual mapping.

### Graph update

For every changed `DefCallEdges(f)`:

```text
added   = new_edges(f) - old_edges(f)
removed = old_edges(f) - new_edges(f)
```

Handle each topology change.

**Edge addition `u → v`**

1. Resolve old condensation components `U` and `V`.
2. If they are identical, mark that component for a fresh solve.
3. If `V` cannot reach `U`, add the condensation edge.
4. Otherwise the new edge creates a cycle. The components in `reachable(V) ∩ reverse_reachable(U)` merge.
5. Recompute membership and rebuild incident condensation edges.

**Edge removal `u → v`**

1. If the edge crossed components, remove its condensation edge when its multiplicity becomes zero.
2. If the edge was internal to component `S`, run deterministic Tarjan SCC decomposition on the induced member graph of `S`.
3. Replace `S` with its newly determined components.
4. Rebuild incoming and outgoing condensation edges.
5. Mark every resulting component affected.

For a batch containing interacting additions, removals or definition deletion, compute the affected region over the union of old and new edges. Recompute Tarjan on the closed affected region. Include any component reached both from and back to that region.

A full deterministic Tarjan pass over the affected package's compact adjacency summaries is the mandatory fallback when incremental boundary closure is uncertain. This pass inspects edge summaries and performs zero body typechecking.

### Fresh-seed computation

```text
solve_effect_scc(S):

    for f in stable_member_order(S):
        result[f] = current_direct_seed(f)

        for each outgoing edge to a solved external SCC:
            result[f] |= transfer(edge, external_summary)

    queue = all members in stable order

    while queue is nonempty:
        f = pop_front(queue)
        next = current_direct_seed(f)

        for edge in canonical_outgoing_edges(f):
            next |= transfer(edge, current_summary(edge.callee))

        if next != result[f]:
            result[f] = next
            enqueue internal predecessors of f

    publish all member summaries atomically
```

Never initialize a new solve from a previous inferred effect mask.

Recompute the affected components in callee-before-caller order. Propagate to predecessor components only when a consumed member's `EffectDigest` changes or an outgoing binding changes.

### Diagnostics

After convergence, check each declared guarantee independently.

| Guarantee | Diagnostic |
|---|---|
| `@pure` | `E0209` |
| `@no_alloc` | `E0219` |
| `@no_suspend` | `E0971` |
| `@no_io` | `E0238` |
| `@no_panic` | `E0239` |

Select the earliest violating semantic site in canonical source order. Break equal-location witness ties by stable callee identity.

### Soundness proof

The effect domain is a finite product of Boolean lattices and finite callback masks. The transfer operation is monotone.

Starting from fresh direct contributions computes the least fixed point by ascending iteration.

Adding an edge introduces the required additional dependencies. Removing an edge or splitting an SCC discards previous inferred contributions. Therefore a disappeared sole effect source cannot leave a stale sticky bit.

The condensed graph is acyclic, so induction over its callee-first topological order establishes equivalence to a complete clean solve.

## 7.2 Recursive type layout

Build two edge classes.

```text
Strong containment
    physical struct field
    inline tuple member
    fixed array element
    inline enum payload

Indirect reference
    pointer
    reference
    slice backing pointer
    independently managed handle
```

`LayoutGraph` records strong containment separately from nominal references.

`LayoutScc` operates on concrete layout identities, including substituted type arguments and target ABI inputs.

Algorithm:

1. Resolve nominal identities without expanding their layouts.
2. Construct the strong containment graph.
3. Compute SCCs.
4. Reject a nontrivial strong-containment SCC or self-edge representing an infinitely sized type.
5. Treat indirect references using only their target-specific representation.
6. Compute finite layouts bottom-up using checked alignment and extent arithmetic.
7. Publish member layout fingerprints.
8. Propagate changes through reverse strong-containment edges.

Checked layout primitive:

```text
align_up(offset, alignment):

    require alignment > 0
    require power_of_two(alignment)
    require offset <= MAX - (alignment - 1)

    return (offset + alignment - 1) & ~(alignment - 1)
```

For a native aggregate, apply the selected target's representation rules. The canonical layout hashes the resulting physical decisions.

A change to an embedded root type propagates through all enclosing types even when their syntax and function signatures are unchanged.

## 7.3 Borrow projection and drop-quiescence propagation

The existing source-flow snapshots deliberately distinguish explicit cleanup coverage from full Drop and quiescence evidence at `compiler/hir_facts/function_snapshot.kova:1-4,61-80`.

V2 preserves that distinction.

### Local transfer construction

For each checked definition:

1. Build the CFG including normal, error, early-return, cancel, cleanup, loop and guard-failure edges.
2. Build canonical places and projections.
3. Compute initialized and moved state.
4. Compute live loans and invalidation events.
5. Identify return and capture provenance.
6. Compute suspension and migration constraints.
7. Derive cleanup obligations per exit.
8. Track pin, external-write and generation transitions.
9. Produce a local summary transfer function over callee summaries.

Relevant current implementations include:

- `compiler/hir_facts/lifetime_flow.kova:24-34,146-177,408-437`
- `compiler/hir_facts/borrow_views.kova:105-158,951-994,1091-1110`
- `compiler/hir_facts/drop_quiescence.kova:230-278`
- `compiler/hir_facts/cross_pkg_facts.kova:112-135`

### Recursive borrow summaries

Use a finite conservative lattice.

| Component | Join |
|---|---|
| Possible source parameters | Set union |
| Possible invalidations | Bitwise OR |
| Required preconditions | Set union |
| Possible captures | Set union |
| Required cleanup obligations | Set union |
| Unknown evidence | Bitwise OR |
| Guaranteed capabilities | Intersection over reachable alternatives |
| Guaranteed quiescence | Logical AND over reachable exits |
| Proven non-invalidation | Logical AND |
| Permission | Greatest safe common restriction |

Use bounded canonical projection paths. An unbounded recursive path is widened to an unknown path requiring conservative validation.

Recompute invalidated borrow SCCs from fresh transfer-function seeds. An incomplete solve yields explicit unknown evidence and blocks dependent optimizations.

### Returned view substitution

For a caller:

```text
r = f(a0, a1, ...)
```

If the result summary states `ParamBorrow(i)`:

```text
r.origin        = ai.origin
r.owner         = ai.owner
r.generation    = ai.generation
r.path          = compose(ai.path, summary.path)
r.invalidation  = ai.invalidation | summary.invalidation
r.keepalive     = intersect(ai.keepalive, summary.required_window)
r.permissions   = restrict(ai.permissions, summary.permissions)
```

A conditional source selects the proven branch where possible and otherwise retains the union.

If a result forwards an external projection, preserve the original external defining owner through wrappers.

Reject:

- Returning storage local to a copied parameter snapshot.
- Escaping a non-escaping capture.
- A projection into an invalid variant.
- A moved, dropped, reallocated or stale-generation owner.
- Unproven suspension or migration requirements.

The conditional-source distinction between an empty dependency set and unknown evidence is already explicit in `compiler/hir_facts/borrow_views.kova:140-157`.

### Cleanup and quiescence

A lifecycle summary may assert quiescence only if:

```text
active_pins == 0
AND active_external_writes == 0
AND unsettled_obligations == 0
AND required_explicit_quiesce_completed
```

A completed cancellation request alone is insufficient.

For each resource and reachable exit:

1. Establish initialized prefix.
2. Identify transfer or release owner.
3. Apply defers and destructors in valid order.
4. Settle external access.
5. Validate generation.
6. Permit disposal or reuse only after quiescence.

The combined suspension and lifecycle validation at `compiler/hir_facts/borrow_views.kova:1356-1368` remains an important semantic boundary.

### Propagation

A caller records:

```text
Projected(BorrowProjection(callee), Borrow)
Projected(DefEffects(callee), Effect)       when suspension matters
Projected(TypeOwnership(argument), Ownership)
```

If a callee changes its returned source from argument 0 to argument 1, its unchanged `SignatureDigest` cannot suppress caller borrow checking.

If cleanup changes without changing return provenance, `BorrowDigest` still changes.

### Soundness argument

Each public projection overapproximates possible invalidations and requirements, and underapproximates capabilities that may be granted.

Substitution preserves the original owner and generation. Any newly possible invalidation or missing guarantee changes the projection or produces conservative unknown.

Thus previously accepted escaping, suspended or cleanup-sensitive uses must be revalidated whenever the corresponding evidence weakens.

## 7.4 Generic specialization and shared ownership

### Instance identity

```text
InstanceKey =
    (
      StableDefKey,
      H("type-args", ordered_structural_types),
      H("ct-args", ordered_typed_constants),
      H("effect-args", ordered_concrete_effects),
      H("impl-evidence", ordered_selected_impl_identities_and_bindings),
      target_abi_identity
    )
```

The template body is deliberately absent from `InstanceKey`. Editing the body invalidates the existing instance's result through a dependency.

`Instantiate(I)` observes:

```text
GenericTemplate(def).TemplateDigest
DefSig(def).SignatureDigest
TypeLayout(argument types).LayoutDigest
TypeOwnership(argument types).OwnershipDigest
actual effect argument projections
selected impl bucket projections
selected associated type and constant values
comptime argument results
applicable contract requirements
```

Only applicable observations are recorded.

### Instantiation algorithm

1. Intern the complete stable instance descriptor.
2. Verify arity and generic bounds.
3. Load the template element.
4. Substitute type, comptime and effect arguments.
5. Resolve required impl evidence.
6. Validate substituted local constraints.
7. Build the concrete checked body.
8. Derive instance-specific call edges, effects, borrow results and cleanup.
9. Emit nested instance requests.
10. Publish the result under `Instantiate(I)`.

Recursive calls to the same instance receive a provisional identity inside the local expansion worklist. They do not recursively demand a currently computing `Instantiate(I)`.

### Deterministic ownership

Construct the reachable specialization closure from graph roots.

Maintain:

```text
requesters[I] = sorted set of eligible stable requesting packages
```

Choose the owner using:

```text
if defining_package(I) is present in the build
   and can emit this specialization:
       owner = defining_package(I)
else:
       owner = lexicographically_minimum(requesters[I])
```

An eligible owner must have the same target, compatible codegen policy and authority to materialize the template.

The symbol is independent of the owner choice.

```text
symbol(I) =
    "__kova_mono_" || lowercase_hex(H("mono-symbol", InstanceKey))
```

All other CGUs emit an external reference.

When the requester set changes:

- Recompute `InstanceOwner(I)`.
- If unchanged, cut off.
- If changed, invalidate the previous and new owning CGU plans.
- Update import edges and object membership.
- Ensure exactly one owning definition reaches the linker.

Worker completion order and first requester arrival cannot determine ownership.

## 7.5 Coherence and negative lookup dependencies

### Index construction

Store independent impl buckets under:

```text
(TraitKey, ReceiverHead, VisibilityDomain)
```

`ReceiverHead` is:

```text
nominal                    → stable nominal key
primitive                  → canonical primitive tag
tuple                      → tuple arity and constructor
array                      → array constructor
reference/pointer          → reference constructor
generic unconstrained head → wildcard head
```

Every concrete lookup consults the applicable exact head and wildcard buckets.

Traitless inherent methods use a dedicated inherent-method domain. This domain cannot collide with an actual trait identity.

### Candidate lookup

```text
lookup_method(receiver, name, scope):

    resolve receiver head

    probe inherent name bucket
    record the namespace observation

    probe applicable visible trait buckets
    record every consulted bucket

    if a consulted bucket has no matching candidate:
        record Negative(bucket, exact_lookup, absence_stamp)

    filter candidates using existing visibility and bounds

    resolve canonical candidate ordering

    return Unique, Ambiguous, or Missing
```

For fallback resolution, record each failed higher-priority search before recording the chosen lower-priority candidate.

For wildcard reexports:

1. Track the current path of package identities.
2. Preserve direct symbol shadowing.
3. Avoid revisiting a package already on the current path.
4. Allow revisiting that package through an independent sibling branch.
5. Preserve distinct defining identities.
6. Diagnose ambiguity when equally applicable providers remain.

This preserves the path-scoped behavior at `compiler/kova_hir_resolve_exports.kova:4030-4054`.

### Negative observation identity

```text
absence_stamp =
    H("absence",
      stable_lookup_descriptor,
      consulted_namespace_or_bucket_digest,
      visibility_policy_digest,
      binding_context_digest,
      false)
```

An impl addition changes the consulted bucket. A previously failed method lookup becomes red even if no existing function signature changed.

### Coherence validation

For each changed bucket:

1. Reconstruct the canonical candidate set.
2. Validate owner and orphan authority from the independently bound package graph.
3. Normalize binders.
4. Check candidate pairs for overlap using the existing trait constraint solver.
5. Resolve permitted specialization ordering.
6. Reject unresolved conflicting impls.
7. Verify foreign forwarded impl records against their actual defining artifact.
8. Publish the candidate set and ambiguity state atomically.

Recomputing coherence never grants authority based on a package's self-declared JSON or binary identity.

## 7.6 Comptime and CT-JIT read sets

The existing recorder already distinguishes `(dep_kind, sub_kind, target_id)` and explicit presence at `compiler/comptime/read_set.kova:1-37,48-83,96-104`.

Preserve that behavior while upgrading durable identities and digests.

```kova
pub struct StableCtRead {
    pub kind: u16,
    pub sub_kind: u32,
    pub target: Digest,
    pub present: bool,
    pub value: Option[Digest],
}
```

### Read mapping

| Existing CT dependency | Query observation |
|---|---|
| Struct layout | `TypeLayout.Layout` |
| Constant cell | `ConstValue` |
| Target ABI | Target input |
| Attribute | Attribute lookup, positive or negative |
| Query | Exact query projection |
| Type information | `TypeShape`, ownership or layout as consumed |
| AST node | Selected stable syntax-node input |
| Tokens | Selected token-range input |

These are the eight kinds exposed at `compiler/comptime/read_set.kova:22-29`.

### Semantic CT action identity

```text
CtActionKey =
    H("ct-action",
      invocation_kind,
      StableDefKey,
      BodyDigest,
      canonical_arguments,
      InstanceKey_if_applicable,
      target_identity,
      fuel_schedule_version,
      effective_semantic_limits,
      execution_policy_digest)
```

The legacy result-cache inputs at `compiler/comptime/result_cache.kova:45-76` provide an existing starting point.

### Read protocol

1. Pin the query revision.
2. Create a recorder for the invocation.
3. Route every world observation through a `CtRead` query.
4. Record explicit presence and full stable identity.
5. Merge repeated identical observations.
6. Mark contradictory observations as conflicted.
7. Retain the ordered execution trace for red-green verification.
8. Produce a separately sorted canonical read-set representation for persistence.
9. Validate the complete read set against the pinned world before commit.
10. Apply the normal query-ticket commit predicate.

Reject a record containing two inconsistent observations of the same `(kind, sub_kind, target)`.

Presence is independent of the numeric value. `Some(-1)` and absence remain distinct, preserving `compiler/comptime/read_set.kova:127-136,139-181`.

The current execution service already checks revision staleness and read-set conflicts before commit at `compiler/comptime/execution.kova:167-189`. V2 requires exact revision equality and coordinator authorization for the final publication.

### Declaration-stage restrictions

A declaration-producing CT invocation can read only:

- Its preceding expansion environment.
- Explicitly admitted declaration and constant inputs.
- Bound foreign package declarations.
- Permitted target and feature inputs.

A demand for a body result whose existence depends on the current expansion is a compilation cycle.

### Two independent caches

```text
Semantic result cache
    CtActionKey
    canonical read set
    typed semantic result
    fuel and depth consumption

Worker native code cache
    StableDefKey
    BodyDigest
    InstanceKey
    worker ISA and ABI
    fuel schedule
    code-generation policy
```

The query database can reuse only validated semantic outcomes.

Native addresses, executable pages and worker-local handles remain inside the isolated CT worker.

Preserve the isolated-service and scrubbed-arena requirements in `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:118-123`.

Cancellation, sandbox failure, conflicting reads, resource exhaustion and worker death cannot generate reusable semantic-success entries.

## 7.7 Contracts, proofs and PCO

### Proof environment

```kova
pub struct ProofEnvironmentKey {
    pub compiler: Digest,
    pub solver: Digest,
    pub solver_version: Digest,
    pub solver_options: Digest,
    pub encoding: Digest,
    pub target: Digest,
    pub layouts: Digest,
    pub source_closure: Digest,
    pub dependency_closure: Digest,
    pub trusted_ffi: Digest,
    pub manager_providers: Digest,
    pub contract_policy: Digest,
    pub unsafe_policy: Digest,
    pub quarantine_policy: Digest,
    pub canary_policy: Digest,
}
```

```text
ProofEnvDigest =
    H("proof-environment", all_ProofEnvironmentKey_fields)
```

This strengthens the context construction at `compiler/kova_query_graph.kova:2513-2530` and existing solver/compiler binding at `compiler/kova_query_graph.kova:2978-3006`.

### Obligation identity

```text
ObligationKey =
    H("proof-obligation",
      stable_unit_identity,
      structural_operation_path,
      operation_kind,
      normalized_verification_condition,
      ContractDigest,
      relevant_BodyDigest,
      ProofEnvDigest)
```

### Admission state model

```kova
pub enum ProofAdmission {
    Missing,
    Rejected,
    ReportOnly(Digest),
    ValidatedArtifact(Digest),
    LiveExact(PinId),
    Consumed(Digest),
}
```

`LiveExact(PinId)` references an independently validated proof session and operation-bound authority.

No conversion exists from `ReportOnly` to `LiveExact` without fresh authorized validation.

Required admission conditions:

- Exact proof kind.
- Complete coverage.
- Proven verdict.
- Consistent premises.
- Exact current environment.
- Matching structured operation and owning function.
- Current, independently verified provider authority.
- Applicable policy permits the optimization.
- No quarantine or mandatory runtime-check restriction.

Bounded checks and cached reports cannot authorize Manager-PCO.

### Build-wide PCO algorithm

Preserve the existing two-phase operation assignment and policy behavior at `compiler/kova_query_graph.kova:2606-2627,2780-2828`.

1. Collect proof obligations for the complete live build.
2. Establish the current proof environment.
3. Validate admitted operations.
4. Sort stable operation identities.
5. Assign operation IDs `1..N` before policy filtering.
6. Construct the complete operation dictionary.
7. Resolve every active quarantine entry.
8. If any required entry cannot be resolved, disable all elisions.
9. Publish per-unit decisions with their original operation IDs.
10. Validate every selected lowering site.
11. Consume live manager authorization exactly once.
12. Verify that physical lowering applied the decision to the intended site.

The existing lowering checks appear at `compiler/kova_query_graph.kova:2452-2486`.

Manager provenance must originate in independent provider evidence, consistent with `compiler/kova_query_graph.kova:3219-3237`.

### Cache-hit rule

A PCO-consuming object or final binary must validate its stored proof-consumption manifest against current admission before reuse.

A serialized proof digest alone cannot authorize reuse of a manager-elided artifact.

For the initial V2 implementation, manager-elided objects and final binaries are request-scoped unless fresh live admission has been established for the exact operation set.

When required authorization is missing:

```text
retain runtime check
OR
emit mandatory verification diagnostic
```

The choice follows the command's existing proof policy.

PCO absence is a recorded observation. Transitioning from no proof to an admitted proof, or reversing that transition, invalidates the relevant lowering result. The old paired proof-edge rule at `compiler/kova_query_graph.kova:2493-2510` must survive.

---

# 8. Scheduling, memory and backend integration

## 8.1 Query granularity and scheduling granularity

`DefId` remains the semantic execution unit.

The scheduler groups ready definition queries into finite work batches.

```kova
pub enum BatchKind {
    Parse,
    Declaration,
    Signature,
    Body,
    Borrow,
    Effect,
    Instantiate,
    Proof,
    Pir,
    Object,
}

pub struct ReadyJob {
    pub ticket: QueryTicket,
    pub entry: EntryId,
    pub package: PkgId,
    pub kind: BatchKind,
    pub estimated_cost: u32,
    pub estimated_scratch: u64,
}

pub struct BatchRange {
    pub first: u32,
    pub count: u32,
    pub scratch_grant: u64,
}
```

The existing worker pool is used through `std.task.native.native_workers` at `compiler/kova_query_dag.kova:33,1680-1693,2400-2411`.

`TaskScope` owns logical orchestration. Native workers execute finite CPU batches.

```text
RequestScope
  └── TaskScope
       ├── Query coordinator
       ├── Input acquisition
       ├── Ready-frontier dispatcher
       │    └── native_workers
       │         ├── WorkerSlot 0
       │         ├── WorkerSlot 1
       │         └── WorkerSlot N-1
       ├── Artifact I/O service
       ├── CT execution broker
       └── Proof supervisor
```

### Batch policy

Initial implementation parameters:

| Parameter | Initial setting |
|---|---:|
| Maximum body jobs per batch | 32 |
| Maximum signature jobs per batch | 128 |
| Maximum parse files per batch | 16 |
| Maximum simultaneous scratch grant per reference worker | 12 MiB |
| Expensive isolated job threshold | More than half the worker scratch grant |
| Ready queue ordering | Critical demand, provider phase, package key, definition key |

These are tunable scheduling parameters. Changing them cannot alter semantic hashes or diagnostic ordering.

### Scheduling algorithm

1. Collect ready jobs by provider phase.
2. Group compatible work by package and input locality.
3. Sort the frontier canonically.
4. Partition it into ranges respecting CPU and memory grants.
5. Dispatch finite ranges through native workers.
6. Publish completed per-query candidates through the coordinator.
7. Release dependent jobs as soon as their required observation becomes available.
8. Refill the frontier without a whole-package barrier.

When a worker encounters a missing dependency:

- Compute a readily executable local child inline using a distinct scratch frame, or
- Return a resumable logical continuation and release the worker slot.

A continuation cannot retain borrowed worker scratch across suspension.

The one-worker fallback uses the same provider registration, queue ordering and commit algorithm.

## 8.2 Memory tiers

The reference process budget follows `docs/architecture/compiler-v2-query-mem-blueprint.md:62-74`.

| Tier | Purpose | Soft | Hard |
|---|---|---:|---:|
| T0 | Host, snapshots and root accounting | 32 MiB | 48 MiB |
| T1 | Structural interning | 64 MiB | 96 MiB |
| T2 | Immutable artifacts and result payloads | 160 MiB | 224 MiB |
| T3 | Active query scratch | 64 MiB | 96 MiB |
| T4 | Worker retention and reusable tables | 32 MiB | 48 MiB |

The listed soft allocations total 352 MiB. Reserve the remaining 32 MiB of the blueprint's 384 MiB soft envelope for coordinator and transient publication overhead. The hard allocations total 512 MiB.

### Publication ownership

```text
worker scratch
    → validated compact result builder
    → exclusive Mutable Island
    → freeze
    → immutable published payload
    → consumer lease
    → last lease released
    → reclamation
```

No worker allocator, temporary source slice or borrowed upstream vector may escape into a published result.

New T3 scratch scopes explicitly select first-chunk-only retention.

Long-lived mutable hash tables and geometrically growing vectors use reclaimable storage. Segmented append-only builders compact once on publication.

## 8.3 Sparse imported state

A consumer maintains:

```text
resolved dependency bindings
    PkgId → immutable export-view lease

decoded declarations
    (PkgId, StableDefKey, Section) → immutable record handle

structural interning
    canonical type → TypeId

observed name and impl buckets
    lookup descriptor → result
```

There is no per-consumer vector of length `shared.pkg_count`.

For `P` packages, `E` actual package import edges and `U` distinct demanded export elements, the intended storage bound is:

```text
O(P + E + U + active_query_metadata)
```

The array initialization and eager copying at `compiler/kova_query_dag.kova:1300-1336` are prohibited.

The blueprint's evidence of 502,002 initialized lookup entries and 245,856 public function copies at 500 packages is recorded at `docs/architecture/compiler-v2-query-mem-blueprint.md:29`.

## 8.4 Summary-first backend planning

`CguPlanSummary` contains:

```text
stable definition and instance identities
canonical link symbols
body/codegen fingerprints
applicable ABI fingerprints
root masks
direct and indirect reachability edges
vtable and address-taken dependencies
closure and coroutine helper identities
TLS destructor dependencies
observation descriptor dependencies
specialization requests
proof consumption fingerprints
object content references
```

The blueprint requires summary-driven object probing at `docs/architecture/compiler-v2-query-mem-blueprint.md:90-92`.

Algorithm:

```text
build_graph(graph):

    summaries = demand required CguPlanSummary queries
    reachable = demand Reachability(graph)
    abi = demand AbiPlan(graph)
    partitions = demand CguPlan(graph)

    for partition in partitions:
        action = compute_object_action(partition, summaries, abi)

        if validated_object_cas_hit(action):
            attach object lease
        else:
            demand DefPir only for partition members
            validate PIR
            generate object
            commit object content and action mapping

    link = demand LinkPlan(graph)

    if validated_final_binary_hit(link):
        restore final binary
    else:
        execute linker
```

Object action identity:

```text
H("object-action",
  CguKey,
  ordered_unit_codegen_digests,
  consumed_abi_fingerprints,
  owner_assignments,
  proof_consumption_manifest,
  target_and_backend_configuration,
  applicable_debug_digests,
  compiler_backend_digest)
```

Link action identity:

```text
H("link-action",
  ordered_object_content_digests,
  runtime_archive_digests,
  entry_symbol,
  link_flags,
  target_link_configuration,
  linker_identity,
  required_proof_admission_manifest)
```

An object-cache hit cannot require PIR materialization or instruction-level reachability traversal.

---

# 9. Telemetry and migration

## 9.1 Exact execution counters

Replace the existing coarse `QueryStats` at `compiler/kova_query_model.kova:401-413`.

```kova
pub struct QueryStatsV2 {
    pub demands: u64,
    pub same_revision_hits: u64,
    pub green_verifications: u64,
    pub red_verifications: u64,
    pub provider_executions: u64,

    pub body_typecheck_executions: u64,
    pub borrow_check_executions: u64,
    pub effect_scc_executions: u64,
    pub effect_scc_members_solved: u64,
    pub layout_scc_executions: u64,
    pub generic_instantiations: u64,

    pub export_index_opens: u64,
    pub export_name_probes: u64,
    pub export_elements_decoded: u64,
    pub export_payload_bytes_decoded: u64,
    pub export_rows_copied: u64,
    pub merge_from_calls: u64,

    pub early_cutoff_hits: u64,
    pub projection_cutoffs: [13]u64,
    pub negative_edges_recorded: u64,
    pub negative_dep_invalidations: u64,

    pub payload_evictions: u64,
    pub payload_rehydrations: u64,
    pub payload_recomputations: u64,
    pub corrupt_artifacts_rejected: u64,

    pub singleflight_joins: u64,
    pub wait_cycles_detected: u64,
    pub cancellations_requested: u64,
    pub stale_commits_rejected: u64,

    pub ct_executions: u64,
    pub ct_readset_hits: u64,
    pub ct_negative_read_invalidations: u64,

    pub proof_admissions: u64,
    pub proof_rejections: u64,
    pub pco_elisions_consumed: u64,

    pub pir_materializations: u64,
    pub reachability_instruction_visits: u64,
    pub object_cas_hits: u64,
    pub object_cas_misses: u64,
    pub llvm_target_machines_created: u64,

    pub live_payload_leases: u64,
    pub live_worker_frames: u64,
    pub draining_workers: u64,
}
```

### Counter increment sites

| Counter | Exact event |
|---|---|
| `provider_executions` | Entering an actual provider body after admission |
| `body_typecheck_executions` | Entering the per-definition constraint/type-check engine |
| `borrow_check_executions` | Starting one unit's loan and ownership validation |
| `effect_scc_executions` | Starting a fresh SCC fixed-point solve |
| `export_elements_decoded` | A previously undecoded semantic element is materialized |
| `export_payload_bytes_decoded` | Actual size of each newly decoded element |
| `early_cutoff_hits` | A parent avoids execution after observing a recomputed child's unchanged selected value or projection |
| `projection_cutoffs[p]` | The selected projection responsible for that cutoff |
| `negative_edges_recorded` | First insertion of a distinct negative observation in a provider log |
| `negative_dep_invalidations` | A historical negative observation first fails validation |
| `payload_rehydrations` | An evicted payload is successfully restored from validated bytes |
| `payload_recomputations` | A missing green payload requires execution |
| `stale_commits_rejected` | A candidate fails ticket or revision validation |
| `pir_materializations` | An immutable PIR body is generated or decoded for backend use |
| `reachability_instruction_visits` | One instruction inspected for backend reachability discovery |
| `pco_elisions_consumed` | Physical lowering consumes validated live proof authorization |

Do not increment an execution counter when:

- A provider is merely scheduled.
- Metadata is verified.
- A body hash changes.
- A dependency becomes red.
- A job is cancelled before entry.
- An execution estimate is produced.

Actual started work counts even when it is later cancelled. Track cancelled work separately in the execution trace.

`merge_from_calls` and `export_rows_copied` are permanent zero-valued regression counters backed by a source-level forbidden-API check and a debug assertion at any attempted bulk import-materialization boundary.

Delete the old `rechecked_fns` metric, including its reporting propagation. It cannot be retained as an alias for the new execution counter.

The distinction addresses the existing post-lowering assignment at `compiler/kova_query_dag.kova:1165-1167`.

## 9.2 Execution trace

Qualification builds emit a bounded structured trace.

```text
revision
stable query identity
provider kind
phase
start ordinal
completion ordinal
outcome
actual provider-entered flag
old and new selected projection digests
first invalidating dependency
payload source
ticket generation
cancellation outcome
```

Worker identifiers are diagnostic fields only.

An automated parity harness must be able to establish which exact definition bodies executed. A total count of one without a matching definition identity is insufficient.

## 9.3 Migration checkpoints

The author mandate overrides the blueprint's compatibility-adapter migration strategy for this subsystem.

Develop on a breaking integration branch. Use the pinned compiler as an external differential reference where useful. The production executable contains one semantic engine.

| Checkpoint | Deliverable | Acceptance condition |
|---|---|---|
| Q01 | Canonical identity and projection contracts | Cross-worker deterministic key fixtures |
| Q02 | Query entry state machine and ordered dependency verification | Backdating, negative edges, cycle cases |
| Q03 | Coordinator, tickets and cancellation | Stale commits impossible under interleaving tests |
| Q04 | Parsed file outlines and stable definition inputs | Body-level identity survives unrelated edits |
| Q05 | Two-stage package declaration publication | No semantic backedge from Stage A |
| Q06 | KQX2 writer and checked cursor | Byte-level golden vectors and rejection corpus |
| Q07 | Lazy export reader and binary package resolution | No legacy cache or textual reconstruction |
| Q08 | Definition resolution and body type checking | One-body private edit executes exactly once |
| Q09 | Layout and ownership providers | Nested ABI and ownership differentials |
| Q10 | Effect and borrow SCC providers | Split, merge, removal and cleanup parity |
| Q11 | Generic, coherence and CT providers | Specialization, negative lookup and read-set parity |
| Q12 | Proof environment and live PCO admission | No stale proof-driven elision |
| Q13 | Summary-first CGU and link planning | All-hit backend performs zero PIR traversal |
| Q14 | Delete remaining coarse execution infrastructure and reporting | Forbidden-symbol audit passes |
| Q15 | Full qualification | All 19 mutations and B10 gates pass |

Each checkpoint is independently reviewable. Intermediate development commits may be built against dedicated provider fixtures. The final transition switches the production entry point once.

### Persistence cutover

Use a fresh cache namespace.

```text
query-v2/
    epoch-34/
        metadata/
        exports/
        payloads/
        summaries/
        objects/
        manifests/
```

The compiler does not migrate, open or reinterpret legacy package cache records.

Regenerate sysroot package exports as KQX2 modules. Foreign package metadata without a compatible source or authorized binary artifact requires an explicit rebuild.

---

# 10. Differential correctness qualification

## 10.1 Test harness

Each mutation starts from an independently reproducible fixture.

For base input `A` and mutation `B`:

```text
C_A = clean_build(A, empty_cache)
I_A = incremental_build(A, populated_cache)
I_B = incremental_build(B, cache_from_A)
C_B = clean_build(B, empty_cache)

require equivalent(I_A, C_A)
require equivalent(I_B, C_B)

I_A2 = incremental_build(A, cache_from_B)

require equivalent(I_A2, C_A)
```

The reverse mutation is mandatory. It catches sticky effects, stale negative lookups, uncleared proof facts and obsolete specialization ownership.

Run each fixture under:

- One worker.
- Two workers.
- Eight workers.
- A deterministic alternate ready-queue order.
- Warm process.
- Fresh process with persistent cache.
- Forced eviction before the incremental mutation.

Run target-dependent cases for every qualified target ABI. Include a 32-bit layout target and a 64-bit layout target.

### Differential oracle

Compare the following normalized products.

1. Exit status.
2. All semantic diagnostic codes, severity, canonical locations and notes.
3. Stable declaration and resolution identities.
4. All available projection digests.
5. Selected impl and instantiation sets.
6. Ownership and borrow summaries.
7. Effect summaries and SCC membership.
8. Layout and ABI fingerprints.
9. Cleanup and coroutine decisions.
10. Comptime outcomes and read sets.
11. Proof admission and actual runtime check decisions.
12. Canonical PIR where produced.
13. Reachability and CGU membership.
14. Object symbols, relocations and relevant ABI metadata.
15. Executable output and observable behavior.

Exclude timing, addresses, temporary paths and permitted nondeterministic container metadata.

For deterministic fixed toolchain modes, also require byte-identical artifacts.

## 10.2 Exact 19-mutation suite

The following cases define the required 19 mutations.

### M01 — Private leaf body

**Base**

```kova
fn secret_bias() -> i64 {
    return 3
}
```

**Mutation:** change `3` to `5`.

Expected:

- Exactly one body type-check execution, for `secret_bias`.
- `BodyDigest` and applicable `CodegenDigest` change.
- Public signature, borrow and effect summaries remain equal.
- No dependent body typecheck.
- Runtime result reflects the changed value.

### M02 — Trivia and source movement

Insert comments and blank lines before a public function.

Expected:

- Zero semantic body type-check executions.
- All semantic projections unchanged.
- `DebugDigest` changes where locations are emitted.
- Diagnostic locations and debug information match a clean build.
- Debug-disabled object reuse remains valid.

### M03 — Public signature and argument role

Change an exported function's second parameter from `i64` to `bool` while retaining an existing integer caller.

Expected:

- `SignatureDigest` changes.
- Relevant caller type checking executes.
- Incremental and clean builds report the same type error.
- Reverting the signature clears the diagnostic.

Include a parameter-mode subfixture switching shared borrow to `move`.

### M04 — Embedded root layout

Add `extra: i64` to the root pair, initialize it and preserve the existing function parameters.

Expected:

- Root and all physical embedding layouts change.
- Affected return ABI and caller layout fingerprints change.
- Unrelated bodies remain reusable.
- The independent B10 ABI oracle in Section 10.3 passes.

### M05 — Hidden ownership change

Replace a private copyable field of an exported wrapper with a unique, non-copyable resource whose target layout has the same size.

A downstream caller copies the wrapper twice.

Expected:

- `OwnershipDigest` changes.
- A previous successful copy becomes an ownership diagnostic.
- Size equality cannot suppress rechecking.
- Reverting restores the original ownership result.

### M06 — Returned-view provenance

Base provider returns a slice derived from parameter `a`. Mutate its implementation to return a slice derived from parameter `b` without changing the signature.

The caller invalidates `b` while continuing to use the returned view.

Expected:

- `SignatureDigest` unchanged.
- `BorrowDigest` changes.
- Caller's loan validation executes.
- The previously valid use is rejected.

### M07 — Drop and cancellation quiescence

A resource-holding function initially settles an external write and releases its pin along normal, error and cancellation exits.

Remove settlement from the cancellation path.

Expected:

- Cleanup and `BorrowDigest` change.
- Cancellation-sensitive consumers become invalid.
- No reuse of pinned storage is authorized.
- The old cleanup plan cannot survive.

Run the reverse mutation with a late completion witness.

### M08 — Recursive effect seed addition and removal

Create:

```text
a → b → c → a
outer → a
```

Declare `outer` as `@no_io`. Initially none of the recursive functions performs I/O.

Add `println(...)` to `c`.

Expected:

- All three recursive members acquire the I/O effect.
- `outer` reports `E0238`.
- Removing the sole I/O seed clears the effect from every member.
- No unchanged recursive body is typechecked solely because the inferred effect changed.

### M09 — SCC split and merge

Base graph:

```text
a → b
b → a
a → io_source
```

Remove `b → a`.

Expected:

- The two-member SCC splits.
- `b` loses the inherited I/O effect.
- `a` retains it.
- Restoring the edge merges the SCC and restores the effect.

Require the SCC-membership oracle and effect-summary oracle.

### M10 — Effect-polymorphic callback substitution

A higher-order function has `@effects_of(cb)` and initially receives a pure, non-suspending callback.

Replace the callback with one that suspends or performs I/O.

Expected:

- Applicable symbolic callback dependency is re-evaluated.
- The instantiated effect summary changes.
- A caller with the conflicting guarantee is rejected.
- Changing the callback back removes the diagnostic.

Run the dimension-specific seed variants for all five effect bits under this mutation.

### M11 — Cross-package generic template body

Two packages instantiate the same generic function with the same concrete type arguments.

Change the template's arithmetic body while preserving its signature.

Expected:

- `TemplateDigest` changes.
- Stable `InstanceKey` remains equal.
- Exactly one logically shared specialization is regenerated.
- Both callers observe the new result.
- No duplicate symbol is generated.

### M12 — Specialization request and owner transition

Construct an imported generic whose defining package cannot emit the current target specialization. Two eligible client packages request the same instance.

Remove the lexicographically first requester's use.

Expected:

- Instance identity remains stable.
- Ownership moves to the remaining eligible package.
- Previous and new owning CGU plans are invalidated.
- Exactly one specialization definition is linked.
- Reversing the mutation restores ownership deterministically.

### M13 — Negative trait implementation lookup

A type initially lacks a required trait implementation. A consumer attempts the constrained operation.

Add an applicable impl without changing the type declaration or consumer.

Expected:

- The previous negative impl observation becomes red.
- `ImplSetDigest` changes.
- Trait selection succeeds.
- `negative_dep_invalidations >= 1`.
- Removing the impl restores the original diagnostic.

### M14 — Negative method lookup and fallback

A call initially resolves through a lower-priority trait method because no inherent method exists.

Add a valid higher-priority inherent method with distinguishable runtime behavior.

Expected:

- The previously negative inherent-method lookup invalidates.
- Resolution selects the new method.
- The resulting call target and runtime result change.
- The old fallback remains reachable after reversal.

### M15 — Reexport shadowing and ambiguity

A consumer imports a name through a wildcard forwarding package.

Add another visible provider for the same name producing a genuine ambiguity, then reverse the mutation.

Expected:

- The namespace projection changes.
- The affected name lookup re-executes.
- The compiler reports deterministic ambiguity.
- Defining-origin identity is preserved.
- Unrelated wildcard names remain reusable where their bucket projections are unchanged.

### M16 — Positive comptime read

A comptime function reads an exported constant initially equal to 8.

Change that constant to 16.

Expected:

- Positive `CtRead` observation invalidates.
- The semantic CT result is recomputed.
- Generated layout or code consuming the result changes.
- Unrelated CT invocations remain green.

### M17 — Negative comptime read

A comptime reflection operation tests for an optional attribute or declaration. The base program lacks it.

Add the previously absent item.

Expected:

- The negative read-set entry fails validation.
- `ct_negative_read_invalidations >= 1`.
- CT execution observes presence.
- Generated definitions or code match the clean build.
- Removing the item returns to the original generated result.

Include a present value with numeric value `-1` to ensure absence remains independently represented.

### M18 — Contract change

A verified function has a precondition and a proven operation. Strengthen the precondition or change the postcondition so the previous verification condition no longer establishes the operation.

Expected:

- `ContractDigest` changes.
- Affected proof obligations and `ProofDigest` change.
- Previous proof consumption cannot authorize the new operation.
- Runtime checking remains enabled or the required verification diagnostic is emitted.

### M19 — Proof environment and manager authorization

Keep all program source identical.

Change the active proof environment by modifying an applicable trusted-FFI or quarantine policy, or by removing current manager authority.

Expected:

- `BodyDigest` and ordinary signatures remain equal.
- Proof environment and admission are re-evaluated.
- No stale manager-elided object or final executable is restored.
- Affected runtime checks remain present.
- A malformed or unmappable active quarantine disables all affected elisions.
- Restoring a compatible environment requires valid current admission.

The solver-digest, stale-certificate and policy-mismatch variants run as subfixtures of this mutation.

## 10.3 B10 ABI-sensitive root-layout oracle

### Existing coverage gap

The benchmark generator constructs a layered graph at `benchmarks/b10_monorepo_incremental/generators.py:28-45`.

Each generated pair embeds its first dependency's pair at `benchmarks/b10_monorepo_incremental/generators.py:48-53,69-73`, and the root mutation adds an extra `i64` at `benchmarks/b10_monorepo_incremental/generators.py:514-519`.

However:

- The generated application computes its checksum from state, value and closure operations at `benchmarks/b10_monorepo_incremental/generators.py:389-400`.
- The Python checksum oracle uses arithmetic and dependency calls at `benchmarks/b10_monorepo_incremental/generators.py:529-547`.

Neither observes the physical layout of the nested pairs.

A stale root-layout consumer can therefore escape detection by the existing checksum.

### Required additional fixture

Retain the original checksum scenario.

Generate a second ABI-sensitive qualification profile with `@repr(.c)` pair types on an ABI where `i64` has size and alignment 8.

For every package `i` generate:

```kova
@repr(.c)
pub struct ProbeEnvelope {
    pub value: Pair,
    pub tail: i64,
}
```

Use the package-specific pair name in generated source.

Generate three package-specific functions:

```text
make_probe_i(a, b, sentinel) → ProbeEnvelope_i
read_probe_i(envelope)       → i64
size_probe_i()               → i64
```

`make_probe_i` constructs the pair and writes the trailing sentinel.

`read_probe_i` reads:

- The outer pair's `left`.
- The outer pair's `right`.
- The envelope's trailing `tail`.
- The nested parent's observable values through a separately compiled dependency function.

`size_probe_i` returns `builtin.size_of[Pair_i]()`.

The root-edited fixture additionally reads the new root `extra` through the nested value chain.

Compile producers and consumers into separately materialized CGUs with cross-CGU inlining disabled for the oracle configuration.

The application exercises every generated package through deterministic probe roots. The original application checksum remains independently verified.

### Independent size oracle

For the generator's first-parent relationship:

```text
parent(i) = floor((i - 1) / 2), i > 0
depth(i)  = floor(log2(i + 1))
```

Before mutation:

```text
size(0) = 16
size(i) = 16 + size(parent(i))
```

After mutation:

```text
size'(0) = 24
size'(i) = 16 + size'(parent(i))
```

Therefore:

```text
size(i)  = 16 × (depth(i) + 1)
size'(i) = size(i) + 8
```

The trailing field of every probe envelope moves by exactly eight bytes.

Compute the weighted layout checksum independently:

```text
W(N) = Σ (i + 1) × size(i), for i = 0..N-1
```

Then:

```text
W'(N) - W(N) = 4 × N × (N + 1)
```

The resulting expected values are:

| Package count | Original weighted size | Root-edited weighted size | Required delta |
|---:|---:|---:|---:|
| 20 | 14,320 | 16,000 | 1,680 |
| 500 | 17,341,040 | 18,343,040 | 1,002,000 |

These values follow from the generator's dependency formula and the proposed fixed representation. They are calculated expectations, not benchmark measurements.

### Runtime sentinels

Use distinct nonzero values:

```text
left(i)     = 100000 + 3 × i
right(i)    = 200000 + 5 × i
sentinel(i) = 700000 + 11 × i
```

Require:

```text
observed_size(i) == expected_size(i)
observed_left(i) == left(i)
observed_right(i) == right(i)
observed_tail(i) == sentinel(i)
```

After root mutation, require the observed nested `extra` to equal the constructor's expected `a`.

The Python oracle computes all expected values directly. It cannot derive them from compiler-provided layout metadata.

### Structural gates

For the root-layout mutation:

- Every embedded pair's `LayoutDigest` changes.
- All consumed aggregate fingerprints match clean compilation.
- Every applicable envelope tail offset changes by eight bytes.
- No stale object whose action used an old layout fingerprint is reused.
- The independent runtime sentinel checks pass.
- Incremental and clean binaries produce the same original and ABI-sensitive checksums.

A private leaf edit must leave the entire weighted layout checksum unchanged.

---

# 11. Additional adversarial and concurrency qualification

These tests supplement the 19 semantic mutations.

## 11.1 Binary rejection corpus

Generate a minimal valid KQX2 artifact and one independently invalid variant for every condition below.

| Category | Mandatory variants |
|---|---|
| Header | Wrong magic, schema, epoch, byte length, flags or reserved bits |
| Identity | Wrong compiler, feature, target, action or package |
| Integrity | Corrupt payload, corrupt digest, truncated digest |
| Directory | Overlap, reordered section, duplicate section, wrong record version |
| Counts | Overflow multiplication, excessive count, inconsistent total |
| End offsets | Decreasing, out-of-range, zero-sized, incorrect final offset |
| Name index | Unsorted rows, invalid key range, duplicate primary identity, dangling target |
| Lookup collision | Equal hash pair with unequal full keys |
| Relocations | Invalid package, invalid ordinal, incorrect section, missing target |
| Signature | Invalid receiver role, dangling argument type, impossible callback mask |
| Borrow | Invalid source ordinal, forbidden authority bit, incomplete capture claim |
| Effects | Unknown upper bits, invalid callback reference |
| Template | Invalid root, cycle in child ordinals, invalid node kind, excess operands |
| Coherence | Forged defining owner, incorrect receiver-head bucket |
| Provenance | Forged `std.mem` name or claim of manager authority |
| Proof | Replayed manager evidence or mismatched live operation |

Run two classes of corruption fixtures.

1. Raw bit corruption with unchanged integrity digest.
2. Structurally invalid artifacts with recomputed internal integrity, exercising the independent identity and structural validators.

Every rejection must avoid out-of-bounds access, allocation from an unvalidated count and installation of untrusted semantic authority.

## 11.2 Query state-machine tests

Mandatory deterministic scenarios:

1. Two concurrent demands for the same vacant entry execute one provider.
2. Cancelling one follower preserves the leader and remaining subscribers.
3. Cancelling the final subscriber drains work without publication.
4. A revision changes immediately before commit.
5. A revision changes immediately after commit.
6. An old cancelled ticket finishes after a newer ticket for the same key.
7. A green result has its payload evicted.
8. A previously green artifact becomes corrupt during attempted restoration.
9. An old dependency branch disappears following a changed condition.
10. A local provider cycle is detected.
11. A cross-worker two-ticket cycle is detected.
12. A cross-worker three-ticket cycle is detected.
13. A speculative verification cycle disappears after provider re-execution.
14. A legitimate effect SCC completes without a wait cycle.
15. A legitimate nominal pointer recursion completes without a layout-cycle diagnostic.
16. An infinite physical aggregate recursion is rejected.
17. Repeated cancellation leaves no retained frames or leases.

A scheduler test harness should expose explicit yield points before and after ticket allocation, dependency registration, candidate freeze, commit validation and final publication.

## 11.3 Resource qualification

Use the blueprint's hard gates at `docs/architecture/compiler-v2-query-mem-blueprint.md:102-108`.

| Gate | Required result |
|---|---|
| Private leaf edit | `body_typecheck_executions == 1` |
| No-op semantic request | `body_typecheck_executions == 0` |
| Export merge | `merge_from_calls == 0` |
| Bulk imported row copying | `export_rows_copied == 0` |
| All-hit backend | `reachability_instruction_visits == 0` |
| All-hit backend without requested PIR inspection | `pir_materializations == 0` |
| Eligible Direct build | `llvm_target_machines_created == 0` |
| Differential suite | 19/19 mutations pass, including reverse mutations |
| 20-package B10 leaf | At most 120 ms, target 90 ms |
| 20-package second worktree | At most 55 ms, target 30 ms |
| 20-package cold | At most 320 ms, target 230 ms |
| 500-package B10 leaf, core | At most 400 ms |
| 500-package peak process-tree RSS, core | At most 1,536 MiB cold, 768 MiB leaf |
| 500-package daemon leaf, full | At most 150 ms |
| 500-package daemon no-op, full | At most 25 ms |
| 1,000 alternating daemon edits | At most 32 MiB steady-state growth |
| 10,000 cancelled queries | Zero leaked payload leases or worker frames |

Record real process-tree memory high-water marks. The existing B10 documentation explains that the current `/usr/bin/time` measurement does not sum concurrent processes at `benchmarks/b10_monorepo_incremental/README.md:29`.

For qualification, sample the host, native worker processes, CT workers, solver processes, backend workers and linker descendants as one process tree. Record sampling interval and maximum observed concurrent resident memory.

Do not sum independent per-process peak values occurring at unrelated times.

---

# 12. Implementation acceptance contract

`QueryDb v2` and `PkgExportIndex` are complete only when all of the following invariants hold.

| ID | Invariant |
|---|---|
| QDB-01 | Every persistent identity is independent of session-local IDs and worker ordering. |
| QDB-02 | Every semantic observation has an ordered recorded dependency. |
| QDB-03 | Absence, ambiguity and candidate-set membership are observable dependencies. |
| QDB-04 | Green verification establishes the freshness of each consumed projection. |
| QDB-05 | Eviction changes residency without changing semantic stamps. |
| QDB-06 | No stale ticket can commit into a newer revision. |
| QDB-07 | Every logical wait participates in cycle detection. |
| QDB-08 | Legal recursion is solved by an explicit SCC or local recursive solver. |
| QDB-09 | Definition-level execution remains independent from scheduling batch size. |
| QDB-10 | Published payloads outlive worker scratch through explicit immutable ownership. |
| EXP-01 | Package declaration publication has no dependency on inferred semantic facts. |
| EXP-02 | No eager transitive export copying exists. |
| EXP-03 | No package-count-sized imported HIR lookup arrays exist. |
| EXP-04 | KQX2 is the sole package export wire format. |
| EXP-05 | No binary package import reconstructs source text for parsing. |
| EXP-06 | Every binary read is validated within its bounded artifact slice. |
| EXP-07 | Hash collisions cannot resolve unequal name keys as equal. |
| EXP-08 | Serialized bytes cannot establish SDK, manager or live proof authority. |
| SEM-01 | Effect invalidation recomputes affected SCCs from fresh seeds. |
| SEM-02 | Returned-view provenance and cleanup changes reach affected callers. |
| SEM-03 | Generic specialization ownership is deterministic and unique. |
| SEM-04 | Adding a formerly missing impl or method invalidates its negative consumers. |
| SEM-05 | CT reuse validates positive and negative read sets against the pinned revision. |
| SEM-06 | Proof consumption requires a compatible environment and applicable live admission. |
| OBS-01 | Execution counters correspond to actual provider entry and work. |
| OBS-02 | All 19 clean-versus-incremental mutations pass. |
| OBS-03 | The B10 ABI oracle detects stale nested layout and aggregate consumers. |

**Final design decision.** Implement this as a breaking query-engine and export-format replacement. Preserve Kova's existing semantic checks, ownership rules, proof restrictions and structured lifecycle requirements. Remove the coarse execution and interchange mechanisms that prevent those semantics from being evaluated incrementally.

The proposed epoch, byte assignments, provider ADTs, batch defaults, 19 concrete mutation fixtures and B10 ABI qualification profile are decisions made by this specification. Their implementation and executable validation remain outstanding under the requested read-only inspection boundary.