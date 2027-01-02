# SDD-04 — Kova Compiler v2

## Frontend Syntax, Definition-Level Semantic Engine, Formal Verification, Structured Diagnostics and Compiler Observability

| Property | Specification |
|---|---|
| Document | SDD-04 |
| Status | Proposed implementation specification |
| Repository revision | `30b0659ada4e5d5712a3aa9e89b92d16df6f14cb` |
| Target | Compiler v2, breaking architectural upgrade |
| Implementation language | Self-hosted Kova |
| Compatibility policy | Clean-slate semantic engine and internal data model |
| Architectural dependencies | QueryDb v2, MemManager, structural InternPool, PkgExportIndex, RequestScope, ArtifactStore |
| Verification policy | Eight shared pure kernels, independently qualified through Z3 |
| Primary acceptance criterion | Sound definition-level incremental execution with independently owned immutable results |

**Inspection status.** This specification is based on read-only inspection of the pinned repository. No repository files were modified, no commits were created, and no builds, tests or solver executions were performed.

The following distinction applies throughout this document.

- File and line references identify existing implementation evidence at the pinned revision.
- Kova declarations and implementation contracts presented below specify the proposed v2 architecture.
- Kernel priority assignments, numerical recovery budgets, solver escalation intervals, event names and some wire-layout decisions are proposed engineering decisions where the blueprints leave details open. They require implementation qualification.

---

# 1. Architectural decisions and scope

## 1.1 Governing architecture

The two governing documents are:

| Reference | Applicable requirements |
|---|---|
| `docs/architecture/compiler-v2-query-mem-blueprint.md:55-74` | Independent immutable ownership, five memory tiers, compact publication |
| `docs/architecture/compiler-v2-query-mem-blueprint.md:76-92` | Two-stage declaration publication, definition queries, 13 projections, six soundness protocols |
| `docs/architecture/compiler-v2-query-mem-blueprint.md:102-108` | Incremental execution, performance and cancellation gates |
| `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:10-35` | Capability ownership, request lifecycle, bootstrap qualification |
| `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:55-93` | Acyclic module layers and object lifetimes |
| `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:97-107` | Frontend, sema, verification, diagnostics, lint, RTS and verified kernels |
| `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:136-146` | Cross-subsystem integration sequence |

### SDD-04-D01 — Clean replacement

The explicit author mandate supersedes the transitional `TypedHir` materializer proposed in the holistic blueprint at line 101.

Compiler v2 shall:

1. Delete `TypedHir` as a semantic execution and publication abstraction.
2. Delete package-wide mutable semantic analysis.
3. Delete all cross-package HIR cloning and import-body materialization.
4. Replace string-keyed semantic attribute transport with typed records.
5. Replace semantic-pass diagnostic formatting with structured facts.
6. Replace the borrow monolith with seven independently testable analysis components.
7. Make syntax, definition bodies, ownership facts, effects, generic templates and proof inputs independently demandable.
8. Migrate downstream consumers directly to immutable v2 contracts.

There shall be no `TypedHirAdapter`, `materialize_package_hir()`, emulated legacy package context, or hidden compatibility collection containing every checked definition.

Historical compiler executables and immutable fixture outputs may serve as differential test oracles.

## 1.2 Existing implementation pressure points

The inspected source confirms the scale and coupling motivating replacement.

| Existing component | Inspected size | Relevant evidence |
|---|---:|---|
| Syntax arena, declaration, expression and type parsing | 5,245 LOC | `compiler/kova_syntax_arena.kova:204-254`, `compiler/kova_syntax_decl.kova:740-825` |
| Borrow analysis | 11,825 LOC | `compiler/kova_hir_borrow.kova:285-325,11694-11824` |
| `check` family | 19,089 LOC | `compiler/kova_hir_check.kova:4809-5045`, `compiler/kova_hir_check_call.kova:1515`, `compiler/kova_hir_check_closures.kova:2386`, `compiler/kova_hir_check_expr.kova:1506` |
| `resolve` family | 10,026 LOC | `compiler/kova_hir_resolve.kova:2317-2330`, `compiler/kova_hir_resolve_exports.kova:3794-3818` |
| Derive expansion | 4,078 LOC | `compiler/kova_hir_derive.kova:3282-3317` |
| Effects | 3,893 LOC | `compiler/kova_hir_effects.kova:2804-2832` |
| Mono and cross-package mono | 4,929 LOC | `compiler/kova_hir_mono.kova:2428-2452`, `compiler/kova_hir_mono_xpkg.kova:1533-1550` |
| HIR-to-SMT | 7,836 LOC | `compiler/verify/hir_to_smt.kova:203-230,7211-7353` |
| Verification/OBS reconciliation | 4,078 LOC | `compiler/verify/verify_obs_conflict.kova:3200-3239,3996-4078` |

The current `TypedHir` contains proof state, instance maps, borrowing scratch, methods, attributes, type interners, exports and declaration collections in the same object.

Evidence: `compiler/kova_hir_model.kova:1084-1107`.

The current package driver performs lowering, template checking, export digest updates and borrowing in one mutable pipeline.

Evidence: `compiler/kova_hir_lower.kova:140-193`.

The current `rechecked_fns` counter is assigned after frontend lowering.

Evidence: `compiler/kova_query_dag.kova:1153-1167`.

V2 measures actual provider execution at the provider entry point.

---

# 2. Module architecture and common contracts

## 2.1 Physical package layout

```text
compiler/
  core/
    ids.kova
    digest.kova
    spans.kova
    projection.kova

  source/
    file.kova
    overlay.kova
    line_index.kova
    utf8.kova
    snapshot.kova

  syntax/
    token.kova
    tokenizer.kova
    scan_number.kova
    scan_string.kova
    scan_template.kova
    outline.kova
    anchors.kova
    arena.kova
    parser.kova
    decl.kova
    expr.kova
    pattern.kova
    type.kova
    recovery.kova
    trivia.kova
    cst.kova

  hir/
    declaration.kova
    signature.kova
    body.kova
    template.kova
    facts/
      capability.kova
      projection.kova
      cleanup.kova
      lifetime.kova
      provenance.kova
      quiescence.kova

  sema/
    declarations/
    resolve/
    derive/
    types/
    inference/
    calls/
    patterns/
    closures/
    contracts/
    borrow/
      cfg.kova
      places.kova
      moves.kova
      loans.kova
      views.kova
      suspension.kova
      cleanup.kova
      quiescence.kova
      provider.kova
    effects/
      lattice.kova
      graph.kova
      tarjan.kova
      transfer.kova
      solve.kova
      contracts.kova
    coherence/
    mono/
    publication/

  verify/
    session/
    smt/
    solver/
    evidence/
    manager/
    conflict/
    kernels/

  diag/
    model/
    collect/
    causal/
    render/
    incident/

  lint/
    lex/
    syntax/
    hir/
    ownership/
    pir/
    autofix/

  rts/
    capture.kova
    graph.kova
    selection.kova
    receipt.kova
    shadow.kova

  obs/
    compiler_events.kova
    compiler_counters.kova
    compiler_path.kova
    compiler_incident.kova
```

## 2.2 Import direction

```text
L9  CompilerHost / CLI / Daemon / LSP
                       │
L8  Renderers / Compiler OBS / Build and test services
                       │
L5  PIR consumers / PIR lint / RTS
                       │
L4  Sema providers / Verify / HIR lint
                       │
L3  Immutable HIR / HIR facts / Comptime API
                       │
L2  Syntax / Query runtime
                       │
L1  Source / Storage / Resource management
                       │
L0  IDs / Spans / Diagnostics model / Proof API / Query API
```

The query runtime accepts registration through the composition root. It does not import semantic providers.

PIR verification and semantic verification share `kova.proof.api`. Semantic providers receive a comptime capability through `kova.comptime.api`. All diagnostic producers depend only on `kova.diag.model`.

These boundaries implement the four dependency inversions specified in the holistic blueprint at lines 59–70.

## 2.3 Common Kova vocabulary

The following declarations establish the shared vocabulary used in subsequent sections. Public function declarations without bodies specify interfaces. Imports are omitted where the defining package is evident.

```kova
package kova.core

pub type FileId = u32
pub type PkgId = u32
pub type DefId = u32
pub type SymId = u32
pub type TypeId = u32
pub type ExprId = u32
pub type StmtId = u32
pub type PatId = u32
pub type LocalId = u32
pub type BlockId = u32
pub type PlaceId = u32
pub type LoanId = u32
pub type ScopeId = u32
pub type TokenId = u32
pub type NodeId = u32
pub type Revision = u64

pub type Digest = [32]u8

pub struct StablePkgKey {
    pub digest: Digest,
}

pub struct StableDefKey {
    pub package_key: StablePkgKey,
    pub path: Digest,
}

pub struct StableTypeKey {
    pub digest: Digest,
}

pub struct ByteRange {
    pub start: u32,
    pub end: u32,
}

pub struct TokenRange {
    pub start: TokenId,
    pub end: TokenId,
}

pub struct Span {
    pub file: FileId,
    pub revision: Revision,
    pub bytes: ByteRange,
}

pub struct IndexRange {
    pub start: u32,
    pub len: u32,
}

pub struct Rows[T] {
    pub column: u32,
    pub start: u32,
    pub len: u32,
}

pub struct ContentRef[T] {
    pub digest: Digest,
}

pub enum Stop {
    Cancelled,
    Superseded,
    DeadlineExceeded,
    BudgetExceeded,
    InvalidInput,
    CorruptArtifact,
    DependencyCycle,
    Unsupported,
    InternalInvariant,
}
```

`DefId`, `TypeId` and related dense identifiers retain the compact representation used by `compiler/kova_hir_pool.kova:29-36`.

### Range contract

All ranges are half-open.

```text
ByteRange      [start, end)
TokenRange     [start, end)
IndexRange     [start, start + len)
Rows[T]        column[start .. start + len]
```

Validation uses subtraction-based bounds checks before multiplication, addition or conversion to narrower integer types.

A `Rows[T]` descriptor is interpreted exclusively against its owning image. It cannot independently authorize reading another query result.

### Immutable publication model

```kova
package kova.storage

pub struct Column {
    pub base: *const u8,
    pub count: u32,
    pub stride: u32,
    pub alignment: u32,
    pub type_tag: u32,
}

pub struct Image[T] {
    pub root: T,
    pub columns: *const Column,
    pub column_count: u32,
    pub owned_bytes: u64,
}

@unique
pub struct Published[T] {
    pub island: FrozenIsland[Image[T]],
    pub digest: Digest,
    pub schema: u32,
    pub charge_id: u64,
}
```

`Image[T]` is an in-process storage contract. Its pointers remain private to storage implementation code and are never serialized.

`ContentRef[T]` identifies an independently published object resolved through a snapshot lease. Cross-image access requires explicit retention through the storage service.

Publication proceeds as follows.

1. Obtain an exclusive T2 construction grant.
2. Build the immutable columns under a `MutIsland`.
3. Validate type tags, alignment, bounds, dense references and external content references.
4. Compute structural digests from canonical field values.
5. Freeze the island.
6. Register backing-byte accounting and retained dependencies.
7. Atomically install the result and dependency record.
8. Release the producing worker's temporary state.

`FrozenIsland` roots shall contain only copyable metadata and island-owned allocations. Independent resource owners, file handles, child processes and ledger tickets remain outside the island.

Existing island semantics support this restriction at `std/mem/mem.kova:334-354,421-459`.

### Persistent identity

Canonical digest framing is:

```text
H(domain, schema, fields...) =
    BLAKE3(
        length-prefixed domain
        || little-endian schema
        || length-prefixed canonical fields
    )
```

Lists encode their cardinality followed by ordered elements. Maps encode sorted canonical keys. Enums have explicitly assigned stable wire tags.

Persistent keys exclude:

- Worker identifiers.
- Memory addresses.
- Dense session IDs.
- Scheduling order.
- Resource grants.
- Temporary filesystem locations.
- Source byte offsets unrelated to identity.
- Diagnostic rendering text.

A digest collision detected through unequal canonical payloads is an internal invariant failure.

---

# 3. Frontend syntax

## 3.1 Source storage

### `kova.source.file`

```kova
package kova.source

pub enum SourceKind {
    Workspace,
    Dependency,
    Sysroot,
    Generated,
    Virtual,
}

pub struct SourceFile {
    pub id: FileId,
    pub package_key: StablePkgKey,
    pub logical_path: SymId,
    pub kind: SourceKind,
    pub revision: Revision,
    pub content_digest: Digest,
    pub bytes: Rows[u8],
    pub lines: LineIndex,
    pub has_utf8_bom: bool,
}

pub struct SourceEdit {
    pub replaced: ByteRange,
    pub replacement: Rows[u8],
    pub expected_digest: Digest,
}

pub struct SourceOverlay {
    pub file: FileId,
    pub base_revision: Revision,
    pub overlay_revision: Revision,
    pub base_digest: Digest,
    pub edits: Rows[SourceEdit],
    pub result: ContentRef[SourceFile],
}

pub enum SourceError {
    TooLarge,
    InvalidUtf8,
    InvalidBoundary,
    InvalidRange,
    OverlappingEdits,
    StaleRevision,
    StaleContent,
    BudgetExceeded,
    Cancelled,
}

pub fn load_source(
    mut cx: SourceCtx,
    file: FileId,
    kind: SourceKind,
    revision: Revision,
    bytes: []u8
) -> Result[Published[SourceFile], SourceError]

pub fn apply_overlay(
    mut cx: SourceCtx,
    base: Published[SourceFile],
    next_revision: Revision,
    edits: []SourceEdit
) -> Result[Published[SourceOverlay], SourceError]
```

`SourceCtx` is a storage capability supplied by the request host.

```kova
@unique
pub struct SourceCtx {
    pub snapshot: u64,
    pub storage: u64,
    pub grant: u64,
    pub cancellation: u64,
}
```

The capability identifiers above resolve against the owning request's capability table. They are process-local and cannot enter persisted artifacts.

### Source invariants

1. Published bytes are immutable.
2. Every semantic operation observes one pinned revision.
3. Source ownership is independent of document lifetime in the editor.
4. Every source edit begins and ends on UTF-8 scalar boundaries.
5. Edits are validated against the same base revision and base digest.
6. Overlapping replacements reject the entire overlay transaction.
7. Superseding an overlay never invalidates an outstanding read lease.
8. File length, token offsets and row counts must fit the chosen `u32` representation.

The initial implementation rejects files longer than `4,294,967,294` bytes before allocating syntax storage.

An invalid UTF-8 source produces a structured source diagnostic carrying the offending byte interval. An ordinary semantic snapshot cannot be published for that source.

### Source lifecycle

```text
Absent
  → Loading
  → Validated
  → Published
  → Superseded
  → Retired
  → Released
```

Retirement requires the publication slot to have released its reference. Final release requires every snapshot, syntax and diagnostic lease to have drained.

## 3.2 LineIndex and UTF-16 coordinates

```kova
pub struct LineRecord {
    pub start: u32,
    pub content_end: u32,
    pub next_start: u32,
    pub utf16_len: u32,
    pub checkpoint_start: u32,
    pub checkpoint_len: u32,
}

pub struct UtfCheckpoint {
    pub byte_offset: u32,
    pub utf16_offset: u32,
}

pub struct LineIndex {
    pub lines: Rows[LineRecord],
    pub checkpoints: Rows[UtfCheckpoint],
    pub byte_len: u32,
}

pub struct BytePosition {
    pub line: u32,
    pub byte_column: u32,
}

pub struct LspPosition {
    pub line: u32,
    pub character: u32,
}

pub enum PositionError {
    LineOutOfBounds,
    ColumnOutOfBounds,
    InsideUtf8Scalar,
    InsideSurrogatePair,
    InsideCrLf,
    InvalidEncoding,
}

pub fn build_line_index(
    mut cx: SourceCtx,
    bytes: []u8
) -> Result[LineIndex, SourceError]

pub fn byte_to_lsp(
    source: Published[SourceFile],
    offset: u32
) -> Result[LspPosition, PositionError]

pub fn lsp_to_byte(
    source: Published[SourceFile],
    pos: LspPosition
) -> Result[u32, PositionError]
```

All internal line and column coordinates are zero-based. Human renderers perform one-based conversion.

### Encoding algorithm

A single validated UTF-8 pass constructs line records.

| Input | Byte advance | UTF-16 advance |
|---|---:|---:|
| ASCII scalar | 1 | 1 |
| Two-byte UTF-8 scalar | 2 | 1 |
| Three-byte UTF-8 scalar | 3 | 1 |
| Four-byte UTF-8 scalar | 4 | 2 |
| LF | 1 | New line |
| CRLF | 2 | New line |
| CR | 1 | New line |

A checkpoint is emitted at the first scalar boundary at or after each 64-byte interval on non-ASCII lines.

ASCII-only lines require no auxiliary conversion table.

Lookup complexity is `O(log lines + log checkpoints + 64)` with a maximum additional three bytes for scalar alignment.

The trailing newline creates a final empty logical line. The position between CR and LF is invalid for editing.

The current scanner already handles CRLF specially at `compiler/kova_syntax_arena.kova:1198-1230`. The new service centralizes coordinate translation for all consumers.

## 3.3 Tokenizer

The existing frontend stores token text in `DomainVec[String]` and starts core token collections at capacity 64.

Evidence: `compiler/kova_syntax_arena.kova:451-521`.

V2 retains source text exclusively in `SourceFile` and stores byte coordinates for ordinary tokens.

```kova
package kova.syntax

pub type TokenKind = u16

pub struct TokenColumns {
    pub kinds: Rows[u16],
    pub flags: Rows[u16],
    pub offsets: Rows[u32],
    pub lengths: Rows[u32],
}

pub enum ScanMode {
    Code,
    String,
    MultilineString,
    Template,
    TemplateHole,
    BlockComment,
}

pub struct ScanFrame {
    pub mode: ScanMode,
    pub delimiter: u8,
    pub brace_depth: u16,
    pub start: u32,
}

pub struct Tokenizer {
    pub offset: u32,
    pub limit: u32,
    pub depth: u16,
    pub frames: [128]ScanFrame,
    pub work: u64,
    pub eof_emitted: bool,
}

pub enum LexFault {
    InvalidByte,
    InvalidEscape,
    InvalidNumber,
    InvalidCharacter,
    UnterminatedString,
    UnterminatedComment,
    UnterminatedTemplate,
    TemplateDepthExceeded,
}

pub struct ScanToken {
    pub kind: TokenKind,
    pub flags: u16,
    pub start: u32,
    pub len: u32,
}

pub enum ScanResult {
    Token(ScanToken),
    Trivia(ScanToken),
    Fault(LexFault, ScanToken),
    End,
}

@pure
@no_alloc
@no_suspend
pub fn scan_identifier(
    bytes: []u8,
    cursor: u32
) -> u32

@pure
@no_alloc
@no_suspend
pub fn scan_digits(
    bytes: []u8,
    cursor: u32,
    radix: u8
) -> u32

@pure
@no_alloc
@no_suspend
pub fn scan_quoted(
    bytes: []u8,
    cursor: u32,
    delimiter: u8
) -> ScanToken

@no_alloc
@no_suspend
pub fn scan_next(
    mut scanner: Tokenizer,
    bytes: []u8
) -> ScanResult
```

### Scanner contract

For every call except EOF:

```text
old.offset < new.offset <= bytes.len()
```

The scanner is allowed to update local state and caller-supplied fixed storage. It cannot:

- Allocate strings.
- Grow a collection.
- Write diagnostics.
- Resolve symbols.
- Perform queries.
- Read the clock.
- Suspend.

The outer token builder handles allocation, diagnostic production, optional trivia capture and cancellation.

The scanner retains the lexical coverage of the current implementation, including multiline strings, template holes, numeric literal suffixes and nested comments.

Relevant existing implementations include `compiler/kova_syntax_arena.kova:729-808,866-903,982-1103`.

The current template-hole scanner allocates a delimiter vector at line 903. V2 replaces that structure with bounded scanner frames and an explicit overflow fault.

### Cancellation and work

The outer builder checks cancellation at least once per 4,096 bytes scanned and once per 256 emitted tokens.

Long strings and comments use interruptible scanner chunks so one token cannot monopolize a worker.

A tokenization result has precisely one EOF token at `[byte_len, byte_len)`.

## 3.4 FileOutline

`FileOutline` is the ordinary declaration-indexing product. It supplies enough information to discover definitions, imports, shape dependencies and body boundaries without building every body AST.

The current parser already distinguishes function annotations, type parameters, parameters, return type, body and ABI.

Evidence: `compiler/kova_syntax_decl.kova:322-374`.

```kova
pub enum DeclKind {
    Package,
    Import,
    Function,
    Struct,
    Enum,
    Trait,
    Impl,
    TypeAlias,
    Const,
    Global,
    Test,
    Bench,
    Method,
    AssociatedType,
}

pub enum Visibility {
    Private,
    Package,
    Public,
}

pub enum ShapeAttributeKind {
    Derive,
    Repr,
    Layout,
    Alignment,
    Unique,
    Scoped,
    ThreadBound,
    Effect,
    EffectsOf,
    Contract,
    Invariant,
    Comptime,
    Manager,
    Trait,
    Multiversion,
    Linkage,
    Configuration,
    OtherSemantic,
}

pub struct AttributeOutline {
    pub kind: ShapeAttributeKind,
    pub name: SymId,
    pub tokens: TokenRange,
    pub argument_digest: Digest,
    pub affects: u16,
}

pub struct DeclAnchor {
    pub parent: Digest,
    pub kind: DeclKind,
    pub name: SymId,
    pub discriminator: Digest,
}

pub struct DeclOutline {
    pub key: StableDefKey,
    pub anchor: DeclAnchor,
    pub kind: DeclKind,
    pub visibility: Visibility,
    pub name: SymId,
    pub full: ByteRange,
    pub header: ByteRange,
    pub body: Option[ByteRange],
    pub header_tokens: TokenRange,
    pub body_tokens: Option[TokenRange],
    pub attributes: IndexRange,
    pub children: IndexRange,
    pub shape_digest: Digest,
    pub body_digest: Digest,
    pub debug_digest: Digest,
    pub recovered: bool,
}

pub struct ImportOutline {
    pub path: Rows[SymId],
    pub alias: Option[SymId],
    pub names: Rows[SymId],
    pub visibility: Visibility,
    pub lazy: bool,
    pub wildcard: bool,
    pub source: ByteRange,
}

pub struct FileOutline {
    pub file: FileId,
    pub revision: Revision,
    pub source_digest: Digest,
    pub package_name: SymId,
    pub declarations: Rows[DeclOutline],
    pub attributes: Rows[AttributeOutline],
    pub imports: Rows[ImportOutline],
    pub recoveries: Rows[RecoveryNode],
    pub name_set_digest: Digest,
    pub complete: bool,
}

pub fn file_outline(
    mut cx: SyntaxCtx,
    source: Published[SourceFile]
) -> Result[Published[FileOutline], Stop]
```

### Boundary rules

| Declaration | Header | Body |
|---|---|---|
| Function | Attributes, modifiers, ABI, name, generic parameters, parameter list, result type | Balanced implementation block |
| Struct | Attributes, modifiers, name, generic parameters | Field declarations and defaults |
| Enum | Attributes, modifiers, name, generic parameters | Variants, discriminants and payloads |
| Trait | Trait identity, bounds and parameters | Associated declarations and method outlines |
| Impl | Trait reference, receiver head, bounds and parameters | Associated definitions and method outlines |
| Const/global | Declaration, name, declared type | Initializer expression |
| Extern declaration | Entire declaration | `None` |
| Test/bench | Attributes, identity and configuration | Executable block |

Struct fields, variants, associated declarations and trait signatures contribute to public shape even though they occur inside braces.

A scanner-level balanced block walk must recognize template, string and comment boundaries. Textual brace matching is forbidden.

### Stable declaration identity

```text
DeclAnchor =
    H("kova.decl-anchor.v2",
      parent logical identity,
      declaration kind,
      namespace,
      canonical declaration name,
      semantic discriminator)

StableDefKey =
    (StablePkgKey, DeclAnchor)
```

Discriminator rules:

- Named function, type and constant declarations use their namespace and declared name.
- Methods include their canonical owner identity.
- Impl declarations include canonical trait identity and alpha-normalized receiver head.
- Anonymous or generated declarations use a containing declaration identity and semantic child slot.
- Duplicate declarations receive deterministic conflict identities and cannot become independently valid exports.
- File-private declarations additionally incorporate their logical file identity.

Byte offsets, line numbers and arbitrary declaration order do not enter ordinary named-definition identities.

Boundary movement and whitespace edits preserve definition identity.

### Attribute invalidation

`AttributeOutline.affects` uses the projection mask defined in Section 4.

| Attribute family | Required invalidation |
|---|---|
| `@derive` | NameSet, Signature, Template, ImplSet |
| `@repr`, alignment, packing | Layout, Ownership, Codegen |
| `@unique`, ownership and scoped attributes | Ownership, Borrow, Signature |
| `@pure`, `@no_alloc`, `@no_suspend`, `@no_io`, `@no_panic` | Signature, Effect |
| `@effects_of` | Signature, Effect, Template |
| `@requires`, `@ensures`, `@invariant`, `@decreases` | Contract, Proof and executable-contract consumers |
| `@inline`, target specialization | Codegen, Template where applicable |
| Documentation and source placement | Debug and presentation consumers |
| Unknown semantic attributes | Conservative full semantic invalidation |

The current parser conditionally retains the complete token stream for reflection, derives, contracts and nonliteral defaults at `compiler/kova_syntax_decl.kova:800-825`.

V2 retains only the source lease and required token ranges.

## 3.5 Compact AstArena

```kova
pub struct AstNode {
    pub kind: u16,
    pub flags: u16,
    pub first_token: TokenId,
    pub end_token: TokenId,
    pub a: u32,
    pub b: u32,
    pub c: u32,
    pub d: u32,
}

pub struct AstArena {
    pub file: FileId,
    pub revision: Revision,
    pub source: ContentRef[SourceFile],
    pub tokens: TokenColumns,
    pub nodes: Rows[AstNode],
    pub extra: Rows[u32],
    pub recoveries: Rows[RecoveryNode],
    pub root: NodeId,
    pub semantic_digest: Digest,
}

pub struct AstCapacity {
    pub tokens: u32,
    pub nodes: u32,
    pub extra: u32,
    pub recoveries: u32,
}

pub enum ParseDemand {
    Headers,
    Definition(StableDefKey),
    FullFile,
    LosslessFile,
}

@unique
pub struct SyntaxCtx {
    pub source: SourceCtx,
    pub scratch: ScopeArena,
    pub token_budget: u64,
    pub node_budget: u64,
    pub recovery_budget: u32,
}

@pure
@no_alloc
@no_suspend
pub fn estimate_ast_capacity(
    byte_len: u32
) -> AstCapacity

pub fn parse_definition(
    mut cx: SyntaxCtx,
    source: Published[SourceFile],
    outline: Published[FileOutline],
    key: StableDefKey
) -> Result[Published[AstArena], Stop]

pub fn parse_file(
    mut cx: SyntaxCtx,
    source: Published[SourceFile],
    demand: ParseDemand
) -> Result[Published[AstArena], Stop]
```

### Initial capacity policy

For source length `n`, perform calculations in `u64`.

```text
tokens     = max(64, ceil(n / 4) + 1)
nodes      = max(64, ceil(n / 8) + 8)
extra      = max(64, ceil(n / 6) + 16)
recoveries = min(256, max(8, ceil(n / 4096)))
```

These are initial estimates, with adaptive tuning subject to corpus measurements.

If estimated capacity is exceeded:

1. Allocate another fixed segment.
2. Continue appending without copying earlier segments.
3. Compact once into the publication image.
4. Reject any result exceeding index or grant bounds.

Token and AST builders cannot use geometrically growing buffers inside bump arenas.

The existing `AstNode` is already a compact four-payload representation at `compiler/kova_syntax_arena.kova:204-212`. V2 replaces its expanded source span with token indices.

## 3.6 Opt-in trivia and lossless CST

```kova
pub enum TriviaKind {
    Space,
    Tab,
    Newline,
    LineComment,
    BlockComment,
    DocComment,
    Bom,
    InvalidBytes,
}

pub struct TriviaPiece {
    pub kind: TriviaKind,
    pub bytes: ByteRange,
    pub before_token: TokenId,
}

pub struct TriviaTape {
    pub file: FileId,
    pub revision: Revision,
    pub pieces: Rows[TriviaPiece],
    pub by_token: Rows[IndexRange],
}

pub enum CstChild {
    Node(u32),
    Token(TokenId),
    Trivia(u32),
    Missing(u32),
    Recovery(u32),
}

pub struct CstNode {
    pub kind: u16,
    pub flags: u16,
    pub bytes: ByteRange,
    pub children: IndexRange,
}

pub struct CstTree {
    pub source: ContentRef[SourceFile],
    pub syntax: ContentRef[AstArena],
    pub trivia: ContentRef[TriviaTape],
    pub nodes: Rows[CstNode],
    pub children: Rows[CstChild],
    pub root: u32,
    pub complete: bool,
}

pub fn build_lossless_syntax(
    mut cx: SyntaxCtx,
    source: Published[SourceFile]
) -> Result[Published[CstTree], Stop]
```

### Demand matrix

| Consumer | Outline | Semantic AST | Trivia | CST |
|---|---:|---:|---:|---:|
| `kova build` | Required | Demanded definitions | No | No |
| `kova check` | Required | Demanded definitions | No | No |
| `kova verify` | Required | Proof dependency closure | No | No |
| `kova lint` | Required | Rule-dependent | Rule-dependent | Rule-dependent |
| `kova fmt` | Required | Required | Required | Required |
| LSP semantic analysis | Required | Demanded definitions | Optional | Optional |
| LSP refactoring | Required | Required | Required | Required |

### Losslessness requirements

Every source byte belongs to precisely one terminal token or trivia leaf. Synthetic missing tokens have zero byte length.

```text
concatenate(physical_leaf_bytes(cst)) == source.bytes
```

This equality includes BOM, CRLF, trailing whitespace, malformed lexical fragments and trailing comments.

`fmt` consumes a CST-derived layout stream and keeps delimiter validation, layout hints, import ordering and output verification.

The existing formatting pipeline performs an independent scan followed by validation, rendering, import sorting and rescan at `compiler/fmt_layout.kova:694-724`.

V2 removes the independent input lexer. The post-format parse remains an independent correctness check.

## 3.7 Progress-guaranteed error recovery

```kova
pub enum RecoveryContext {
    Declaration,
    Statement,
    Expression,
    Type,
    Pattern,
    Parameter,
    Field,
    MatchArm,
    TemplateHole,
}

pub enum RecoveryAction {
    InsertMissing,
    SkipTokens,
    SkipBalancedGroup,
    CloseAtParent,
    StopAtEof,
    Exhausted,
}

pub struct RecoveryNode {
    pub context: RecoveryContext,
    pub action: RecoveryAction,
    pub consumed: TokenRange,
    pub expected: Rows[TokenKind],
    pub primary: ByteRange,
    pub resume_token: TokenId,
    pub parent_depth: u16,
    pub cause: u32,
}

pub struct RecoveryState {
    pub cursor: TokenId,
    pub previous_cursor: TokenId,
    pub previous_context: RecoveryContext,
    pub remaining_fuel: u64,
    pub remaining_errors: u32,
    pub suppression_until: TokenId,
    pub inserted_at_cursor: bool,
}

pub enum RecoveryResult {
    Advanced(TokenId),
    Inserted,
    ReturnToParent,
    Finished,
    Abort,
}

pub fn recover(
    mut parser: Parser,
    context: RecoveryContext,
    expected: []TokenKind
) -> RecoveryResult
```

`Parser` owns the current syntax builder, token cursor, bounded grammar stack and `RecoveryState`.

### Progress protocol

Each parser repetition must satisfy one of the following:

1. Consume at least one physical token.
2. Return control to a strictly shallower grammar frame.
3. Perform one permitted zero-width insertion and mark the cursor.
4. Stop at EOF.
5. Terminate after exhausting a bounded budget.

A second insertion at the same cursor and grammar context forces token consumption or parent return.

The existing declaration recovery already guards stationary cursors and preserves closing braces for parent parsers at `compiler/kova_syntax_decl.kova:16-55,746-755`.

The current type parser has explicit recovery stops at `compiler/kova_syntax_type.kova:114-120,176-186`.

### Recovery budgets

| Limit | Initial specification |
|---|---:|
| Expression depth | 256 |
| Statement depth | 256 |
| Type depth | 128 |
| Pattern depth | 128 |
| Template nesting | 128 |
| Primary syntax errors per file | 128 |
| Consecutive synthetic insertions at the same cursor/context | 1 |
| Recovery fuel | `8 × token_count + 1,024` |
| Cascade suppression | Until three successful physical token consumptions or a declaration boundary |

The depth limits preserve existing values at `compiler/kova_syntax_arena.kova:24-28`.

Recovered nodes carry poison metadata. Their downstream semantic consumers propagate a structured root cause and suppress secondary errors that require the poisoned fact.

Recovery exhaustion emits one terminal diagnostic and retains safely established outlines preceding the fault.

Recovered declarations cannot publish trusted semantic or proof facts.

---

# 4. Decomposed semantic engine

## 4.1 Semantic execution model

The semantic engine has exactly nine top-level providers.

```text
FileOutline
    │
    ▼
Package declaration index
    │
    ├── resolve_decl
    │       │
    │       ├── expand_derive
    │       │       │
    │       └───────┴── check_signature
    │                        │
    │                        ├── check_coherence
    │                        │
    │                        └── check_body
    │                                │
    │                   ┌────────────┴─────────────┐
    │                   ▼                          ▼
    │             solve_effect_scc            instantiate
    │                   │                          │
    │                   └────────────┬─────────────┘
    │                                ▼
    │                       analyze_ownership
    │                                │
    └────────────────────────────────▼
                          finalize_definition
```

The graph illustrates logical dependencies. Instantiated bodies participate in the same effect and ownership protocols as ordinary definition bodies.

Fine-grained unification, overload filtering, pattern coverage, loan propagation and SCC worklist updates remain local algorithms.

The query runtime never receives one query per expression, token, place, loan or type variable.

## 4.2 Query result and projection contracts

```kova
package kova.query.api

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

pub struct ProjectionEntry {
    pub kind: Projection,
    pub digest: Digest,
}

pub struct ProjectionSet {
    pub present: u16,
    pub digests: [13]Digest,
}

pub enum ReadKind {
    Positive,
    Negative,
    Namespace,
    Configuration,
    Comptime,
    Artifact,
}

pub struct DependencyRead {
    pub kind: ReadKind,
    pub query_key: Digest,
    pub projection: Projection,
    pub observed_digest: Digest,
}

pub enum FactStatus {
    Complete,
    Poisoned,
    ConservativeUnknown,
}

pub struct ProviderOutput[T] {
    pub value: T,
    pub status: FactStatus,
    pub projections: ProjectionSet,
    pub dependencies: Rows[DependencyRead],
    pub diagnostics: Rows[DiagnosticFact],
}

@unique
pub struct ProviderCtx {
    pub snapshot: u64,
    pub revision: Revision,
    pub package_id: PkgId,
    pub query_port: u64,
    pub storage_port: u64,
    pub intern_port: u64,
    pub comptime_port: u64,
    pub cancellation: u64,
    pub grant: u64,
    pub scratch: ScopeArena,
    pub reads: Vec[DependencyRead],
    pub diagnostics: LocalCollector,
}
```

`ProjectionSet` bit `i` represents the corresponding projection in declaration order above.

A missing projection means that the provider does not publish that fact. It cannot be interpreted as a zero-valued semantic guarantee.

### Red-green protocol

For query key `K` at revision `R`:

1. Locate the previous immutable result.
2. Validate recorded reads in observation order.
3. Compare the precise requested projection digests.
4. If every read is unchanged, set `verified_at = R`.
5. On the first changed read, invoke the provider using fresh scratch.
6. Validate and freeze the replacement result.
7. Backdate `changed_at` independently for each unchanged projection.
8. Publish the result and its new dependency list atomically.
9. Discard all unpublished state on cancellation, supersession or budget failure.

Current-vs-prior semantic checking is structural. Changes in formatting, row allocation order or diagnostic strings cannot independently alter semantic digests.

### Projection ownership

| Projection | Producer | Principal consumers |
|---|---|---|
| NameSet | Declaration index, derive | Resolution, completion |
| Signature | Signature checker | Calls, traits, downstream typing |
| Layout | Type/layout service | Ownership, ABI, PIR |
| Ownership | Type and ownership providers | Calls, move and transfer checks |
| Borrow | Ownership provider | Caller lifetime analysis |
| Effect | SCC solver | Calls, contracts, suspension lowering |
| Template | Generic template provider | Instantiation |
| ImplSet | Coherence | Dispatch and bound solving |
| Contract | Signature and contract analysis | Verify, executable contract lowering |
| Proof | Proof service | PCO planning |
| Body | Body checker | Ownership, effects, PIR |
| Codegen | Finalization and lowering inputs | PIR, CGU planning |
| Debug | Syntax and source mapping | Diagnostics, debug information |

These are the 13 mandatory early-cutoff projections from the query blueprint at line 81.

## 4.3 Shared HIR model

```kova
package kova.hir

pub enum ParamMode {
    Shared,
    Mutable,
    Move,
}

pub struct GenericParam {
    pub name: SymId,
    pub index: u32,
    pub kind: u8,
    pub bounds: IndexRange,
}

pub struct Parameter {
    pub name: SymId,
    pub ty: TypeId,
    pub mode: ParamMode,
    pub scoped: bool,
    pub callback: bool,
}

pub struct Bound {
    pub trait_key: StableDefKey,
    pub receiver: TypeId,
    pub args: Rows[TypeId],
}

pub struct ContractClause {
    pub kind: u16,
    pub expression: u32,
    pub digest: Digest,
    pub source: Span,
}

pub struct ResolvedDecl {
    pub def: DefId,
    pub key: StableDefKey,
    pub kind: DeclKind,
    pub owner: Option[StableDefKey],
    pub visibility: Visibility,
    pub source: Span,
    pub name: SymId,
    pub generic_params: Rows[GenericParam],
    pub unresolved_types: Rows[u32],
    pub attributes: Rows[AttributeOutline],
}

pub struct DefSignature {
    pub def: DefId,
    pub key: StableDefKey,
    pub params: Rows[Parameter],
    pub result: TypeId,
    pub generic_params: Rows[GenericParam],
    pub bounds: Rows[Bound],
    pub contracts: Rows[ContractClause],
    pub effect_contract: EffectContract,
    pub abi: u16,
    pub visibility: Visibility,
    pub signature_digest: Digest,
    pub ownership_digest: Digest,
    pub layout_digest: Digest,
}

pub struct HirExpr {
    pub kind: u16,
    pub flags: u16,
    pub ty: TypeId,
    pub source: u32,
    pub a: u32,
    pub b: u32,
    pub c: u32,
    pub d: u32,
}

pub struct HirStmt {
    pub kind: u16,
    pub flags: u16,
    pub source: u32,
    pub a: u32,
    pub b: u32,
    pub c: u32,
}

pub struct HirLocal {
    pub name: SymId,
    pub ty: TypeId,
    pub scope: ScopeId,
    pub mode: ParamMode,
    pub source: u32,
    pub flags: u16,
}

pub struct HirBlock {
    pub scope: ScopeId,
    pub statements: IndexRange,
    pub tail: Option[ExprId],
}

pub struct CallSite {
    pub expression: ExprId,
    pub callee: CallTarget,
    pub arguments: IndexRange,
    pub substitutions: IndexRange,
    pub source: u32,
}

pub enum CallTarget {
    Direct(StableDefKey),
    Instance(InstanceKey),
    TraitSlot(StableDefKey, u32),
    Closure(StableDefKey),
    FunctionPointer(TypeId),
    Extern(StableDefKey),
    Unknown,
}

pub struct DefBodyHir {
    pub key: StableDefKey,
    pub signature: ContentRef[DefSignature],
    pub expressions: Rows[HirExpr],
    pub statements: Rows[HirStmt],
    pub blocks: Rows[HirBlock],
    pub locals: Rows[HirLocal],
    pub calls: Rows[CallSite],
    pub extra: Rows[u32],
    pub source_map: Rows[Span],
    pub root: BlockId,
    pub direct_effects: EffectSeed,
    pub body_digest: Digest,
}
```

A body has one independent local index space.

`ExprId(42)` in function A has no relationship to `ExprId(42)` in function B.

Every index escaping a definition must be paired with its stable definition or instance identity, appropriate body digest and schema.

Structural type interning occurs in T1. Inference variables, provisional substitutions and local manager evidence remain in T3.

## 4.4 Exact provider interfaces

```kova
package kova.sema

pub fn resolve_decl(
    mut cx: ProviderCtx,
    def: DefId
) -> Result[Published[ProviderOutput[ResolvedDecl]], Stop]

pub fn expand_derive(
    mut cx: ProviderCtx,
    def: DefId
) -> Result[Published[ProviderOutput[DerivedSet]], Stop]

pub fn check_signature(
    mut cx: ProviderCtx,
    def: DefId
) -> Result[Published[ProviderOutput[DefSignature]], Stop]

pub fn check_body(
    mut cx: ProviderCtx,
    def: DefId
) -> Result[Published[ProviderOutput[DefBodyHir]], Stop]

pub fn analyze_ownership(
    mut cx: ProviderCtx,
    subject: SemanticSubject
) -> Result[Published[ProviderOutput[OwnershipResult]], Stop]

pub fn solve_effect_scc(
    mut cx: ProviderCtx,
    key: EffectSccKey
) -> Result[Published[ProviderOutput[EffectSccResult]], Stop]

pub fn check_coherence(
    mut cx: ProviderCtx,
    bucket: CoherenceBucket
) -> Result[Published[ProviderOutput[CoherenceResult]], Stop]

pub fn instantiate(
    mut cx: ProviderCtx,
    key: InstanceKey
) -> Result[Published[ProviderOutput[SpecializedDefinition]], Stop]

pub fn finalize_definition(
    mut cx: ProviderCtx,
    subject: SemanticSubject
) -> Result[Published[ProviderOutput[DefinitionFacts]], Stop]
```

```kova
pub enum SemanticSubject {
    Definition(DefId),
    Instance(InstanceKey),
}

pub struct DefinitionFacts {
    pub key: StableDefKey,
    pub instance: Option[InstanceKey],
    pub signature: ContentRef[DefSignature],
    pub body: Option[ContentRef[DefBodyHir]],
    pub ownership: Option[ContentRef[OwnershipResult]],
    pub effects: ContentRef[EffectSummary],
    pub template: Option[ContentRef[GenericTemplate]],
    pub projections: ProjectionSet,
    pub codegen_eligible: bool,
    pub proof_eligible: bool,
}
```

`finalize_definition` joins already established semantic products. Its result has no transitive collection containing unrelated definitions.

### Provider execution contracts

| Provider | Mandatory reads | Published result | Re-execution trigger |
|---|---|---|---|
| `resolve_decl` | Outline header, namespace and import lookups | Resolved declaration | Header, visibility, namespace or lookup changes |
| `expand_derive` | Declaration shape, recipe, consulted fields, comptime reads | Deterministic generated definitions | Recipe, input shape or consulted dependency changes |
| `check_signature` | Resolved declaration, referenced type shapes, bounds, attribute contracts | Signature and public shape | Type, bound, layout, ABI or contract changes |
| `check_body` | Body syntax, own signature, referenced signatures, method selections | Definition-local typed body and direct seeds | Body change or actually consumed semantic fact change |
| `analyze_ownership` | Typed body, capabilities, layout, callee projections, solved suspension facts | BorrowProjection, CleanupPlan and witnesses | Ownership-relevant change |
| `solve_effect_scc` | Direct seeds, call topology, callback bindings, external summaries | SCC-local effect summaries | Changed seed, edge, actual callback or external effect |
| `check_coherence` | Trait/receiver bucket, visible impl heads and provenance | Legal candidates and overlap/orphan facts | Bucket membership or candidate-head change |
| `instantiate` | Generic template, exact arguments, implementation evidence, layouts | Specialized local definition | Template or substitution-dependent fact change |
| `finalize_definition` | Required immutable products of one subject | DefinitionFacts | Any consumed projection changes |

### Cycle policy

- Declaration indexing publishes unresolved shapes before semantic references are resolved.
- Mutually recursive nominal definitions resolve through declaration identities.
- Recursive calls consume checked signatures without demanding callee bodies.
- Effect recursion executes inside the SCC solver.
- Recursive generic instantiation uses the instance work graph.
- Recursive borrow-return provenance uses a conservative summary fixed point.
- Cyclic constant evaluation produces a deterministic diagnostic.
- Recursive unsized layout produces a deterministic diagnostic.
- Coherence never demands the bodies of competing implementations.

No provider may resolve a query cycle by exposing an incompletely initialized mutable result.

## 4.5 Resolution and signature checking

The current resolver iterates imported functions and reconstructs package-local records at `compiler/kova_hir_resolve_exports.kova:3794-3818`.

V2 resolves through indexed metadata.

```kova
pub enum Namespace {
    Value,
    Type,
    Trait,
    Method,
    Module,
    Recipe,
}

pub struct LookupKey {
    pub package_key: StablePkgKey,
    pub scope: Digest,
    pub namespace: Namespace,
    pub name: SymId,
}

pub enum LookupResult {
    Found(StableDefKey),
    Missing,
    Ambiguous(Rows[StableDefKey]),
    Inaccessible(StableDefKey),
}

pub fn lookup_name(
    mut cx: ProviderCtx,
    key: LookupKey
) -> Result[LookupResult, Stop]
```

Resolution records both successful and unsuccessful observations.

Every namespace inspected during precedence-based resolution contributes an edge. An outer-scope result cannot suppress a negative dependency on an inner namespace.

An imported declaration is loaded through its precise element in `PkgExportIndex`. Deserializing the transitive export closure is prohibited.

Signature checking performs:

1. Attribute target validation.
2. Type parameter declaration and canonicalization.
3. Parameter mode validation.
4. Type reference resolution.
5. Trait-bound construction.
6. ABI and layout constraints.
7. Ownership and capability classification.
8. Effect-contract construction.
9. Contract expression typing.
10. Signature projection publication.

The existing annotation-validation entry point is `compiler/kova_hir_resolve_exports.kova:1137-1150`.

Trusted SDK properties must flow from validated source provenance and host capabilities. Serialized declarations cannot self-authorize `verified_std_mem`.

## 4.6 Body checking

`check_body` replaces the package-wide pending-body loop visible at `compiler/kova_hir_check.kova:4852-5029`.

The body checker uses the following private workspace.

```kova
pub struct InferenceVar {
    pub parent: u32,
    pub rank: u16,
    pub binding: Option[TypeId],
    pub origin: u32,
}

pub struct TypeConstraint {
    pub lhs: TypeId,
    pub rhs: TypeId,
    pub kind: u8,
    pub source: u32,
}

pub struct InferenceState {
    pub variables: Vec[InferenceVar],
    pub pending: Vec[TypeConstraint],
    pub trail: Vec[u32],
    pub checkpoint: u32,
}

pub struct ScopeBinding {
    pub name: SymId,
    pub local: LocalId,
    pub scope: ScopeId,
    pub previous: Option[u32],
}

pub struct BodyWorkspace {
    pub inference: InferenceState,
    pub bindings: Vec[ScopeBinding],
    pub scope_stack: Vec[ScopeId],
    pub expressions: Vec[HirExpr],
    pub statements: Vec[HirStmt],
    pub calls: Vec[CallSite],
    pub locals: Vec[HirLocal],
    pub extra: Vec[u32],
}
```

The workspace collections are pre-sized and allocated according to the scratch policy in Section 5.8.

### Local decomposition

| Module | Responsibility | Existing reference |
|---|---|---|
| `sema/types/` | Canonical structural types, normalization, layout requests | `compiler/kova_hir_resolve_exports.kova:2349,2728` |
| `sema/inference/` | Union-find, substitution, coercion, speculative rollback | `compiler/kova_hir_check_expr.kova:1506` |
| `sema/calls/` | Argument mapping, overload selection, bound evidence | `compiler/kova_hir_check_call.kova:1515,2798,4924` |
| `sema/patterns/` | Pattern typing, exhaustiveness and reachability | `compiler/kova_hir_pattern.kova:2233,2385-2389` |
| `sema/closures/` | Captures, invocation permissions and escaping | `compiler/kova_hir_check_closures.kova:505-516,2386,3190` |
| `sema/contracts/` | Contract expression checking and post-effect validation | `compiler/kova_hir_contracts.kova:820-840,1028` |
| `sema/comptime/` | Typed constant evaluation and read sets | `compiler/kova_hir_check_const_eval.kova:52-65,1255` |

### Body-checking transaction

A successful body result must have:

- No unresolved inference variables in published types.
- Every local, expression and block reference within its owning body.
- A valid root.
- Resolved call targets or explicitly conservative dynamic targets.
- Explicit argument modes.
- Complete source mappings.
- Direct effect seeds independent of prior revisions.
- No scratch-backed data.

Errors produce a poisoned definition result with structured diagnostics. Independent definitions continue checking.

The provider increments `body_typecheck_executions` immediately after entering actual semantic body execution, before constructing inference state.

---

# 5. Borrow and ownership analysis

## 5.1 Architecture

The existing `BorrowState` contains closure loans, assignment reservations, branches, loop views, ownership state, field information, active defers and arena-lint state in one structure.

Evidence: `compiler/kova_hir_borrow.kova:285-325`.

V2 uses seven components over a shared, immutable body CFG.

```text
                    DefBodyHir
                        │
                        ▼
                 Ownership CFG
                        │
                        ▼
                   PlaceTable
                        │
                   FlowState
                        │
                   LoanGraph
                        │
                ViewProvenance
                        │
                SuspendAnalysis
                        │
                 CleanupBuilder
                        │
              QuiescenceAnalysis
                        │
                        ▼
        OwnershipResult / BorrowProjection
                     CleanupPlan
```

`cfg.kova` constructs the shared input graph. The seven components own distinct analysis state and outputs.

## 5.2 Shared CFG

```kova
pub enum EdgeKind {
    Fallthrough,
    TrueBranch,
    FalseBranch,
    MatchArm,
    GuardFailure,
    LoopBack,
    Break,
    Continue,
    Return,
    ErrorReturn,
    Suspend,
    Resume,
    Unwind,
    Cancel,
}

pub enum AccessKind {
    Read,
    Write,
    Move,
    Copy,
    Clone,
    BorrowShared,
    ReserveExclusive,
    ActivateExclusive,
    EndLoan,
    Initialize,
    Drop,
    Rebind,
    CursorAdvance,
    UnknownCall,
}

pub struct FlowEvent {
    pub kind: AccessKind,
    pub place: PlaceId,
    pub target: Option[PlaceId],
    pub origin: ExprId,
    pub source: u32,
    pub scope: ScopeId,
}

pub struct FlowBlock {
    pub events: IndexRange,
    pub successors: IndexRange,
    pub predecessors: IndexRange,
    pub scope: ScopeId,
}

pub struct FlowEdge {
    pub from: BlockId,
    pub to: BlockId,
    pub kind: EdgeKind,
    pub source: u32,
}

pub struct OwnershipCfg {
    pub blocks: Rows[FlowBlock],
    pub edges: Rows[FlowEdge],
    pub predecessor_edges: Rows[u32],
    pub events: Rows[FlowEvent],
    pub entry: BlockId,
    pub complete: bool,
}
```

CFG construction materializes actual jump edges for:

- Early returns.
- `?` error propagation.
- Loop break and continue.
- Guard failures.
- Short-circuit evaluation.
- Conditional `errdefer`.
- Coroutine suspension and cancellation.
- Manager boundaries.
- Exceptional unwind.

Repeated executions of one HIR expression in different cleanup paths receive distinct CFG event identities.

This preserves the behavior identified at `compiler/kova_hir_borrow.kova:10723-10803`.

## 5.3 Component 1 — PlaceTable

```kova
pub enum PlaceRoot {
    Local(LocalId),
    Parameter(u32),
    Global(StableDefKey),
    Temporary(ExprId),
    Capture(u32),
    Manager(u32),
}

pub enum PlaceStep {
    Field(u32),
    TupleField(u32),
    Variant(u32),
    Dereference,
    ConstantIndex(u32),
    DynamicIndex(ExprId),
    Subrange(u64, u64),
}

pub struct Place {
    pub root: PlaceRoot,
    pub parent: Option[PlaceId],
    pub step: Option[PlaceStep],
    pub ty: TypeId,
    pub depth: u16,
    pub generation: u32,
}

pub struct PlaceInterval {
    pub root: PlaceId,
    pub lo: u64,
    pub hi: u64,
    pub exact: bool,
}

pub struct PlaceTable {
    pub places: Vec[Place],
    pub root_places: Vec[PlaceId],
    pub first_child: Vec[u32],
    pub next_sibling: Vec[u32],
    pub intervals: Vec[PlaceInterval],
    pub hash_slots: Vec[u32],
}

pub enum AliasRelation {
    Equal,
    Disjoint,
    Overlap,
    Unknown,
}

pub fn intern_place(
    mut table: PlaceTable,
    place: Place
) -> Result[PlaceId, Stop]

@no_alloc
@no_suspend
pub fn compare_places(
    table: PlaceTable,
    left: PlaceId,
    right: PlaceId
) -> AliasRelation
```

### Alias rules

Two places are provably disjoint only when one of the following is established:

- Distinct independent allocation identities.
- Different non-overlapping fields of an appropriate aggregate.
- Proven-disjoint half-open intervals within the same backing identity.
- An authoritative capability and provenance witness establishes disjointness.

Different local variables alone do not establish disjointness if either may refer to the same backing resource.

Dereferences, dynamic indices, merged origins, unavailable layout information and unverified external identities remain conservative.

The current repository contains place-overlap handling at `compiler/kova_hir_borrow.kova:5455,5772,5837` and explicit interval facts at `compiler/hir_facts/fact_contract.kova:240-249,318-340`.

## 5.4 Component 2 — FlowState

```kova
pub enum InitState {
    Uninitialized,
    Initialized,
    Moved,
    MaybeInitialized,
    MaybeMoved,
    Poisoned,
}

pub struct PlaceState {
    pub init: InitState,
    pub generation: u32,
    pub owner: Option[PlaceId],
    pub initialized_prefix: u32,
    pub live_fields: IndexRange,
    pub reserved_mut: bool,
    pub needs_drop: bool,
}

pub struct FlowSnapshot {
    pub states: IndexRange,
    pub live_words: IndexRange,
    pub moved_words: IndexRange,
    pub reachable: bool,
}

pub struct FlowState {
    pub entry: Vec[FlowSnapshot],
    pub exit: Vec[FlowSnapshot],
    pub states: Vec[PlaceState],
    pub bits: Vec[u64],
    pub worklist: Vec[BlockId],
    pub queued: Vec[u8],
    pub changed: Vec[u32],
}
```

### Transfer rules

| Event | Required state | Result |
|---|---|---|
| Initialize | Uninitialized or permitted replacement | Initialized |
| Read | Definitely initialized | Unchanged |
| Move | Initialized, transfer permitted, no conflicting loan | Moved |
| Copy | Initialized with positive Copy evidence | Unchanged |
| Clone | Clone evidence and valid effect contract | Independent destination |
| Rebind | Existing obligation settled | Incremented generation |
| Partial field move | Field initialized, parent ownership permits | Field moved and parent partially invalidated |
| Drop | Committed, live and unpinned | Drop obligation consumed |

At joins:

- Definitely initialized requires initialization on every reachable incoming path.
- May-moved and may-loaned states use union.
- Definite ownership evidence uses intersection.
- Unreachable predecessors contribute no state.
- Distinct generations erase precise generation evidence.
- A poisoned state cannot grant an ownership permission.

Loops use a monotone worklist over finite state. No transfer may synthesize unbounded generations by incrementing a numeric counter on every dataflow iteration. Generations identify static definitions and bounded merged states.

## 5.5 Component 3 — LoanGraph

```kova
pub enum LoanKind {
    Shared,
    ExclusiveReservation,
    ExclusiveActive,
    CallbackWindow,
    ManagerLease,
}

pub struct Loan {
    pub owner: PlaceId,
    pub holder: PlaceId,
    pub kind: LoanKind,
    pub issued_event: u32,
    pub origin_event: u32,
    pub generation: u32,
    pub merged_origin: bool,
    pub interval: Option[PlaceInterval],
}

pub struct LoanConflict {
    pub loan: LoanId,
    pub competing_loan: Option[LoanId],
    pub access_event: u32,
    pub witness_event: u32,
    pub relation: AliasRelation,
}

pub struct LoanGraph {
    pub loans: Vec[Loan],
    pub generated: Vec[IndexRange],
    pub killed: Vec[IndexRange],
    pub loan_ids: Vec[LoanId],
    pub forward_live: Vec[u64],
    pub backward_needed: Vec[u64],
    pub conflicts: Vec[LoanConflict],
    pub queue: Vec[BlockId],
}
```

### Non-lexical lifetime algorithm

For each loan definition:

1. Compute the forward-reachable uses of the issued loan.
2. Stop propagation at holder redefinition, invalidating owner transition or definite loan termination.
3. Compute backwards holder liveness from actual reads and required cleanup uses.
4. Intersect reaching-definition state with backwards liveness.
5. Evaluate alias conflicts solely within the intersection.
6. Record the earliest stable witness for each distinct conflict.

The current lifetime engine describes this intersection explicitly at `compiler/hir_facts/lifetime_flow.kova:382-409`.

### Exclusive reservation

Reservation allows evaluation of dependent arguments that do not conflict with eventual exclusive activation.

Activation rejects any remaining overlapping shared or exclusive loan.

A failed activation cannot roll back unrelated ownership changes already committed by earlier argument evaluations.

Closure captures are tracked by captured place and access mode. A closure-wide classification cannot grant permission to every captured field.

Reference: `compiler/kova_hir_model.kova:62-78`.

## 5.6 Component 4 — ViewProvenance

```kova
pub enum ViewSourceKind {
    BorrowedSelf,
    BorrowedParameter,
    CopyParameterInline,
    ExternalCarrier,
    LocalStack,
    Temporary,
    FrozenShared,
    ProtectedLease,
    IndependentOwned,
    Unknown,
}

pub enum ViewPermission {
    Shared,
    Exclusive,
    Unknown,
}

pub enum Keepalive {
    LexicalScope,
    UniqueOwner,
    CheckedLease,
    SharedFrozenBlock,
    IslandActivation,
    TaskScope,
    Unknown,
}

pub struct ViewSource {
    pub kind: ViewSourceKind,
    pub source_parameter: Option[u32],
    pub backing: PlaceId,
    pub path: IndexRange,
    pub interval: Option[PlaceInterval],
    pub permission: ViewPermission,
    pub keepalive: Keepalive,
    pub generation: u32,
    pub invalidation_mask: u16,
    pub defining_item: StableDefKey,
}

pub struct ConditionalSources {
    pub condition_parameter: u32,
    pub true_mask: u64,
    pub false_mask: u64,
    pub union_mask: u64,
    pub precise: bool,
}

pub struct ViewProvenance {
    pub descriptors: Vec[ViewSource],
    pub by_place: Vec[IndexRange],
    pub source_ids: Vec[u32],
    pub conditions: Vec[ConditionalSources],
    pub projection_steps: Vec[PlaceStep],
    pub invalidations: Vec[u32],
}
```

This model preserves the source identity, generation, permission, range and invalidation witnesses currently represented by `HirViewDescriptor`.

Evidence: `compiler/hir_facts/borrow_views.kova:105-129`.

### Required behavior

- Returning a view into a local stack value or temporary is rejected.
- A by-value inline parameter cannot silently become an external backing owner.
- Forwarding through an external carrier requires an authoritative upstream projection.
- A view cannot outlive its backing owner, generation or callback window.
- A cursor advance invalidates previously issued row views unless a separate protected lease proves retention.
- A snapshot must establish independence from the original backing.
- Conditional projections select existing descriptors, preserving their witnesses.
- An `Err` or `None` variant cannot fabricate a borrow.
- Re-exporting a view preserves its original defining identity.

The existing conditional-source protocol distinguishes a valid empty mask from unavailable evidence and limits compact masks to 62 parameters.

Evidence: `compiler/hir_facts/borrow_views.kova:140-155`, `compiler/hir_facts/fact_wire.kova:482-500`.

V2 retains this limit for the initial compact interoperable projection representation. Larger precise source sets use an owned index-list extension. A consumer lacking that extension must return conservative unknown.

## 5.7 Component 5 — SuspendAnalysis

```kova
pub enum SuspendTransition {
    CheckOnlyPoll,
    ActualSuspend,
    WorkerMigration,
    CancelSettle,
    FrameExitReclaim,
}

pub enum SuspendHolder {
    ShortShared,
    Exclusive,
    FrozenShared,
    TaskScopeBound,
    ProtectedLease,
    IndependentOwned,
    Snapshot,
    OwnedCursor,
    BorrowedCursor,
    ClosureView,
    AmbientContext,
}

pub struct SuspendFact {
    pub event: u32,
    pub holder: PlaceId,
    pub kind: SuspendHolder,
    pub transition: SuspendTransition,
    pub keepalive_proven: bool,
    pub non_invalidation_proven: bool,
    pub lease_suspendable: bool,
    pub lease_send: bool,
    pub task_barrier: bool,
    pub captures_non_send: bool,
    pub frame_local: bool,
    pub unknown_external: bool,
    pub replays_arguments: bool,
    pub cleanup_order_valid: bool,
}

pub struct SuspendAnalysis {
    pub points: Vec[u32],
    pub live_places: Vec[IndexRange],
    pub place_ids: Vec[PlaceId],
    pub cases: Vec[SuspendFact],
    pub rejected: Vec[u32],
    pub frame_requirements: Vec[PlaceId],
}
```

The existing suspend matrix includes holder kind, transition, keepalive, invalidation, lease sendability, barrier and cleanup evidence at `compiler/hir_facts/borrow_views.kova:1073-1110`.

### Admission matrix

| Holder | Actual suspension | Migration | Frame reclaim |
|---|---|---|---|
| Short shared view | Reject unless a stronger independently represented guarantee applies | Reject | Reject |
| Exclusive mutable view | Reject unless verified suspend-safe capability applies | Reject by default | Reject |
| Frozen shared value | Require backing retention | Require Send/Sync evidence | Require independent owner |
| Protected lease | Require suspendability and retention | Additionally require Send | Require independent lease |
| TaskScope-bound value | Require dominating task barrier | Require Send | Require completed barrier |
| Independent owned value | Admit subject to type restrictions | Require Send | Transfer or drop |
| Borrowed cursor row | Reject outside window | Reject | Reject |
| Ambient-context borrow | Require explicit context lifetime evidence | Require migration evidence | Reject when frame-local |

A check-only poll does not automatically imply actual suspension.

A single generation comparison is insufficient to establish lifetime or non-invalidation across suspension.

`SuspendAnalysis` consumes solved effect facts. Unknown external suspension behavior cannot grant a no-suspend guarantee.

## 5.8 Scratch boundaries

The existing borrow driver creates per-body scratch while continuing to write diagnostics and attributes into package storage.

Evidence: `compiler/kova_hir_borrow.kova:11694-11709,11763-11786`.

V2 makes the entire analysis body temporary, including intermediate transfer and diagnostic collection state.

```kova
pub struct BorrowWorkspace {
    pub places: PlaceTable,
    pub flow: FlowState,
    pub loans: LoanGraph,
    pub views: ViewProvenance,
    pub suspension: SuspendAnalysis,
    pub cleanup: CleanupBuilder,
    pub quiescence: QuiescenceAnalysis,
}
```

### Allocation policy

| Allocation | Tier | Lifetime |
|---|---|---|
| Interned structural type | T1 | Intern generation |
| Immutable checked body | T2 | Query-result lease |
| BorrowProjection and CleanupPlan | T2 | Query-result lease |
| Body CFG | T3 | Ownership invocation |
| Place and flow tables | T3 | Ownership invocation |
| Loan traversal queue | T3/T4 | Loan traversal or reusable capacity |
| SCC worklist | T3 | SCC invocation |
| Published diagnostic arguments | T2 | Result lease |
| Mutable hash indexes and retained growable buffers | T4 | Worker lifetime under retention pressure |

The worker constructs `ScopeArena.with_policy(...)` using `RetainPolicy.FirstChunkOnly` inside a `MemLedger.with_scope()` activation.

This explicit selection is required because `ScopeArena.new()` routes through an adaptive policy by default.

Evidence: `std/mem/scope_arena.kova:395-419`, `std/mem/ledger.kova:1007`.

The existing `ScopeArena.step()` binds the active memory manager and installs an unwind guard at `std/mem/scope_arena.kova:454-462`.

### Provider boundary

```text
Pin immutable dependencies
Acquire scratch and publication grants
Enter ScopeArena.step()
    Construct CFG
    Build places
    Run initialization and move analysis
    Compute loans
    Compute view provenance
    Validate suspension
    Construct cleanup plan
    Validate quiescence
    Copy compact result into independent T2 builder
    Validate and freeze
Leave ScopeArena.step()
Commit query result
```

A nested query receives a distinct arena frame. Borrow-analysis scratch cannot remain live across suspension or asynchronous dependency acquisition.

The only values escaping a scratch step are:

- Scalar values.
- Stable IDs.
- Typed errors without scratch references.
- Independently owned frozen products.
- Explicitly retained external leases.

Growing `Vec` and hash table implementations must be backed by reclaimable worker storage or fixed-capacity segmented allocation.

---

# 6. CleanupPlan, quiescence and published borrowing facts

## 6.1 Component 6 — CleanupBuilder

```kova
pub enum CleanupExit {
    Normal,
    Error,
    Unwind,
    Cancel,
}

pub enum CleanupActionKind {
    RunDefer,
    RunErrDefer,
    DropValue,
    DropField,
    DropPrefix,
    AbortPartial,
    ReleaseLoan,
    ReleasePin,
    AwaitQuiescence,
    FinishManager,
    ReclaimStorage,
    TransferOwnership,
}

pub enum CleanupGuard {
    Always,
    Initialized(PlaceId),
    FieldLive(PlaceId, u32),
    PrefixNonEmpty(PlaceId),
    DropFlag(u32),
    GenerationMatches(PlaceId, u32),
    PathCondition(u32),
    Quiescent(u32),
}

pub struct CleanupAction {
    pub kind: CleanupActionKind,
    pub place: Option[PlaceId],
    pub source: u32,
    pub operation: u32,
    pub guard: CleanupGuard,
    pub initialized_prefix: Option[u32],
    pub generation: u32,
    pub manager_boundary: Option[u32],
}

pub struct CleanupRoute {
    pub edge: u32,
    pub exit: CleanupExit,
    pub source_scope: ScopeId,
    pub target_scope: Option[ScopeId],
    pub actions: IndexRange,
    pub required_flags: IndexRange,
    pub complete: bool,
}

pub struct DropFlag {
    pub place: PlaceId,
    pub bit: u32,
    pub initialized_at: u32,
    pub consumed_at: IndexRange,
}

pub struct CleanupBuilder {
    pub active_scopes: Vec[ScopeId],
    pub active_defers: Vec[StmtId],
    pub active_locals: Vec[LocalId],
    pub actions: Vec[CleanupAction],
    pub routes: Vec[CleanupRoute],
    pub flags: Vec[DropFlag],
    pub consumed_at: Vec[u32],
    pub active_managers: Vec[u32],
}

pub struct CleanupPlan {
    pub owner: StableDefKey,
    pub body_digest: Digest,
    pub actions: Rows[CleanupAction],
    pub routes: Rows[CleanupRoute],
    pub flags: Rows[DropFlag],
    pub consumed_at: Rows[u32],
    pub normal_routes: Rows[u32],
    pub error_routes: Rows[u32],
    pub unwind_routes: Rows[u32],
    pub cancel_routes: Rows[u32],
    pub exit_drop_mask: u8,
    pub complete: bool,
    pub digest: Digest,
}
```

### Required cleanup semantics

For every reachable exit edge:

1. Determine the precise lexical scopes being exited.
2. Execute eligible deferred actions in reverse registration order.
3. Execute `errdefer` on error paths according to the language's conditional-exit rules.
4. End dependent views before reclaiming their backing storage.
5. Drop initialized fields and locals exactly once in reverse destruction order.
6. Clean partially initialized aggregates using their initialized prefix or field bitmap.
7. Settle manager and external resource obligations.
8. Establish quiescence before storage reuse.
9. Transfer surviving ownership explicitly.

`Unwind` has its own route. The route contains operations guaranteed by the runtime's unwind protocol, including registered resource guards. Ordinary lexical `defer` must not be assumed to execute across a non-local runtime trap without supporting runtime evidence.

A cancellation request initiates the cancel route. Reclamation waits for the required completion evidence.

`?` creates a separate error route with no mutation of the success continuation.

Existing jump-edge and conditional-defer behavior is available at `compiler/kova_hir_borrow.kova:10723-10803`.

Manager exit distinctions are already modeled at `compiler/verify/manager_boundary.kova:9-15,37-53`.

## 6.2 Component 7 — QuiescenceAnalysis

```kova
pub enum ObjectPhase {
    Vacant,
    Partial,
    Live,
    Moved,
    RetiringPartial,
    RetiringLive,
    QuiescentPartial,
    QuiescentLive,
    Cleaned,
    Reclaimed,
}

pub struct ObjectIdentity {
    pub allocation: u32,
    pub slot: u32,
    pub generation: u32,
}

pub struct ObjectState {
    pub identity: ObjectIdentity,
    pub phase: ObjectPhase,
    pub owner: PlaceId,
    pub live_fields: IndexRange,
    pub initialized_prefix: u32,
    pub pins: u32,
    pub external_writes: u32,
    pub needs_drop: bool,
    pub external_seen: bool,
    pub quiescence_witness: Option[u32],
}

pub struct PinState {
    pub id: u32,
    pub object: ObjectIdentity,
    pub owner: PlaceId,
    pub external_write: bool,
    pub completed: bool,
    pub released: bool,
}

pub struct QuiescenceWitness {
    pub object: ObjectIdentity,
    pub exit: CleanupExit,
    pub event: u32,
    pub remaining_pins: u32,
    pub remaining_writes: u32,
    pub cleanup_complete: bool,
    pub reusable: bool,
}

pub struct QuiescenceAnalysis {
    pub objects: Vec[ObjectState],
    pub pins: Vec[PinState],
    pub witnesses: Vec[QuiescenceWitness],
    pub violations: Vec[u32],
    pub pending: Vec<u32>,
}
```

The current lifecycle analyzer already distinguishes independent allocation, initialization, commit, partial abort, move, late completion, pin release, drop, quiescence and storage reuse operations.

Evidence: `compiler/hir_facts/drop_quiescence.kova:20-78,231-242,699-778`.

### State machine

```text
Vacant → Partial → Live
             │       │
             │       ├── Move → New owning place
             │       │
             ▼       ▼
       RetiringPartial / RetiringLive
                     │
          settle external operations
                     │
                     ▼
       QuiescentPartial / QuiescentLive
                     │
              AbortPartial / Drop
                     │
                     ▼
                  Cleaned
                     │
               ReclaimStorage
                     │
                     ▼
                 Reclaimed
```

### Mandatory invariants

```text
external_writes <= pins

reusable ⇒
    cleanup_complete
    && pins == 0
    && external_writes == 0
    && generation_matches
    && required_quiescence_witness_present

drop_count(object_generation) <= 1

moved_from_place ⇒ no further Drop by that place

partial_object ⇒ no whole-object Drop

reclaimed ⇒ no future access in the same generation
```

Early return, cancellation and timeout cannot independently establish external completion.

The end-of-trace analysis rejects lost cleanup obligations and unreleased pins, following `compiler/hir_facts/drop_quiescence.kova:781-792`.

## 6.3 BorrowProjection

The following is the published inter-definition ownership ABI.

```kova
pub enum ParamRole {
    Unknown,
    CopyValue,
    BorrowShared,
    BorrowExclusive,
    MoveHandoff,
    ExternalProjectionCarrier,
}

pub enum ReturnOrigin {
    Unknown,
    IndependentOwned,
    ParameterBorrow,
    ParameterExternalForward,
    ForbiddenLocal,
}

pub enum CallPermission {
    Unknown,
    Shared,
    Mutable,
    OnceMove,
}

pub enum ReleaseOwner {
    Unknown,
    Caller,
    Callee,
    Manager,
}

pub enum ProjectionCoverage {
    Exact,
    ConservativeUnknown,
}

pub struct ParameterProjection {
    pub index: u32,
    pub role: ParamRole,
    pub access: ViewPermission,
    pub keepalive: Keepalive,
    pub required_live: bool,
    pub required_quiescent: bool,
    pub handoff: bool,
}

pub struct PublicPathStep {
    pub kind: u8,
    pub field: SymId,
    pub index: u32,
}

pub struct ReturnProjection {
    pub origin: ReturnOrigin,
    pub source_parameter: Option[u32],
    pub source_mask: Option[u64],
    pub source_list: Rows[u32],
    pub condition: Option[ConditionalSources],
    pub path: Rows[PublicPathStep],
    pub permission: ViewPermission,
    pub keepalive: Keepalive,
    pub invalidation_mask: Option[u16],
    pub defining_item: StableDefKey,
}

pub struct OutputProjection {
    pub target_parameter: u32,
    pub sources: ReturnProjection,
}

pub struct CaptureProjection {
    pub field: SymId,
    pub source_parameter: Option[u32],
    pub origin: ReturnOrigin,
    pub permission: CallPermission,
    pub invalidation_mask: Option[u16],
    pub release_owner: ReleaseOwner,
}

pub struct SuspendProjection {
    pub may_suspend: bool,
    pub requires_pinned_backing: bool,
    pub requires_task_barrier: bool,
    pub requires_send: bool,
    pub forbids_argument_replay: bool,
    pub cancel_quiescent: bool,
}

pub struct BorrowProjection {
    pub defining_item: StableDefKey,
    pub target_digest: Digest,
    pub parameters: Rows[ParameterProjection],
    pub returned: ReturnProjection,
    pub outputs: Rows[OutputProjection],
    pub captures: Rows[CaptureProjection],
    pub captures_known: bool,
    pub suspension: SuspendProjection,
    pub precondition_mask: Option[u16],
    pub handoff_mask: Option[u64],
    pub exit_drop_mask: Option[u8],
    pub cleanup_digest: Digest,
    pub unknown_flags: u16,
    pub coverage: ProjectionCoverage,
    pub digest: Digest,
}

pub struct OwnershipResult {
    pub projection: BorrowProjection,
    pub cleanup: CleanupPlan,
    pub suspend_facts: Rows[SuspendFact],
    pub quiescence: Rows[QuiescenceWitness],
    pub conflicts: Rows[LoanConflict],
    pub ownership_digest: Digest,
}
```

The current borrow pass exports return masks and conditional masks using string attributes at `compiler/kova_hir_borrow.kova:11790-11822`.

V2 publishes those facts directly.

### Fact encoding

The initial v2 schema preserves the following existing numeric meanings.

| Invalidation trigger | Bit |
|---|---:|
| Owner write | 1 |
| Owner move | 2 |
| Owner drop | 4 |
| Cursor advance | 8 |
| Scope exit | 16 |
| Rebind | 32 |
| Unknown call | 64 |

| Call precondition | Bit |
|---|---:|
| Live input | 1 |
| Quiescent input | 2 |
| Disjoint mutable arguments | 4 |
| Pinned backing | 8 |
| No-suspend caller | 16 |

| Exit-drop coverage | Bit |
|---|---:|
| Normal | 1 |
| Error | 2 |
| Cancel | 4 |
| Unwind | 8 |

Source: `compiler/hir_facts/fact_contract.kova:395-461`.

An important wire distinction is preserved. The older `FACT_CLEANUP_*` group at lines 269–277 covers normal, error and cancel. The newer exit-drop group at lines 443–447 additionally covers unwind. V2's `exit_drop_mask` follows the four-bit group.

### Unknown evidence

```kova
pub const UNKNOWN_PROJECTION: u16 = 1
pub const UNKNOWN_INVALIDATION: u16 = 2
pub const UNKNOWN_CAPTURE_ENV: u16 = 4
pub const UNKNOWN_PRECONDITION: u16 = 8
pub const UNKNOWN_EXIT_DROP: u16 = 16
pub const UNKNOWN_OLD_FORMAT: u16 = 32
pub const UNKNOWN_TARGET: u16 = 64
pub const UNKNOWN_DYNAMIC: u16 = 128
pub const UNKNOWN_RECURSIVE_GENERIC: u16 = 256
```

A missing value uses `None`. A proven empty mask uses `Some(0)`.

Cross-package call admission must verify the target, defining origin, relevant capability bits, live inputs, quiescence, mutable disjointness, pinning and suspension constraints.

Existing checks are implemented at `compiler/hir_facts/fact_wire.kova:422-524`.

Unknown facts cannot grant independent ownership, copyability, no-alias permission, suspension safety or storage reuse.

### Recursive projection inference

For recursive definition groups:

1. Initialize unresolved return provenance conservatively.
2. Analyze local return constructors symbolically against formal parameter sources.
3. Solve source relations using the recursive call graph.
4. Require independently justified owned-return facts.
5. Preserve unknown for unresolved source relations.
6. Reject circular attempts to establish ownership or independent backing without a base witness.
7. Recompute from fresh local relations whenever a member changes.

The result digest includes all caller-visible semantic fields. Private CFG event IDs are excluded.

---

# 7. Five-dimensional effects and coherence

## 7.1 Effect representation

Existing effect declarations explicitly identify the five dimensions at `compiler/kova_hir_model.kova:55-60`. The target mask is represented at `compiler/kova_hir_effects.kova:647-681`.

V2 uses a dense five-bit may-effect lattice.

```kova
package kova.sema.effects

pub const FX_IO: u8 = 1
pub const FX_IMPURE: u8 = 2
pub const FX_ALLOC: u8 = 4
pub const FX_SUSPEND: u8 = 8
pub const FX_PANIC: u8 = 16

pub const FX_BOTTOM: u8 = 0
pub const FX_TOP: u8 = 31

pub struct EffectMask {
    pub bits: u8,
}

pub struct EffectContract {
    pub forbidden: u8,
    pub effects_of: u16,
    pub declared: u8,
    pub verified_exemption: u8,
}

pub struct EffectTerm {
    pub unconditional: u8,
    pub callback_dependencies: [5]u16,
}

pub struct EffectSeed {
    pub term: EffectTerm,
    pub reasons: Rows[EffectReason],
    pub complete: bool,
}

pub struct EffectReason {
    pub dimension: u8,
    pub source: u32,
    pub operation: u16,
    pub callee: Option[StableDefKey],
}

pub struct EffectSummary {
    pub owner: StableDefKey,
    pub instance: Option[InstanceKey],
    pub term: EffectTerm,
    pub inferred: EffectMask,
    pub contract: EffectContract,
    pub complete: bool,
    pub digest: Digest,
}
```

### Lattice definition

```text
D = {IO, Impure, Alloc, Suspend, Panic}

L = powerset(D)

bottom = ∅
top    = D

A ⊑ B  ⇔  (A.bits & B.bits) == A.bits
A ⊔ B  =  normalize(A.bits | B.bits)
A ⊓ B  =  normalize(A.bits & B.bits)
```

Normalization adds `FX_IMPURE` whenever `FX_IO` is present, matching the existing language behavior at `compiler/kova_hir_effects.kova:785-805`.

```kova
@pure
@no_alloc
@no_suspend
pub fn normalize_effects(bits: u8) -> u8 {
    let bounded = bits & FX_TOP
    if (bounded & FX_IO) != 0 {
        return bounded | FX_IMPURE
    }
    return bounded
}

@pure
@no_alloc
@no_suspend
pub fn join_effects(a: u8, b: u8) -> u8 {
    return normalize_effects(a | b)
}
```

### Contract mapping

| Annotation | Forbidden bits |
|---|---:|
| `@no_io` | `FX_IO` |
| `@pure` | `FX_IO \| FX_IMPURE` |
| `@no_alloc` | `FX_ALLOC` |
| `@no_suspend` | `FX_SUSPEND` |
| `@no_panic` | `FX_PANIC` |

`@pure` leaves allocation, suspension and panic as separate dimensions.

A no-suspend operation may still block an OS thread. Blocking classification remains a separate resource and scheduling fact.

The holistic blueprint identifies this distinction and incomplete panic coverage at line 34. Unknown or uncovered panic behavior must conservatively set `FX_PANIC`.

Capabilities such as filesystem, network and FFI access remain orthogonal to the five-dimensional lattice.

## 7.2 Callback polymorphism

```kova
pub enum CallbackBinding {
    Direct(StableDefKey),
    Closure(StableDefKey),
    Formal(u8),
    KnownMask(u8),
    Dynamic(TypeId),
    Unknown,
}

pub struct CallbackActual {
    pub parameter: u8,
    pub binding: CallbackBinding,
}

pub struct EffectEdge {
    pub caller: u32,
    pub callee: u32,
    pub callbacks: IndexRange,
    pub source: u32,
    pub kind: u8,
}

pub struct EffectGraph {
    pub members: Rows[SemanticSubject],
    pub edges: Rows[EffectEdge],
    pub outgoing: Rows[IndexRange],
    pub incoming: Rows[IndexRange],
    pub reverse_edges: Rows[u32],
    pub callbacks: Rows[CallbackActual],
    pub seeds: Rows[EffectSeed],
}
```

For each dimension `d`, an effect term denotes:

```text
E[d](actuals) =
    unconditional[d]
    OR
    any(actuals[p][d]
        for p selected by callback_dependencies[d])
```

When a formal callback is forwarded to another `@effects_of` parameter, substitute its symbolic dependency column into the callee term.

When a concrete closure is supplied, substitute its solved summary.

When a callback target is unknown, use the conservative effect mask allowed by its validated function type. Without sufficient type evidence, use `FX_TOP`.

The current implementation propagates callback target edges and all five possible effects at `compiler/kova_hir_effects.kova:1308-1345`.

### Callback declaration policy

The inspected resolver currently supports callback indices through 63 at `compiler/kova_hir_resolve.kova:168-213`.

The annotation guide specifies distinct callable parameters among the first 16 positions at `docs/annotations.md:134-155`. The holistic blueprint repeats that restriction at line 34.

**SDD-04-D02** adopts the documented first-16 rule.

- `effects_of` uses a `u16` parameter mask.
- Repeated names are invalid.
- Non-callable parameters are invalid.
- Index 16 or higher is invalid.
- Callback storage, return, indirect escape or unsupported capture is invalid.
- Immediate invocation and verified forwarding remain permitted.

The current escape diagnostic is visible at `compiler/kova_hir_check_closures.kova:505-516`.

## 7.3 Tarjan SCC construction

```kova
pub struct EffectSccKey {
    pub members_digest: Digest,
    pub topology_digest: Digest,
}

pub struct TarjanFrame {
    pub node: u32,
    pub next_edge: u32,
    pub parent: Option[u32],
}

pub struct EffectSccFrame {
    pub index: Vec[u32],
    pub lowlink: Vec[u32],
    pub on_stack: Vec[u8],
    pub stack: Vec[u32],
    pub dfs: Vec[TarjanFrame],
    pub component_of: Vec[u32],
    pub values: Vec[EffectTerm],
    pub worklist: Vec[u32],
    pub queued: Vec[u8],
}

pub struct EffectSccResult {
    pub key: EffectSccKey,
    pub summaries: Rows[EffectSummary],
    pub iteration_count: u64,
    pub changed_members: Rows[u32],
}
```

### Graph construction

The body checker produces direct seeds and reachable semantic call edges, including:

- Direct calls.
- Closure invocations.
- Trait dispatch candidates.
- Callback invocation and forwarding.
- Specialized generic calls.
- Implicit destructor calls.
- Manager finalization.
- External and dynamic effects.

The graph uses deterministic node ordering by stable subject identity.

`TarjanFrame` implements iterative DFS to avoid native call-stack exhaustion.

```text
for each unvisited definition v in stable order
    assign index[v] and lowlink[v]
    push v onto the active stack
    push DFS frame(v)

    while DFS stack is nonempty
        inspect the next outgoing edge v → w

        if w is unvisited
            initialize w
            push frame(w)

        else if w is on the active stack
            lowlink[v] = min(lowlink[v], index[w])

        when a frame finishes
            propagate child lowlink to its parent

            if lowlink[v] == index[v]
                pop through v
                emit one SCC
```

Dependencies external to a component are solved first.

SCC identity is derived from canonical member identities and graph topology. DFS visitation numbers are disposable.

Complexity is `O(V + E)`.

The existing RTS engine already contains an iterative Tarjan implementation at `compiler/rts/dep_graph.kova:362-458`. A generic, storage-independent CSR traversal primitive may be shared after differential qualification.

## 7.4 Fresh-seed fixed point

For member `v`:

```text
Fv(X) =
    DirectSeed(v)
    ⊔ ExternalSummaries(v)
    ⊔ ⋁ substitute(X[w], callback_bindings(v,w))
```

On every affected SCC recomputation:

```text
for v in SCC
    X[v] = DirectSeed(v) ⊔ ExternalSummaries(v)
    enqueue(v)

while worklist is nonempty
    v = dequeue()
    candidate = Fv(X)

    assert X[v] ⊑ candidate

    if candidate != X[v]
        X[v] = candidate
        enqueue all intra-SCC callers of v
```

Previous-revision inferred effects cannot participate in initialization.

For a concrete five-bit group, each member can gain at most five bits. For a symbolic term with five unconditional bits and five 16-bit callback columns, each member can gain at most 85 bits.

A bound on successful term changes is therefore `85 × member_count`.

Worklist execution also charges edge visits against its request grant.

### Edge removal

Suppose:

```text
A → B → C
↑   │
└───┘
```

`C` allocates. `A` and `B` acquire `FX_ALLOC`.

If `B → C` is removed, the new solution for the recursive group starts from current direct seeds. Retaining the previous allocation bit would produce an unsound stale result.

Topology changes must detect both SCC merges and SCC splits. The coordinator invalidates impacted condensation-graph regions and their dependent summaries.

The existing reverse propagation machinery is visible at `compiler/kova_hir_effects.kova:2682-2739`. V2 makes its seed and revision protocol explicit.

### Effect diagnostics

After convergence:

1. Compare inferred bits against forbidden contract bits.
2. Select a deterministic shortest witness chain.
3. Break equal-length ties by stable definition key and source order.
4. Validate callback requirements.
5. Validate trait method compatibility.
6. Revalidate helpers used by executable and logical contracts.

The final requirement preserves the existing post-effect contract check at `compiler/kova_hir_contracts.kova:820-840`.

## 7.5 Coherence and negative dependencies

```kova
pub enum ReceiverHead {
    Nominal(StableDefKey),
    Primitive(u16),
    Tuple(u16),
    Array,
    Slice,
    Reference,
    Pointer,
    Function,
    Wildcard,
}

pub struct CoherenceBucket {
    pub trait_key: StableDefKey,
    pub receiver: ReceiverHead,
}

pub struct ImplHead {
    pub defining_package: StablePkgKey,
    pub impl_key: StableDefKey,
    pub trait_key: StableDefKey,
    pub receiver: StableTypeKey,
    pub bounds_digest: Digest,
    pub head_digest: Digest,
    pub origin: Span,
}

pub enum CoherenceViolation {
    Orphan(StableDefKey),
    Overlap(StableDefKey, StableDefKey),
    InvalidHead(StableDefKey),
    InconsistentIdentity(StableDefKey),
}

pub struct CoherenceResult {
    pub bucket: CoherenceBucket,
    pub legal: Rows[ImplHead],
    pub violations: Rows[CoherenceViolation],
    pub digest: Digest,
}

pub struct NegativeLookup {
    pub namespace: Namespace,
    pub bucket_digest: Digest,
    pub name: SymId,
    pub receiver: Option[StableTypeKey],
    pub observed_membership: Digest,
}
```

### Algorithm

1. Normalize trait identity through imports and re-exports.
2. Normalize the receiver's nominal head.
3. Retrieve exact and applicable wildcard buckets.
4. Register dependency reads before filtering candidates.
5. Validate canonical identities and provenance.
6. Enforce the orphan rule.
7. Alpha-rename competing implementation variables into separate spaces.
8. Attempt structural unification.
9. Evaluate sufficient constraints to prove incompatibility.
10. Reject overlapping candidates when disjointness cannot be established.
11. Publish legal members and an independently hashed `ImplSetDigest`.

The current implementation performs nominal receiver validation and orphan checks at `compiler/kova_hir_coherence.kova:1094-1128` and overlap checks at lines 1149–1161.

### Negative dependency registration

A lookup yielding `Missing`, a failed higher-priority method search, a missing trait implementation or an empty namespace creates an explicit negative dependency.

```text
MethodResolution(T, "read")
    reads inherent-method bucket(T, "read")
    reads visible trait buckets(T, "read")
    reads wildcard buckets
    reads namespace membership
```

Adding an inherent method must invalidate a previously selected extension method when precedence changes.

Adding a previously missing implementation must invalidate the previous error, fallback or negative bound result.

Adding an unrelated implementation to another receiver bucket must preserve existing consumers.

---

# 8. Derive expansion and cross-package monomorphization

## 8.1 Deterministic derive expansion

The current derive pass constructs mutable maps, synthetic source buffers, origins and injected import aliases at `compiler/kova_hir_derive.kova:3282-3317`.

V2 uses a typed expansion product.

```kova
pub struct DeriveInvocation {
    pub owner: StableDefKey,
    pub recipe: StableDefKey,
    pub invocation_key: Digest,
    pub arguments_digest: Digest,
    pub recipe_version: Digest,
    pub source: Span,
}

pub struct DerivedItemKey {
    pub owner: StableDefKey,
    pub recipe: StableDefKey,
    pub invocation_key: Digest,
    pub item_kind: DeclKind,
    pub member_path: Digest,
    pub ordinal: u32,
}

pub struct DerivedItem {
    pub identity: DerivedItemKey,
    pub key: StableDefKey,
    pub declaration: ContentRef[ResolvedDecl],
    pub body: Option[ContentRef[AstArena]],
    pub origin: Span,
    pub output_digest: Digest,
}

pub struct DerivedSet {
    pub owner: StableDefKey,
    pub items: Rows[DerivedItem],
    pub consulted_inputs: Rows[DependencyRead],
    pub name_digest: Digest,
    pub impl_digest: Digest,
    pub expansion_digest: Digest,
}
```

### Derived identity

```text
DerivedDefKey =
    H("kova.derived-item.v2",
      owner StableDefKey,
      recipe StableDefKey,
      stable invocation identity,
      generated declaration kind,
      canonical member path,
      recipe-local ordinal)
```

The ordinal differentiates otherwise identical generated identities within one invocation. Recipes must emit items in deterministic semantic order.

The recipe's implementation version and consulted input contents enter the expansion digest. They do not independently rename a semantically identical generated method.

Derived outputs carry a source-origin chain referencing the owner, recipe and invocation.

### Expansion rules

- Builtin recipes emit typed declaration and body records directly.
- Executable recipes are evaluated through the injected comptime service.
- Positive and negative comptime read sets become query dependencies.
- Generated methods participate in ordinary resolution and coherence.
- Generated implementations receive ordinary orphan and overlap checks.
- A duplicate derived and handwritten implementation is a coherence error.
- Recursion and expansion work are bounded by a request-owned budget.
- A failed expansion publishes diagnostics and no trusted partial generated namespace.

Generated declarations are available before the signature and method lookup stages that consume them.

Expansion is demand-driven. Looking up one type's derived method cannot trigger expansion of all unrelated package types.

## 8.2 Immutable GenericTemplate

The existing monomorphizer accepts `DomainVec[TypedHir]` at `compiler/kova_hir_mono.kova:2428-2452`. Its cross-package helper reconstructs source function bodies in the destination HIR at `compiler/kova_hir_mono_xpkg.kova:1533-1550`.

These interfaces are removed.

```kova
pub enum TemplateReference {
    TypeParameter(u32),
    ConstParameter(u32),
    EffectParameter(u32),
    BoundEvidence(u32),
    Definition(StableDefKey),
    ConcreteType(StableTypeKey),
}

pub struct TemplateRelocation {
    pub row_kind: u16,
    pub row: u32,
    pub field: u16,
    pub target: TemplateReference,
}

pub struct GenericTemplate {
    pub defining_item: StableDefKey,
    pub signature: ContentRef[DefSignature],
    pub body: ContentRef[DefBodyHir],
    pub type_parameters: Rows[GenericParam],
    pub const_parameters: Rows[GenericParam],
    pub effect_parameters: Rows[u32],
    pub bounds: Rows[Bound],
    pub relocations: Rows[TemplateRelocation],
    pub referenced_definitions: Rows[StableDefKey],
    pub required_layouts: Rows[StableTypeKey],
    pub contract_digest: Digest,
    pub template_digest: Digest,
    pub schema: u32,
}

pub struct ConstArgument {
    pub ty: StableTypeKey,
    pub value_digest: Digest,
}

pub struct ImplEvidence {
    pub trait_key: StableDefKey,
    pub impl_key: StableDefKey,
    pub receiver: StableTypeKey,
    pub substitution_digest: Digest,
    pub bucket_digest: Digest,
}

pub struct InstanceArguments {
    pub types: Rows[StableTypeKey],
    pub comptime: Rows[ConstArgument],
    pub effects: Rows[EffectMask],
    pub evidence: Rows[ImplEvidence],
}

pub struct InstanceKey {
    pub generic: StableDefKey,
    pub type_args: Digest,
    pub comptime_args: Digest,
    pub effect_args: Digest,
    pub impl_evidence: Digest,
    pub target: Digest,
    pub abi: Digest,
}

pub struct SubstitutionEnv {
    pub type_args: Vec[TypeId],
    pub const_args: Vec[ConstArgument],
    pub effect_args: Vec[EffectMask],
    pub evidence: Vec[ImplEvidence],
    pub type_memo: Vec[TypeId],
    pub local_remap: Vec[LocalId],
}

pub enum InstanceOwnership {
    DefiningPackage(StablePkgKey),
    ConsumingPackage(StablePkgKey),
    SharedCanonical(StablePkgKey),
}

pub struct SpecializedDefinition {
    pub key: InstanceKey,
    pub template: ContentRef[GenericTemplate],
    pub arguments: ContentRef[InstanceArguments],
    pub signature: ContentRef[DefSignature],
    pub body: ContentRef[DefBodyHir],
    pub ownership: InstanceOwnership,
    pub dependencies: Rows[DependencyRead],
    pub substitution_digest: Digest,
}
```

### Identity and invalidation

The stable `InstanceKey` identifies the requested specialization.

Its action key additionally includes:

```text
TemplateDigest
RequiredLayoutDigests
ReferencedSignatureDigests
ApplicableBorrowDigests
ApplicableEffectDigests
ImplSetDigests
ContractDigest
ComptimeReadSetDigest
SpecializationPolicyDigest
CompilerSchema
```

A template implementation edit invalidates the specialization while retaining the logical identity of its instantiated symbol where ABI permits.

### Specialization algorithm

1. Resolve the template element through `PkgExportIndex`.
2. Pin its immutable image.
3. Validate the defining package and metadata provenance.
4. Validate argument counts, target, layouts and evidence.
5. Construct a local `SubstitutionEnv`.
6. Normalize every substituted structural type through the intern pool.
7. Resolve template relocations.
8. Emit only the destination instance's specialized body and signature.
9. Record newly discovered specialization requests in the instance work graph.
10. Run the ordinary effect, ownership and finalization providers for the instance.
11. Freeze its immutable products.
12. Release the template lease after publication dependencies have been retained.

Nested generic calls do not copy all source declarations. References to upstream private implementation details remain stable, restricted metadata references with defining-package provenance.

### Instance recursion

```text
Absent → Requested → Substituting → BodyReady
                                → SolvingFacts
                                → Published
                                → Failed
```

A recursive request for the same in-progress `InstanceKey` receives a symbolic instance reference.

Expanding recursion that creates continuously different keys is subject to a deterministic maximum specialization depth and node budget. Exhaustion reports the complete bounded instantiation origin chain.

### Shared-instance ownership

Shareability requires:

- All exposed nominal arguments are eligible for cross-package sharing.
- No package-private nominal type leaks through the symbol.
- The implementation evidence is compatible with the selected owner.
- Target, ABI and relevant layout digests match.
- The ownership decision is deterministic across worker counts.

The current sharing design already distinguishes public reachability and private type leakage at `compiler/kova_hir_share_generics.kova:1-8`.

The selected owner is recorded in the specialization result and CGU summary. Emission ownership cannot depend on which parallel worker requested the instance first.

---

# 9. Formal verification architecture

## 9.1 Verification boundaries

Verification consumes immutable definition products and explicit proof inputs. It has no mutable access to semantic query products.

```text
DefinitionFacts
    + Contract clauses
    + Ownership and cleanup facts
    + Semantic call closure
    + Target and layout
    + Trusted environment
            │
            ▼
      ProofObligation
            │
            ▼
       Typed SMT DAG
            │
            ▼
       Z3Supervisor
            │
            ▼
      SolverOutcome
            │
            ├── Diagnostic report
            ├── Validated artifact
            └── Live proof admission
```

The existing proof API distinguishes exact, inductive and bounded proof kinds at `compiler/verify/proof_api.kova:9-16`.

V2 preserves this distinction through every layer.

## 9.2 Exact seven-module split of `hir_to_smt.kova`

The existing file has 7,836 lines. Its implementation is divided according to ownership of verification domains.

| New module | Responsibility | Existing source anchors |
|---|---|---|
| `verify/smt/context.kova` | VC context, symbolic values and states, coverage, unsupported obligations, origin tracking | `hir_to_smt.kova:124-1043` |
| `verify/smt/memory.kova` | Places, projection evaluation, array access, symbolic declarations, state merges | `hir_to_smt.kova:1044-1928` |
| `verify/smt/expressions.kova` | Equality, pattern tests, arithmetic, builtin operations and ordinary expression evaluation | `hir_to_smt.kova:1929-2750,4570-5396` |
| `verify/smt/contracts.kova` | Ghost values, axiom recognition, standard contracts, trusted premise accounting, nested invariants and `old` | `hir_to_smt.kova:2751-3590,6652-7138` |
| `verify/smt/calls.kova` | Rank, frame permissions, call contexts, inlining, manager callbacks and scope cleanup | `hir_to_smt.kova:3591-4569` |
| `verify/smt/control_flow.kova` | Loop havoc, invariant induction, bounded execution, statements, blocks and exit merging | `hir_to_smt.kova:5397-6269` |
| `verify/smt/obligations.kova` | Stable fingerprints, semantic closure binding, VC construction, rendering and immutable bundle publication | `hir_to_smt.kova:6270-6651,7139-7836` |

All table paths refer to `compiler/verify/`.

### Dependency protocol

`context` and `memory` provide low-level symbolic operations.

`expressions`, `calls` and `control_flow` communicate using an explicit evaluator dispatch interface implemented by the verification coordinator. This prevents cyclic package imports.

The existing formula interning service at `compiler/verify/smt_dag.kova:9-74,148-182` becomes the canonical typed term repository.

SMT-LIB text is generated at the solver boundary.

### Symbolic contracts

- Runtime integers use bit-vector semantics of their declared widths.
- Checked arithmetic produces explicit safety obligations.
- Memory reads require valid range, alignment, permissions and initialization.
- Mutable call effects havoc affected locations unless a sufficient frame proof exists.
- Branch joins preserve path predicates.
- Unsupported operations produce explicit incomplete obligations.
- Unrecognized builtin assumptions cannot be silently emitted.
- A failed verifier capability check never produces a successful proof result.

Loop verification with attached invariants generates base, inductive step and exit obligations. The existing implementation explicitly begins inductive checking at `compiler/verify/hir_to_smt.kova:5590-5617`.

Loops without sufficient invariants may use bounded verification for diagnostic purposes. Bounded completion cannot establish an exact proof.

## 9.3 Exact six-module split of `verify_obs_conflict.kova`

| New module | Responsibility | Existing source anchors |
|---|---|---|
| `verify/conflict/model.kova` | Schemas, ledger records, observation records, recovery inputs, witnesses, decisions | `verify_obs_conflict.kova:50-740` |
| `verify/conflict/codec.kova` | Strict JSON decoding, canonical verdicts, witness preservation, receipt integrity and artifact ingestion | `verify_obs_conflict.kova:741-965,1177-2275` |
| `verify/conflict/ledger.kova` | Dependency normalization, honesty invariants, consumer traversal, quarantine and graph binding | `verify_obs_conflict.kova:966-1176,4014-4063` |
| `verify/conflict/adjudication.kova` | Observation classification, build coexistence, specification drift, contradiction and tripartite evidence | `verify_obs_conflict.kova:2276-2840,3996-4013` |
| `verify/conflict/recovery.kova` | Recovery matching, blocking upstream dependencies, receipt admission and revocation | `verify_obs_conflict.kova:2841-3199,4064-4078` |
| `verify/conflict/report.kova` | Reconciliation coordinator, summaries, human/JSON/agent output, evidence-v3 formatting | `verify_obs_conflict.kova:3200-3995` |

### Conflict precedence

1. Reject malformed or forged evidence.
2. Reject identity and binding mismatch.
3. Preserve contradictory-premise classifications.
4. Apply explicit revocation.
5. Distinguish cross-build observations from same-build observations.
6. Distinguish unavailable coverage from actual contradiction.
7. Quarantine directly contradicted facts.
8. Traverse reverse evidence dependencies to quarantine transitive consumers.
9. Persist bounded witness information and revocation records.
10. Permit recovery only after fresh independently validated evidence.

Observation-based evidence cannot create a proof of an unverified property.

Existing rejection of forged success and inadequate coverage is visible at `compiler/verify/verify_obs_conflict.kova:3996-4009`.

## 9.4 ProofSession and ProofObligation

```kova
package kova.proof.api

pub enum ProofMode {
    Exact,
    Inductive,
    Bounded(u32),
}

pub enum ObligationKind {
    PremiseConsistency,
    Reachability,
    Requires,
    Ensures,
    InvariantEntry,
    InvariantPreservation,
    LoopBase,
    LoopStep,
    LoopExit,
    Termination,
    ArithmeticSafety,
    Bounds,
    Frame,
    Permission,
    ManagerEntry,
    ManagerExit,
    ManagerRefinement,
    Cleanup,
    Quiescence,
    TranslationValidation,
}

pub enum ExpectedVerdict {
    Satisfiable,
    Unsatisfiable,
}

pub struct ProofEnvironment {
    pub compiler_digest: Digest,
    pub solver_digest: Digest,
    pub solver_version: Digest,
    pub encoding_version: u32,
    pub axiom_version: Digest,
    pub target: Digest,
    pub layout: Digest,
    pub trusted_ffi: Digest,
    pub manager_graph: Digest,
    pub policy: Digest,
    pub dependency_closure: Digest,
}

pub struct OperationKey {
    pub owner: StableDefKey,
    pub instance: Option[InstanceKey],
    pub body_digest: Digest,
    pub operation: Digest,
    pub operation_kind: u16,
    pub operands: Digest,
    pub type_digest: Digest,
    pub bit_width: u16,
    pub signed: bool,
    pub control_flow: Digest,
    pub path: Digest,
    pub ordinal: u32,
}

pub struct ManagerBinding {
    pub owner_identity: Digest,
    pub resource_identity: Digest,
    pub owner_version: u64,
    pub footprint_version: u64,
    pub sub_operation: u16,
    pub manager_type: StableTypeKey,
    pub resource_type: StableTypeKey,
    pub type_arguments: Digest,
    pub boundary_digest: Digest,
    pub frontier_digest: Digest,
    pub cleanup_digest: Digest,
}

pub struct ProofObligation {
    pub id: Digest,
    pub subject: StableDefKey,
    pub instance: Option[InstanceKey],
    pub kind: ObligationKind,
    pub mode: ProofMode,
    pub expected: ExpectedVerdict,
    pub operation: Option[OperationKey],
    pub manager: Option[ManagerBinding],
    pub environment: ProofEnvironment,
    pub assumptions: Rows[Digest],
    pub formula_root: u32,
    pub formula_digest: Digest,
    pub coverage_digest: Digest,
    pub source: Span,
    pub required: bool,
}
```

The existing `SiteKey`, manager identity and operation identity structures establish the important binding fields.

Evidence: `compiler/verify/proof_api.kova:18-35,116-137,531-543`.

```kova
package kova.verify

pub struct ProofLimits {
    pub max_running: u32,
    pub max_pending: u32,
    pub memory_mib: u32,
    pub solve_ms: u64,
    pub queue_ms: u64,
    pub rlimit: u64,
    pub output_bytes: u32,
    pub terminate_grace_ms: u64,
    pub reap_grace_ms: u64,
}

@unique
pub struct ProofSession {
    pub id: u64,
    pub revision: Revision,
    pub snapshot: u64,
    pub environment: ProofEnvironment,
    pub limits: ProofLimits,
    pub cancellation: u64,
    pub task_scope: u64,
    pub resource_grant: u64,
    pub proof_store: u64,
    pub admission_epoch: u64,
    pub pending: Vec[Digest],
    pub completed: Vec[ProofResult],
    pub live_decisions: Vec[LiveDecision],
    pub closing: bool,
}

pub fn prepare_obligations(
    mut session: ProofSession,
    definition: DefinitionFacts
) -> Result[Published[ObligationBatch], Stop]

pub fn verify_obligation(
    mut session: ProofSession,
    obligation: ProofObligation
) -> Result[ProofResult, Stop]

pub fn finish_session(
    move session: ProofSession
) -> Result[Published[ProofReport], Stop]
```

```kova
pub struct ObligationBatch {
    pub subject: StableDefKey,
    pub obligations: Rows[ProofObligation],
    pub dependency_order: Rows[u32],
    pub complete: bool,
}

pub struct ProofReport {
    pub environment: ProofEnvironment,
    pub results: Rows[ProofResult],
    pub required_count: u32,
    pub discharged_count: u32,
    pub complete: bool,
    pub digest: Digest,
}
```

### Expected polarity

Premise consistency and reachability require satisfiability.

Safety, correctness, frame and inductive obligations require unsatisfiability of the counterexample formula.

An unsatisfiable premise cannot authorize a safety theorem. It produces a vacuity or contradictory-premise classification.

The current solver path already distinguishes premise polarity at `compiler/verify/proof_session.kova:432-457`.

## 9.5 Exhaustive solver outcomes

```kova
pub enum UnknownReason {
    IncompleteTheory,
    QuantifierIncomplete,
    UnsupportedLogic,
    SolverUnknown,
    MissingReason,
}

pub enum ProtocolFault {
    InvalidUtf8,
    MissingVerdict,
    MultipleVerdicts,
    UnexpectedStdout,
    UnexpectedStderr,
    NonzeroExit(i64),
    InvalidModel,
    RejectedScript,
    TruncatedOutput,
}

pub enum SolverOutcome {
    Unsat,
    Sat(Option[Digest]),
    Unknown(UnknownReason),
    Timeout,
    ResourceLimit,
    MemoryLimit,
    OutputLimit,
    MissingSolver,
    SpawnFailed(u32),
    IoFailed(u32),
    ProtocolError(ProtocolFault),
    Cancelled,
    Superseded,
    ReapPending,
    Unsupported(u16),
    EmittedOnly,
}

pub enum ProofVerdict {
    Proved,
    Counterexample,
    ContradictoryPremises,
    Unreachable,
    Vacuous,
    Conditional,
    BoundedOnly,
    Unknown,
    Incomplete,
    Cancelled,
    ToolError,
}

pub struct ProofResult {
    pub obligation: Digest,
    pub outcome: SolverOutcome,
    pub verdict: ProofVerdict,
    pub mode: ProofMode,
    pub elapsed_ns: u64,
    pub coverage_complete: bool,
    pub assumptions_consistent: bool,
    pub dependency_digest: Digest,
    pub witness: Option[Digest],
}
```

Every match over canonical `SolverOutcome` and `ProofVerdict` in admission code must be exhaustive.

Wildcard success branches are forbidden.

A satisfying counterexample remains a counterexample if optional witness minimization times out. The existing runner freezes the primary SAT result before witness collection at `compiler/verify/z3_runner.kova:546-572`.

## 9.6 Z3Supervisor

The current runner invokes Z3 with SMT2 input, a process timeout, memory limit and 4 MiB output budget at `compiler/verify/z3_runner.kova:276-300`.

The current pool is explicitly a bounded collection of one-shot workers at `compiler/verify/z3_pool.kova:1-22`.

V2 retains isolated one-shot processes.

```kova
pub enum ProcessPhase {
    Prepared,
    Admitted,
    Running,
    Completed,
    CancelRequested,
    Terminating,
    Killing,
    Draining,
    Reaped,
    Validated,
}

@unique
pub struct Z3ProcessHandle {
    process: u64,
    process_group: u64,
    stdin_handle: u64,
    stdout_handle: u64,
    stderr_handle: u64,
    generation: u32,
}

@unique
pub struct Z3Supervisor {
    pub obligation: Digest,
    pub phase: ProcessPhase,
    child: Option[Z3ProcessHandle],
    pub deadline_ns: u64,
    pub output_limit: u32,
    pub stdout_bytes: u32,
    pub stderr_bytes: u32,
    pub terminate_deadline_ns: u64,
    pub reap_deadline_ns: u64,
    pub cancellation: u64,
    pub grant: u64,
    pub reaper: u64,
}

pub fn run_one_shot(
    mut supervisor: Z3Supervisor,
    script: []u8,
    limits: ProofLimits
) -> SolverOutcome

pub fn cancel_solver(
    mut supervisor: Z3Supervisor
) -> void

pub fn reap_solver(
    mut supervisor: Z3Supervisor
) -> Result[void, Stop]
```

The process capability is unique, generation-checked and owned by exactly one supervisor or draining reaper.

### Scheduling contract

Preserve the current scheduler's initial reference budgets.

| Class | Running | Pending | Process memory | Solve deadline | Queue deadline | Rlimit |
|---|---:|---:|---:|---:|---:|---:|
| Cheap | 5 | 10 | 128 MiB | 1 s | 10 s | 200,000 |
| Structural | 2 | 4 | 384 MiB | 5 s | 30 s | 2,000,000 |
| Expensive | 1 | 2 | 512 MiB | 20 s | 120 s | 10,000,000 |

The aggregate limit is eight running processes and 2,048 MiB of solver reservation, additionally constrained by the request's governor grant.

Evidence: `compiler/verify/z3_scheduler.kova:11-53`.

### Execution protocol

1. Validate the SMT command vocabulary and allowed options.
2. Acquire CPU, memory, queue and cleanup grants.
3. Prepare the child process and controlled process group.
4. Set the remaining wall deadline, solver memory and resource limits.
5. Spawn the one-shot solver.
6. Write the script and close stdin.
7. Drain stdout and stderr concurrently under the shared byte counter.
8. Enforce the absolute monotonic deadline.
9. Collect process termination and reap acknowledgement.
10. Parse and validate output.
11. Derive `SolverOutcome`.
12. Release grants after quiescence.

### Output limit

```text
MAX_SOLVER_OUTPUT_BYTES = 4,194,304

stdout_bytes + stderr_bytes < MAX_SOLVER_OUTPUT_BYTES
```

The existing runner rejects combined output at or above the cap at `compiler/verify/z3_runner.kova:295-298`.

V2 enforces that limit during streaming. Truncation cannot convert a partial solver response into a valid verdict.

### Cancellation and escalation

The following initial deadlines are proposed:

| Event | Maximum synchronous interval |
|---|---:|
| Cancellation observation | 10 ms |
| Graceful termination | 100 ms |
| Forced process-group termination | Immediate after grace |
| Synchronous reap after kill | 500 ms |

If synchronous reap cannot complete, ownership transfers to the host's bounded draining reaper.

```text
Running
  → CancelRequested
  → Terminating
  → Killing
  → Reaped

or

Killing
  → Draining
  → Reaped
```

The request may report cancellation or `ReapPending` after transferring the unique owner. The process slot, memory reservation and backing buffers remain charged until actual quiescence.

A timeout cannot return a busy process slot to the available pool.

### Protocol validation

Reject:

- Invalid UTF-8.
- Missing or contradictory verdicts.
- Unexpected stderr.
- Solver error expressions.
- Unexpected exit codes, including nonzero exit after `unsat`.
- Output truncation.
- Malformed model records.
- Unsupported commands or unsafe scripts.
- Stale process-generation results.

The existing output-validation behavior is grounded in `compiler/verify/z3_runner.kova:135-166,510-545,586-616`.

---

# 10. Evidence authority and Manager-PCO

## 10.1 Three-tier authority model

```kova
pub struct CachedProofReport {
    pub report: ContentRef[ProofReport],
    pub environment: Digest,
    pub report_digest: Digest,
    pub created_epoch: u64,
}

pub struct ValidatedProofArtifact {
    pub theorem: Digest,
    pub artifact: Digest,
    pub environment: Digest,
    pub dependencies: Digest,
    pub coverage: Digest,
    pub validated_epoch: u64,
}

pub struct LiveDecision {
    pub obligation: Digest,
    pub script_digest: Digest,
    pub operation: OperationKey,
    pub manager: Option[ManagerBinding],
    pub session_id: u64,
    pub admission_epoch: u64,
    pub mode: ProofMode,
    pub consistent: bool,
    pub complete: bool,
}

@unique
pub struct LiveManagerAuthority {
    session_id: u64,
    admission_epoch: u64,
    operation_digest: Digest,
    binding_digest: Digest,
    environment_digest: Digest,
    decision_digest: Digest,
    revocation_epoch: u64,
    consumed: bool,
}
```

`LiveManagerAuthority` has private fields and an internal constructor accessible only to the proof-admission module.

| Capability | Cached report | Validated artifact | Live Manager authority |
|---|---:|---:|---:|
| Render proof result | Yes | Yes | Yes |
| Reuse report diagnostics | Yes | Yes | Yes |
| Validate theorem dependencies | No | Yes | Yes |
| Establish current-session solver execution | No | No | Yes |
| Authorize Manager-PCO | No | No | Yes |
| Serializable | Yes | Yes | No |
| Survives request retirement | Yes | Yes | No |

The current `ProofExecution` explicitly records decisions from actual SMT execution at `compiler/verify/proof_session.kova:74-86`.

Manager providers additionally require fresh consistency and postcondition coverage at `compiler/verify/manager_provider.kova:505-534`.

## 10.2 Artifact validation

A cached artifact must undergo:

1. Magic, schema and size validation.
2. Strict canonical decoding.
3. Content digest verification.
4. Theorem identity verification.
5. Transitive dependency validation.
6. Solver, encoding and axiom-version compatibility checks.
7. Target and layout verification.
8. Trusted FFI and manager-contract compatibility.
9. Coverage and required-bound checks.
10. Quarantine and revocation checks.

Reject duplicate keys, unknown required fields, alternate encodings and trailing documents.

Existing canonical certificate validation is visible at `compiler/verify/manager_certificate_io.kova:27-53,111-127`.

## 10.3 Live admission

```kova
pub enum AdmissionFailure {
    MissingLiveExecution,
    WrongSession,
    StaleEpoch,
    OperationMismatch,
    ManagerMismatch,
    EnvironmentMismatch,
    IncompleteCoverage,
    BoundedProof,
    TrustedPremise,
    ContradictoryPremises,
    UnreachableOperation,
    InvalidEntry,
    MissingCallerDischarge,
    MissingCleanupCoverage,
    MissingProviderRefinement,
    Revoked,
    Quarantined,
    AlreadyConsumed,
}

pub fn admit_manager_operation(
    mut session: ProofSession,
    operation: OperationKey,
    binding: ManagerBinding
) -> Result[LiveManagerAuthority, AdmissionFailure]

pub fn consume_manager_authority(
    move authority: LiveManagerAuthority,
    operation: OperationKey,
    binding: ManagerBinding,
    current_epoch: u64
) -> Result[Digest, AdmissionFailure]
```

Admission requires all of the following:

- Exact or inductive proof.
- Complete coverage.
- Mode-A proof.
- Current-session live solver execution.
- Satisfiable premises.
- Reachable, nonempty operation domain.
- Exact operation and operand identity.
- Exact body, type, instance, path and control-flow context.
- Exact manager owner, footprint, boundary and frontier identity.
- Valid entry preconditions.
- Discharged incoming caller obligations.
- Fresh provider dependencies and implementation refinements.
- Complete cleanup and required exit coverage.
- Current target, layout, trusted environment and policy.
- Active, unrevoked and unquarantined evidence.

Existing ordinary evidence admission enforces many of these predicates at `compiler/verify/proof_api.kova:270-293`. Caller-component discharge appears at `compiler/verify/proof_admission.kova:185-199`.

The current verifier also rejects bounded, unsupported and trusted-premise bundles for strong coverage at `compiler/verify/hir_to_smt.kova:763-769`.

### Failure behavior

An absent, corrupt, stale, revoked, untrusted, incomplete or mismatched proof retains the runtime check.

A feature requiring mandatory verification receives a structured verification diagnostic.

`z3-bmc` results always remain `BoundedOnly` for optimization authority.

The proof-consumption digest enters the code-generation action key. A changed or revoked proof invalidates dependent optimized artifacts.

No `SolverOutcome`, serialized certificate, receipt, JSON report or OBS observation can be cast into a `LiveManagerAuthority`.

---

# 11. Eight verified pure compiler kernels

## 11.1 Qualification policy

The holistic blueprint explicitly identifies eight compiler kernel families at lines 43–45 and 107.

The following schedule is an SDD-04 prioritization decision.

| ID | Priority | Shared kernel | Primary safety property |
|---|---|---|---|
| VK-01 | P0 | CBPIR cursor | Every admitted read remains inside its region |
| VK-02 | P0 | Coroutine frame sizing | Alignment and addition cannot overflow the representable frame |
| VK-03 | P0 | GenHandle lifecycle | Stale generations cannot validate or resurrect |
| VK-04 | P1 | ISA relocation predicates | Relative and scaled displacements fit their encodings |
| VK-05 | P1 | Indexed-export and sysroot directory validation | Sections and elements remain bounded and non-overlapping |
| VK-06 | P1 | Resource admission arithmetic | Admission and release conserve available capacity |
| VK-07 | P2 | Effect transfer | Effects are monotone under increasing input facts |
| VK-08 | P2 | Cleanup/quiescence transition | Reclamation requires settled obligations |

### Language qualification

The following existing verification fixtures establish the relevant Kova annotation forms.

- `tests/verify/proved_kernels.kova:7-43,65-88,121-127`
- `tests/verify/fv_next_lang_test.kova:49-74`
- `tests/verify/ghost_containers_quantifiers.kova:19-54`
- `tests/verify/fv_std_mem_collections/cmap.kova:34-53`

`@invariant` applies to state structures. Loop properties use `@loop_invariant`. Logical definitions use `@spec`. Erased witnesses use `@ghost` locals or proof functions.

The following contracts are proposed source-level specifications. They have not been executed through the pinned verifier. Any unsupported construct must be reduced to equivalent verified scalar helpers before qualification.

Production implementations shall call these verified kernels directly. A separate proved model with no binding to production execution does not satisfy the acceptance gate.

## 11.2 VK-01 — CBPIR cursor bounds

**Existing evidence**

`compiler/pir/cbpir_format.kova:1461-1478,1600-1629` validates directory entries, strides, alignment, section counts and padding.

### Specification

```kova
package kova.verified.cursor

@invariant(self.pos <= self.limit)
pub struct Cursor {
    pub pos: u64,
    pub limit: u64,
}

pub struct CursorStep {
    pub ok: bool,
    pub next: u64,
}

@spec
fn fits(pos: u64, limit: u64, count: u64, width: u64) -> bool {
    return pos <= limit &&
        width > 0 &&
        count <= (limit - pos) / width
}

@pure
@no_alloc
@no_suspend
@requires(c.pos <= c.limit)
@ensures(result.ok == fits(c.pos, c.limit, count, width))
@ensures(!result.ok || result.next >= c.pos)
@ensures(!result.ok || result.next <= c.limit)
@ensures(!result.ok || result.next - c.pos == count * width)
@ensures(result.ok || result.next == c.pos)
pub fn take(
    c: Cursor,
    count: u64,
    width: u64
) -> CursorStep {
    if width == 0 {
        return CursorStep { ok: false, next: c.pos }
    }

    let room = c.limit - c.pos

    if count > room / width {
        return CursorStep { ok: false, next: c.pos }
    }

    @ghost let available = room

    ghost {
        assert(count * width <= available)
    }

    return CursorStep {
        ok: true,
        next: c.pos + count * width,
    }
}
```

### Alignment helper

```kova
@pure
@no_alloc
@no_suspend
@requires(c.pos <= c.limit)
@ensures(result.ok || result.next == c.pos)
@ensures(!result.ok || result.next <= c.limit)
@ensures(!result.ok || result.next >= c.pos)
@ensures(!result.ok || result.next - c.pos < 8)
@ensures(!result.ok || result.next % 8 == 0)
@ensures(result.ok == ((8 - c.pos % 8) % 8 <= c.limit - c.pos))
pub fn align8(c: Cursor) -> CursorStep {
    let padding = (8 - c.pos % 8) % 8
    return take(c, padding, 1)
}
```

The caller validates each skipped padding byte as zero and requires the final cursor to equal the blob length.

### Mutation tests

| Mutation | Counterexample |
|---|---|
| Replace `count > room / width` with a comparison permitting one extra row | `pos=8, limit=15, count=2, width=4` |
| Reject exact-end reads | `pos=8, limit=16, count=2, width=4` |
| Remove zero-width rejection | `width=0` |
| Compute multiplication before bounds comparison | `count=2^63, width=2` |
| Align with unchecked `pos + 7` | `pos=U64_MAX, limit=U64_MAX` |

Required proof results include acceptance of the zero-count case with positive width, rejection of overflow and preservation of cursor position on failure.

## 11.3 VK-02 — Coroutine frame sizing

The existing frame layout computes:

```text
offset = ((offset + alignment - 1) / alignment)
         × alignment
         + item.bytes
```

Evidence: `compiler/pir/pir_coro_layout.kova:130-147`.

The current coroutine frame ABI contains a `u32` frame-size field at `compiler/pir/pir_coro_frame.kova:5,64`.

### Specification

```kova
package kova.verified.frame

@invariant(self.used <= self.limit &&
           self.limit <= 4294967295 &&
           self.max_align > 0 &&
           self.max_align <= 2147483648)
pub struct FrameCursor {
    pub used: u64,
    pub limit: u64,
    pub max_align: u64,
}

pub struct FrameStep {
    pub ok: bool,
    pub field_offset: u64,
    pub next: u64,
    pub max_align: u64,
}

@spec
fn valid_alignment(a: u64) -> bool {
    return a > 0 &&
        a <= 2147483648 &&
        (a & (a - 1)) == 0
}

@spec
fn frame_fits(
    used: u64,
    limit: u64,
    size: u64,
    alignment: u64
) -> bool {
    if used > limit || !valid_alignment(alignment) {
        return false
    }
    let pad = (alignment - used % alignment) % alignment
    return pad <= limit - used &&
        size <= limit - used - pad
}

@pure
@no_alloc
@no_suspend
@requires(c.used <= c.limit && c.limit <= 4294967295)
@requires(valid_alignment(c.max_align))
@ensures(result.ok == frame_fits(c.used, c.limit, size, alignment))
@ensures(!result.ok || result.field_offset >= c.used)
@ensures(!result.ok || result.field_offset % alignment == 0)
@ensures(!result.ok || result.field_offset - c.used < alignment)
@ensures(!result.ok || result.next == result.field_offset + size)
@ensures(!result.ok || result.next <= c.limit)
@ensures(!result.ok || result.max_align >= alignment)
@ensures(!result.ok || result.max_align >= c.max_align)
@ensures(!result.ok ||
    result.max_align == (if alignment > c.max_align {
        alignment
    } else {
        c.max_align
    }))
@ensures(result.ok || result.next == c.used)
pub fn append_field(
    c: FrameCursor,
    size: u64,
    alignment: u64
) -> FrameStep {
    let failed = FrameStep {
        ok: false,
        field_offset: c.used,
        next: c.used,
        max_align: c.max_align,
    }

    if alignment == 0 || alignment > 2147483648 {
        return failed
    }
    if (alignment & (alignment - 1)) != 0 {
        return failed
    }

    let pad = (alignment - c.used % alignment) % alignment
    let room = c.limit - c.used

    if pad > room { return failed }
    if size > room - pad { return failed }

    let offset = c.used + pad

    @ghost let previous = c.used
    ghost {
        assert(offset >= previous)
        assert(offset - previous < alignment)
    }

    return FrameStep {
        ok: true,
        field_offset: offset,
        next: offset + size,
        max_align: if alignment > c.max_align {
            alignment
        } else {
            c.max_align
        },
    }
}
```

### Finalization

The frame builder invokes `append_field(cursor, 0, cursor.max_align)` to obtain final tail padding.

Required loop assertions:

```kova
@loop_invariant(i >= 0 && i <= fields.len())
@loop_invariant(used <= limit && limit <= 4294967295)
@loop_invariant(max_align > 0 && max_align <= 2147483648)
@loop_invariant((max_align & (max_align - 1)) == 0)
@decreases(fields.len() - i)
```

The frame-layout shell must additionally prove each selected field has exact storage shape and that reused slots have non-overlapping liveness.

This kernel proves size arithmetic. It does not independently prove liveness-based slot coloring.

### Mutation tests

- Remove the size-versus-remaining-capacity check.
- Permit alignment zero.
- Permit alignment three.
- Remove the second modulo in padding computation.
- Return a frame larger than `u32::MAX`.
- Omit final tail alignment.

Boundary corpus includes sizes 0, 1, 4,095, 4,096, 4,097 and `4,294,967,295`.

## 11.4 VK-03 — GenHandle slot and generation transitions

The pinned repository already contains a useful verified-core candidate.

`std/mem/handle_core.kova:15-26` specifies `recycle` with retirement at maximum generation. `std/mem/gen_handle.kova:169-202,212-218,243-258` defines initial insertion, validity and removal.

The production helper should be reused and extended with complete slot-transition verification.

```kova
package kova.verified.generation

@invariant(!self.occupied || self.generation > 0)
pub struct Slot {
    pub index: u32,
    pub generation: u32,
    pub occupied: bool,
}

pub struct Handle {
    pub index: u32,
    pub generation: u32,
}

pub struct SlotResult {
    pub accepted: bool,
    pub next: Slot,
}

@spec
fn matches(s: Slot, h: Handle) -> bool {
    return s.occupied &&
        s.generation != 0 &&
        s.index == h.index &&
        s.generation == h.generation
}

@pure
@no_alloc
@no_suspend
@requires(current > 0)
@ensures((current == 4294967295 && result == 0) ||
    (current < 4294967295 && result == current + 1))
pub fn next_generation(current: u32) -> u32 {
    if current == 4294967295 { return 0 }
    return current + 1
}

@pure
@no_alloc
@no_suspend
@requires(!s.occupied || s.generation > 0)
@ensures(result.accepted == matches(s, h))
@ensures(result.next.index == s.index)
@ensures(!result.accepted || !result.next.occupied)
@ensures(!result.accepted ||
    result.next.generation == next_generation(s.generation))
@ensures(result.accepted ||
    (result.next.generation == s.generation &&
     result.next.occupied == s.occupied))
@ensures(!result.accepted || !matches(result.next, h))
pub fn remove_slot(s: Slot, h: Handle) -> SlotResult {
    if !s.occupied || s.generation == 0 ||
       s.index != h.index || s.generation != h.generation {
        return SlotResult { accepted: false, next: s }
    }

    @ghost let previous = s.generation
    let next = next_generation(s.generation)

    ghost {
        assert(next == 0 || next > previous)
    }

    return SlotResult {
        accepted: true,
        next: Slot {
            index: s.index,
            generation: next,
            occupied: false,
        },
    }
}

@pure
@no_alloc
@no_suspend
@ensures(result.accepted == (!s.occupied && s.generation != 0))
@ensures(result.next.index == s.index)
@ensures(result.next.generation == s.generation)
@ensures(result.next.occupied == (s.occupied || result.accepted))
pub fn occupy(s: Slot) -> SlotResult {
    if s.occupied || s.generation == 0 {
        return SlotResult { accepted: false, next: s }
    }

    return SlotResult {
        accepted: true,
        next: Slot {
            index: s.index,
            generation: s.generation,
            occupied: true,
        },
    }
}
```

The actual implementation should bind `next_generation` to the existing `handle_core.recycle` implementation through extraction or a verified forwarding function.

### Required inductive property

For every sequence of successful removal and reuse transitions:

```text
retired_generation == 0 ⇒ slot never becomes occupied again

new_live_generation > previous_live_generation

old_handle != newly_issued_handle
```

A newly allocated slot starts at generation 1. Index exhaustion is separate from generation exhaustion.

### Mutation tests

- Change maximum-generation retirement to generation 1.
- Remove occupancy validation.
- Remove slot-index comparison.
- Return the previous generation after removal.
- Permit occupation of generation zero.

All mutants must generate counterexamples or explicit arithmetic safety failures.

## 11.5 VK-04 — AArch64 and x64 fixup ranges

The exact current fixup predicates are located at:

- `packages/kova_isa/x/isa/fixup.kova:89-157`
- `packages/kova_isa/x/isa/fixup.kova:160-205`
- `packages/kova_isa/x/isa/fixup.kova:208-225`
- `packages/kova_isa/x/isa/fixup.kova:288-297`

### Encoding ranges

| Fixup | Base | Unit | Inclusive minimum | Inclusive maximum |
|---|---|---:|---:|---:|
| A64 B26 | PC | 4 bytes | −33,554,432 | 33,554,431 |
| A64 B19 | PC | 4 bytes | −262,144 | 262,143 |
| A64 B14 | PC | 4 bytes | −8,192 | 8,191 |
| A64 ADR21 | PC | 1 byte | −1,048,576 | 1,048,575 |
| A64 ADRP21 | PC page | 4 KiB page | −1,048,576 | 1,048,575 |
| A64 PageOff12 | Target page | `1 << shift` | 0 | 4,095 before scaling |
| x64 Rel32 | Field PC + 4 | 1 byte | −2,147,483,648 | 2,147,483,647 |
| x64 RipRel32 | Field PC + 4 | 1 byte | −2,147,483,648 | 2,147,483,647 |

### Verified relative-range predicate

Use unsigned magnitude calculations to avoid an overflowing signed subtraction.

```kova
package kova.verified.fixup

@invariant(self.unit > 0 &&
           self.negative_units > 0 &&
           self.positive_units < self.negative_units)
pub struct RelativeRange {
    pub unit: u64,
    pub negative_units: u64,
    pub positive_units: u64,
}

@spec
fn relative_fits(
    base: u64,
    target: u64,
    unit: u64,
    negative: u64,
    positive: u64
) -> bool {
    if unit == 0 { return false }

    if target >= base {
        let d = target - base
        return d % unit == 0 && d / unit <= positive
    }

    let d = base - target
    return d % unit == 0 && d / unit <= negative
}

@pure
@no_alloc
@no_suspend
@requires(r.unit > 0)
@ensures(result == relative_fits(
    base, target, r.unit, r.negative_units, r.positive_units
))
pub fn admits_relative(
    base: u64,
    target: u64,
    r: RelativeRange
) -> bool {
    if target >= base {
        let delta = target - base
        if delta % r.unit != 0 { return false }
        return delta / r.unit <= r.positive_units
    }

    let delta = base - target

    @ghost let distance = delta
    ghost { assert(distance > 0) }

    if delta % r.unit != 0 { return false }
    return delta / r.unit <= r.negative_units
}
```

### x64 base predicate

```kova
@pure
@no_alloc
@no_suspend
@ensures(result == (
    pc <= 0xfffffffffffffffb &&
    relative_fits(pc + 4, target, 1, 2147483648, 2147483647)
))
pub fn x64_rel32_fits(pc: u64, target: u64) -> bool {
    if pc > 0xfffffffffffffffb { return false }

    return admits_relative(pc + 4, target, RelativeRange {
        unit: 1,
        negative_units: 2147483648,
        positive_units: 2147483647,
    })
}
```

### Page-offset predicate

```kova
@pure
@no_alloc
@no_suspend
@ensures(result == (
    shift <= 4 &&
    ((target & 4095) % (1u64 << shift)) == 0
))
pub fn page_off12_fits(target: u64, shift: u64) -> bool {
    if shift > 4 { return false }
    let scale: u64 = 1
    let unit = scale << shift
    return ((target & 4095) % unit) == 0
}
```

Use the pinned compiler's accepted typed-literal spelling when implementing the `1u64` specification expression. A typed local `u64` scale is equivalent.

### Patch-location predicate

```kova
@pure
@no_alloc
@no_suspend
@ensures(result == (
    offset >= 0 && width > 0 &&
    width <= length && offset <= length - width
))
pub fn patch_fits(
    length: i64,
    offset: i64,
    width: i64
) -> bool {
    return offset >= 0 && width > 0 &&
        width <= length && offset <= length - width
}
```

The physical encoder uses the verified admissibility predicates before truncating immediates or mutating destination bytes.

ADRP applies the relative predicate after shifting both addresses by 12. Absolute 8/16/32-bit encodings separately require `target <= 255`, `65535` and `4294967295`.

### Mutation tests

- Change B26 positive upper bound to 33,554,432.
- Remove B19 alignment validation.
- Change B14 lower bound to −8,191.
- Compute ADRP from whole-byte subtraction before page conversion.
- Compute x64 displacement relative to `pc`.
- Permit `pc + 4` to wrap.
- Permit PageOff12 shift 5.
- Permit a patch extending one byte past output.

Each encoding receives minimum, maximum, one-below, one-above, misalignment and address-wrap fixtures.

## 11.6 VK-05 — KQEX v2 and KSYS1 directories

The current KQEX implementation uses sidecar version 15 and epoch 33 at `compiler/kova_query_cache.kova:18-31`.

The proposed indexed KQEX v2 is an architectural generation. Assigning wire version 2 would collide with historical version semantics. SDD-04 proposes wire version 16 and epoch 34, subject to the package-metadata owner's schema allocation.

The existing KSYS1 wire format uses:

| Field | Existing value |
|---|---:|
| Version | 2 |
| Header | 152 bytes |
| Module entry | 80 bytes |
| Dependency entry | 4 bytes |
| Maximum bundle | 256 MiB |
| Alignment | 8 bytes |

Evidence: `compiler/kova_std_sysroot.kova:33-40,306-341`.

### Shared directory predicate

```kova
package kova.verified.directory

@invariant(self.previous_end <= self.total)
pub struct DirectoryCursor {
    pub previous_end: u64,
    pub total: u64,
}

pub struct DirectoryStep {
    pub accepted: bool,
    pub next: u64,
}

@spec
fn section_fits(
    previous: u64,
    total: u64,
    offset: u64,
    length: u64
) -> bool {
    return previous <= total &&
        offset >= previous &&
        offset <= total &&
        offset % 8 == 0 &&
        length <= total - offset
}

@pure
@no_alloc
@no_suspend
@requires(c.previous_end <= c.total)
@ensures(result.accepted ==
    section_fits(c.previous_end, c.total, offset, length))
@ensures(!result.accepted || result.next == offset + length)
@ensures(!result.accepted || result.next <= c.total)
@ensures(!result.accepted || result.next >= c.previous_end)
@ensures(result.accepted || result.next == c.previous_end)
pub fn accept_section(
    c: DirectoryCursor,
    offset: u64,
    length: u64
) -> DirectoryStep {
    if offset < c.previous_end || offset > c.total ||
       offset % 8 != 0 {
        return DirectoryStep {
            accepted: false,
            next: c.previous_end,
        }
    }

    if length > c.total - offset {
        return DirectoryStep {
            accepted: false,
            next: c.previous_end,
        }
    }

    @ghost let before = c.previous_end
    ghost { assert(offset + length >= before) }

    return DirectoryStep {
        accepted: true,
        next: offset + length,
    }
}
```

### End-offset table predicate

```kova
@pure
@no_alloc
@no_suspend
@ensures(result == (previous <= current && current <= payload))
pub fn valid_element_end(
    previous: u64,
    current: u64,
    payload: u64
) -> bool {
    return previous <= current && current <= payload
}

@pure
@no_alloc
@no_suspend
@ensures(result == (
    stride != 0 &&
    count <= bytes / stride &&
    bytes % stride == 0 &&
    count == bytes / stride
))
pub fn exact_table_size(
    count: u64,
    stride: u64,
    bytes: u64
) -> bool {
    if stride == 0 { return false }
    return bytes % stride == 0 && bytes / stride == count
}
```

### Directory validation loop

```kova
@loop_invariant(i >= 0 && i <= offsets.len())
@loop_invariant(previous <= payload)
@loop_invariant(i == 0 || previous == offsets[i - 1])
@decreases(offsets.len() - i)
```

The decoder must also establish:

- Offset-table length matches the declared element count.
- The first element starts at payload-relative offset zero.
- Each end offset is nondecreasing.
- Empty elements appear only in sections permitting them.
- The final end equals payload length.
- All per-element relocation indices reference valid destination tables.
- All count/stride calculations are checked.
- Unknown required sections invalidate the artifact.

For KSYS1, preserve topological dependency validation, manifest verification, module-name bounds and module-local payload bounds at `compiler/kova_std_sysroot.kova:369-389`.

### Mutation tests

- Remove `offset >= previous_end`.
- Admit an unaligned offset.
- Remove the upper bound before `total - offset`.
- Accept a decreasing element end.
- Accept a final element end smaller than payload length.
- Replace the 80-byte KSYS module stride with 79.
- Accept a forward dependency edge.

The pure arithmetic proofs cover numeric predicates. Artifact authenticity, schema compatibility and SDK trust remain independent validation obligations.

## 11.7 VK-06 — Governor and MemLedger conservation

The existing governor computes available CPU by charging committed, draining, quarantined and overrun-debt quantities against desired capacity.

Memory admission charges committed, draining and quarantined quantities.

Evidence: `compiler/arg_governor/g04_whole_profile_ledger.kova:20-72,89-140`.

`MemLedger` charges ancestor ledgers and supports quota acquisition, transfer and release at `std/mem/ledger.kova:884-907,1175-1227`.

### Verified capacity model

```kova
package kova.verified.admission

@invariant(self.used <= self.capacity &&
           self.free == self.capacity - self.used)
pub struct Capacity {
    pub capacity: u64,
    pub used: u64,
    pub free: u64,
}

pub struct Admission {
    pub accepted: bool,
    pub next: Capacity,
}

@spec
fn conserved(c: Capacity) -> bool {
    return c.used <= c.capacity &&
        c.free == c.capacity - c.used
}

@pure
@no_alloc
@no_suspend
@requires(conserved(c))
@ensures(result.accepted == (requested <= c.free))
@ensures(conserved(result.next))
@ensures(result.next.capacity == c.capacity)
@ensures(!result.accepted ||
    result.next.used == c.used + requested)
@ensures(!result.accepted ||
    result.next.free == c.free - requested)
@ensures(result.accepted ||
    (result.next.used == c.used && result.next.free == c.free))
pub fn admit(c: Capacity, requested: u64) -> Admission {
    if requested > c.free {
        return Admission { accepted: false, next: c }
    }

    @ghost let total = c.capacity

    let next = Capacity {
        capacity: c.capacity,
        used: c.used + requested,
        free: c.free - requested,
    }

    ghost {
        assert(next.used <= total)
        assert(next.free == total - next.used)
    }

    return Admission { accepted: true, next: next }
}

@pure
@no_alloc
@no_suspend
@requires(conserved(c))
@ensures(result.accepted == (amount <= c.used))
@ensures(conserved(result.next))
@ensures(result.next.capacity == c.capacity)
@ensures(!result.accepted ||
    result.next.used == c.used - amount)
@ensures(!result.accepted ||
    result.next.free == c.free + amount)
@ensures(result.accepted ||
    (result.next.used == c.used && result.next.free == c.free))
pub fn release(c: Capacity, amount: u64) -> Admission {
    if amount > c.used {
        return Admission { accepted: false, next: c }
    }

    return Admission {
        accepted: true,
        next: Capacity {
            capacity: c.capacity,
            used: c.used - amount,
            free: c.free + amount,
        },
    }
}
```

### Overcommit-safe availability

```kova
@pure
@no_alloc
@no_suspend
@ensures(result <= remaining)
@ensures(charge >= remaining || result == remaining - charge)
@ensures(charge < remaining || result == 0)
pub fn subtract_charge(remaining: u64, charge: u64) -> u64 {
    if charge >= remaining { return 0 }
    return remaining - charge
}

@pure
@no_alloc
@no_suspend
@ensures(result <= desired)
@ensures(result ==
    subtract_charge(
        subtract_charge(
            subtract_charge(
                subtract_charge(desired, committed),
                draining),
            quarantined),
        debt))
pub fn available(
    desired: u64,
    committed: u64,
    draining: u64,
    quarantined: u64,
    debt: u64
) -> u64 {
    let a = subtract_charge(desired, committed)
    let b = subtract_charge(a, draining)
    let c = subtract_charge(b, quarantined)
    return subtract_charge(c, debt)
}
```

### Whole-profile admission

```kova
pub struct ProfileState {
    pub cpu: Capacity,
    pub memory: Capacity,
    pub cleanup: Capacity,
}

pub struct ProfileDecision {
    pub accepted: bool,
    pub next: ProfileState,
}
```

The implementation must first evaluate all three component admissions on local values. It publishes the new profile only after every component succeeds.

```text
accepted =
    cpu_admitted
    && memory_admitted
    && cleanup_admitted
    && group_available
    && queue_available
    && deadline_available
```

Failure leaves the entire profile unchanged.

### Ledger transfer law

For quota reservation `R`, local consumption `U`, transfer `T`:

```text
0 <= U <= R
T <= U

R' = R - T
U' = U - T
external_owner' = external_owner + T

R + external_owner = R' + external_owner'
```

The release operation shown above rejects double release. The implementation's existing saturating public quota release can retain its API semantics through audited normalization before entering the verified arithmetic core.

### Mutation tests

- Admit one byte over free capacity.
- Construct `used + requested` before validating availability.
- Omit draining consumption.
- Omit quarantined resources.
- Omit overrun debt.
- Release more than the outstanding charge.
- Transfer reservation without reducing quota ownership.
- Commit CPU admission after memory rejection.

This kernel proves arithmetic conservation. Atomic linearization, locking and ancestor-ledger synchronization require separate concurrency tests.

## 11.8 VK-07 — Five-dimensional effect monotonicity

Production transfer is a pure operation over direct effects, callee facts and callback effects.

```kova
package kova.verified.effects

@invariant(self.bits <= 31 &&
           ((self.bits & 1) == 0 || (self.bits & 2) != 0))
pub struct Fx {
    pub bits: u8,
}

@spec
fn subset(a: u8, b: u8) -> bool {
    return (a & b) == a
}

@spec
fn closed(bits: u8) -> u8 {
    let x = bits & 31
    if (x & 1) != 0 { return x | 2 }
    return x
}

@pure
@no_alloc
@no_suspend
@requires(seed <= 31 && callee <= 31)
@requires(callback <= 31 && enabled <= 31)
@ensures(result <= 31)
@ensures(result == closed(seed | callee | (callback & enabled)))
@ensures(subset(seed, result))
@ensures(subset(callee, result))
@ensures((result & 1) == 0 || (result & 2) != 0)
pub fn transfer(
    seed: u8,
    callee: u8,
    callback: u8,
    enabled: u8
) -> u8 {
    let value = seed | callee | (callback & enabled)
    if (value & 1) != 0 {
        return value | 2
    }
    return value
}

@ghost
@requires(s1 <= 31 && s2 <= 31)
@requires(c1 <= 31 && c2 <= 31)
@requires(a1 <= 31 && a2 <= 31)
@requires(m1 <= 31 && m2 <= 31)
@requires(subset(s1, s2) && subset(c1, c2))
@requires(subset(a1, a2) && subset(m1, m2))
@ensures(result)
pub fn transfer_monotone(
    s1: u8, s2: u8,
    c1: u8, c2: u8,
    a1: u8, a2: u8,
    m1: u8, m2: u8
) -> bool {
    let left = transfer(s1, c1, a1, m1)
    let right = transfer(s2, c2, a2, m2)
    return (left & right) == left
}
```

Each symbolic callback column is verified using the same subset/union law with `u16` operands.

### Worklist invariants

```text
For every member v
    DirectSeed(v) ⊑ Current(v)

For every successful update
    Previous(v) ⊑ Next(v)

At convergence
    Current(v) = Fv(Current)
```

The convergence proof has two separate obligations:

1. Monotonicity of transfer.
2. Fresh initialization and fair worklist execution over a finite-height lattice.

Proving the first obligation does not justify replaying stale inputs after edge deletion.

### Mutation tests

- Replace OR with XOR.
- Replace OR with AND.
- Suppress callback allocation.
- Ignore the panic dimension.
- Clear suspension when a callback is synchronous even though the callee directly suspends.
- Remove IO-to-impurity normalization.
- Retain stale bits when rebuilding an SCC.

The final mutation is detected through the integration-level SCC recomputation test.

An exhaustive host test over all four five-bit concrete arguments evaluates `32⁴ = 1,048,576` transfer combinations.

## 11.9 VK-08 — Cleanup and quiescence state machine

This verified kernel operates on one object generation. Its caller validates object identity, token ownership, pin identity and cleanup route.

The kernel uses compact numeric phases suitable for bit-vector verification.

| Phase | Meaning |
|---:|---|
| 0 | Partial |
| 1 | Live |
| 2 | RetiringPartial |
| 3 | RetiringLive |
| 4 | QuiescentPartial |
| 5 | QuiescentLive |
| 6 | Cleaned |
| 7 | Reclaimed |

| Operation | Meaning |
|---:|---|
| 0 | Commit |
| 1 | Acquire pin |
| 2 | Complete external write |
| 3 | Release pin |
| 4 | Begin exit |
| 5 | Establish quiescence |
| 6 | Abort partial |
| 7 | Drop live object |
| 8 | Reclaim |

```kova
package kova.verified.cleanup

@invariant(self.phase <= 7 &&
           self.writes <= self.pins &&
           (self.phase < 4 ||
               (self.pins == 0 && self.writes == 0)))
pub struct Life {
    pub phase: u8,
    pub pins: u32,
    pub writes: u32,
}

pub struct Transition {
    pub accepted: bool,
    pub next: Life,
}

@spec
fn valid_life(s: Life) -> bool {
    return s.phase <= 7 &&
        s.writes <= s.pins &&
        (s.phase < 4 || (s.pins == 0 && s.writes == 0))
}

@spec
fn permitted(s: Life, op: u8, external: bool) -> bool {
    if op == 0 { return s.phase == 0 }
    if op == 1 {
        return s.phase == 1 &&
            s.pins < 4294967295 &&
            (!external || s.writes < 4294967295)
    }
    if op == 2 {
        return s.phase < 4 && s.writes > 0
    }
    if op == 3 {
        return s.phase < 4 && s.pins > s.writes
    }
    if op == 4 { return s.phase <= 1 }
    if op == 5 {
        return (s.phase == 2 || s.phase == 3) &&
            s.pins == 0 && s.writes == 0
    }
    if op == 6 { return s.phase == 4 }
    if op == 7 { return s.phase == 5 }
    if op == 8 { return s.phase == 6 }
    return false
}
```

### Transition implementation contract

```kova
@pure
@no_alloc
@no_suspend
@requires(valid_life(s))
@ensures(result.accepted == permitted(s, op, external))
@ensures(valid_life(result.next))
@ensures(result.accepted ||
    (result.next.phase == s.phase &&
     result.next.pins == s.pins &&
     result.next.writes == s.writes))
@ensures(!result.accepted || op != 0 || result.next.phase == 1)
@ensures(!result.accepted || op != 1 ||
    result.next.pins == s.pins + 1)
@ensures(!result.accepted || op != 1 || !external ||
    result.next.writes == s.writes + 1)
@ensures(!result.accepted || op != 2 ||
    result.next.writes == s.writes - 1)
@ensures(!result.accepted || op != 3 ||
    result.next.pins == s.pins - 1)
@ensures(!result.accepted || op != 4 ||
    result.next.phase == s.phase + 2)
@ensures(!result.accepted || op != 5 ||
    result.next.phase == s.phase + 2)
@ensures(!result.accepted || (op != 6 && op != 7) ||
    result.next.phase == 6)
@ensures(!result.accepted || op != 8 ||
    result.next.phase == 7)
@ensures(!result.accepted || op == 1 || op == 3 ||
    result.next.pins == s.pins)
@ensures(!result.accepted || op == 1 || op == 2 ||
    result.next.writes == s.writes)
@ensures(!result.accepted || op < 1 || op > 3 ||
    result.next.phase == s.phase)
@ensures(!result.accepted || op != 1 || external ||
    result.next.writes == s.writes)
@ensures(result.next.phase != 7 ||
    (result.next.pins == 0 && result.next.writes == 0))
pub fn transition(
    s: Life,
    op: u8,
    external: bool
) -> Transition {
    let failed = Transition { accepted: false, next: s }
    let mut phase = s.phase
    let mut pins = s.pins
    let mut writes = s.writes

    if op == 0 {
        if phase != 0 { return failed }
        phase = 1
    } else if op == 1 {
        if phase != 1 || pins == 4294967295 {
            return failed
        }
        if external && writes == 4294967295 {
            return failed
        }
        pins += 1
        if external { writes += 1 }
    } else if op == 2 {
        if phase >= 4 || writes == 0 { return failed }
        writes -= 1
    } else if op == 3 {
        if phase >= 4 || pins <= writes { return failed }
        pins -= 1
    } else if op == 4 {
        if phase > 1 { return failed }
        phase += 2
    } else if op == 5 {
        if phase != 2 && phase != 3 { return failed }
        if pins != 0 || writes != 0 { return failed }
        phase += 2
    } else if op == 6 {
        if phase != 4 { return failed }
        phase = 6
    } else if op == 7 {
        if phase != 5 { return failed }
        phase = 6
    } else if op == 8 {
        if phase != 6 { return failed }
        phase = 7
    } else {
        return failed
    }

    @ghost let outstanding = pins

    ghost {
        assert(writes <= outstanding)
        assert(phase < 4 || outstanding == 0)
    }

    return Transition {
        accepted: true,
        next: Life {
            phase: phase,
            pins: pins,
            writes: writes,
        },
    }
}
```

### Required history properties

A second ghost trace model records:

```kova
pub struct LifeHistory {
    @ghost pub commits: u32,
    @ghost pub drops: u32,
    @ghost pub aborts: u32,
    @ghost pub reclaims: u32,
    @ghost pub quiescence_seen: bool,
}
```

The transition trace must establish:

```text
commits <= 1
drops <= 1
aborts <= 1
reclaims <= 1

drops + aborts <= 1

drops == 1 ⇒ commits == 1
aborts == 1 ⇒ commits == 0

reclaims == 1 ⇒
    quiescence_seen
    && drops + aborts == 1
    && pins == 0
    && writes == 0
```

The production wrapper additionally binds transitions to one `ObjectIdentity`, validates release of the correct pin token and ensures only the authorized owner can commit, drop or reclaim.

### Mutation tests

- Permit drop in `Partial`.
- Permit quiescence with one remaining pin.
- Permit quiescence with one active external write.
- Treat cancellation as external completion.
- Release the last pin while its write remains active.
- Reclaim directly from `Live`.
- Permit drop after `Cleaned`.
- Permit acquiring a pin after retirement begins.
- Accept a stale-generation completion in the identity wrapper.

Every exit class receives both valid and invalid traces.

---

# 12. Structured diagnostics

## 12.1 DiagnosticFact

The existing syntax parser formats messages eagerly at `compiler/kova_syntax_arena.kova:1440-1464`.

Examples of semantic message construction appear at `compiler/kova_hir_check_call.kova:2798-2800`, `compiler/kova_hir_resolve.kova:175-178` and `compiler/kova_hir_check_closures.kova:505-514`.

V2 eliminates those formatting paths.

```kova
package kova.diag.model

pub enum DiagnosticPhase {
    Source,
    Lex,
    Parse,
    Resolve,
    Derive,
    Signature,
    TypeCheck,
    Ownership,
    Effects,
    Coherence,
    Mono,
    Contract,
    Verify,
    Lint,
    Pir,
    Backend,
    Resource,
    Internal,
}

pub enum Severity {
    Error,
    Warning,
    Note,
    Help,
}

pub struct DiagnosticCode {
    pub family: u16,
    pub number: u32,
}

pub enum DiagnosticArg {
    Symbol(SymId),
    Definition(StableDefKey),
    Type(TypeId),
    StableType(StableTypeKey),
    Integer(i64),
    Unsigned(u64),
    Boolean(bool),
    Token(u16),
    Effect(u8),
    Place(PlaceId),
    Source(Span),
    Enumeration(u16, u32),
    DigestValue(Digest),
}

pub struct DiagnosticLabel {
    pub source: Span,
    pub label_id: u16,
    pub arguments: IndexRange,
}

pub enum Applicability {
    MachineApplicable,
    MaybeIncorrect,
    RequiresReview,
    Unavailable,
}

pub struct FixEdit {
    pub file: FileId,
    pub revision: Revision,
    pub range: ByteRange,
    pub expected_digest: Digest,
    pub replacement: Rows[u8],
}

pub struct DiagnosticFix {
    pub recipe: u32,
    pub applicability: Applicability,
    pub edits: IndexRange,
}

pub struct DiagnosticOrigin {
    pub owner: StableDefKey,
    pub instance: Option[InstanceKey],
    pub source: Span,
    pub parent: Option[u32],
}

pub struct DiagnosticFact {
    pub code: DiagnosticCode,
    pub severity: Severity,
    pub phase: DiagnosticPhase,
    pub template_id: u32,
    pub primary: Span,
    pub owner: Option[StableDefKey],
    pub instance: Option[InstanceKey],
    pub arguments: Rows[DiagnosticArg],
    pub labels: Rows[DiagnosticLabel],
    pub fixes: Rows[DiagnosticFix],
    pub origins: Rows[DiagnosticOrigin],
    pub causes: Rows[Digest],
    pub identity: Digest,
    pub poisoned: bool,
}
```

A `PlaceId` argument always resolves against the diagnostic's retained owning definition image or a copied canonical public place path.

Serialized facts relocate process-local IDs into stable identities before storage.

`DiagnosticFact` contains no eagerly formatted human message.

## 12.2 Provider-local collectors

```kova
@unique
pub struct LocalCollector {
    pub owner: Option[StableDefKey],
    pub revision: Revision,
    pub phase: DiagnosticPhase,
    pub facts: Vec[DiagnosticFact],
    pub args: Vec[DiagnosticArg],
    pub labels: Vec[DiagnosticLabel],
    pub fixes: Vec[DiagnosticFix],
    pub edits: Vec[FixEdit],
    pub suppressed: u32,
    pub budget: u32,
    pub sealed: bool,
}

pub fn emit_fact(
    mut collector: LocalCollector,
    code: DiagnosticCode,
    severity: Severity,
    primary: Span,
    template_id: u32,
    args: []DiagnosticArg
) -> Result[Digest, Stop]
```

Semantic code emits typed arguments:

```kova
let args = [
    DiagnosticArg.Symbol(function_name),
    DiagnosticArg.Unsigned(expected),
    DiagnosticArg.Unsigned(actual),
]

let _ = emit_fact(
    mut collector,
    arity_code,
    Severity.Error,
    call_span,
    TEMPLATE_CALL_ARITY,
    args,
)?
```

No semantic provider may concatenate strings to explain an arity error, type mismatch, borrow conflict or missing implementation.

The diagnostic registry supplies the code, slug, explanation, repair recipe and display template. Existing registry foundations are at `compiler/diagnostics/registry.kova:12-25,251`.

## 12.3 DiagnosticSink and sealing

```kova
pub enum SinkState {
    Collecting,
    Sealing,
    Sealed,
    Discarded,
}

@unique
pub struct DiagnosticSink {
    pub revision: Revision,
    pub state: SinkState,
    pub batches: Vec[ContentRef[DiagnosticBatch]],
    pub max_errors: u32,
    pub max_warnings: u32,
    pub suppressed: u32,
}

pub struct DiagnosticBatch {
    pub revision: Revision,
    pub facts: Rows[DiagnosticFact],
    pub edits: Rows[FixEdit],
    pub error_count: u32,
    pub warning_count: u32,
    pub suppressed_count: u32,
    pub digest: Digest,
}

pub fn submit_diagnostics(
    mut sink: DiagnosticSink,
    batch: ContentRef[DiagnosticBatch]
) -> Result[void, Stop]

pub fn seal_diagnostics(
    move sink: DiagnosticSink
) -> Result[Published[DiagnosticBatch], Stop]
```

### Canonical sort key

```text
(
    workspace-relative normalized logical path,
    primary.start,
    primary.end,
    severity_rank,
    phase_rank,
    diagnostic_code.family,
    diagnostic_code.number,
    stable_owner_key,
    stable_instance_key,
    template_id,
    canonical_argument_digest,
    canonical_label_digest
)
```

Severity ranks are `Error=0`, `Warning=1`, `Note=2`, `Help=3`.

The phase rank follows `DiagnosticPhase` declaration order.

### Deduplication identity

```text
H("kova.diagnostic.v2",
  code,
  template_id,
  logical_file_identity,
  declaration-relative source anchor,
  owner,
  instance,
  typed arguments,
  canonical secondary labels)
```

A semantic cause chain is merged using sorted unique cause identities.

Do not merge two facts with different primary source contexts, conflicting edits or distinct instantiation arguments.

### Sealing sequence

1. Close collector admission.
2. Validate revision and owner leases.
3. Relocate source positions for reusable semantic facts.
4. Remove diagnostics whose originating query is superseded.
5. Validate causal references.
6. Canonically sort.
7. Deduplicate.
8. Apply suppression and display limits in canonical order.
9. Freeze the batch.
10. Release mutable collector resources.

Diagnostic limits must operate after deterministic ordering. Worker completion order cannot determine which errors survive.

## 12.4 Causal diagnostics

```kova
pub enum CausalKind {
    CausedBy,
    RequiredBy,
    InstantiatedAt,
    DerivedFrom,
    BorrowCreatedAt,
    InvalidatedAt,
    SuspendedAt,
    SpawnedBy,
    ResumedBy,
    JoinedBy,
    CancelledBy,
    ProofDependsOn,
    ResourceHeldBy,
}

pub struct CausalNode {
    pub id: Digest,
    pub source: Option[Span],
    pub fact: Option[Digest],
    pub owner: Option[StableDefKey],
    pub kind: u16,
}

pub struct CausalEdge {
    pub from: Digest,
    pub to: Digest,
    pub kind: CausalKind,
    pub witness: Option[Digest],
}

pub struct CausalDiagnostic {
    pub root: Digest,
    pub nodes: Rows[CausalNode],
    pub edges: Rows[CausalEdge],
    pub truncated: bool,
    pub omitted: u32,
}
```

The graph must be acyclic after collapsing repeated semantic recursion.

Existing causal-view limits are preserved initially:

- 256 causal edges.
- 64 physical stack frames.
- 32 unrolled causal steps.
- 4,096 scan work units.
- 32 KiB rendered causal output.

Evidence: `compiler/diagnostics/causal_view.kova:124-153`.

Instantiation origins default to eight frames, matching `compiler/diagnostics/origin.kova:17-31`.

### Example projection

```text
E0912  Borrowed view crosses a suspension
  ├─ view created from parameter 0
  ├─ backing invalidated by cursor advance
  ├─ suspension introduced by callback argument 1
  └─ callback instantiated at the caller
```

The display is generated lazily from semantic facts and dependency witnesses.

## 12.5 Lazy renderers

```kova
pub enum DiagnosticFormat {
    Human,
    Json,
    Agent,
    Lsp,
}

pub struct RenderOptions {
    pub format: DiagnosticFormat,
    pub color: bool,
    pub include_fixes: bool,
    pub include_causes: bool,
    pub max_bytes: u64,
    pub locale: SymId,
}

pub struct RenderCtx {
    pub snapshot: u64,
    pub registry: u64,
    pub sources: u64,
    pub intern_pool: u64,
    pub options: RenderOptions,
}

pub fn render_human(
    cx: RenderCtx,
    batch: Published[DiagnosticBatch],
    mut out: Vec[u8]
) -> Result[void, Stop]

pub fn render_json(
    cx: RenderCtx,
    batch: Published[DiagnosticBatch],
    mut out: Vec[u8]
) -> Result[void, Stop]

pub fn render_agent(
    cx: RenderCtx,
    batch: Published[DiagnosticBatch],
    mut out: Vec[u8]
) -> Result[void, Stop]

pub fn render_lsp(
    cx: RenderCtx,
    batch: Published[DiagnosticBatch],
    mut out: Vec[u8]
) -> Result[void, Stop]
```

| Renderer | Required output |
|---|---|
| Human | Readable source excerpts, labels, carets, causal explanation, repair help |
| JSON | Versioned structured diagnostic, machine-readable ranges, typed arguments, related information |
| Agent | Stable code, violated invariant, minimal repair operations, applicability and evidence |
| LSP | Zero-based UTF-16 positions, severity, diagnostic code, related information and revision-bound actions |

All formats view the same sealed diagnostic batch.

Renderer failure cannot corrupt or mutate a semantic query result.

## 12.6 Redacted IncidentBundle

```kova
pub enum IncidentComponent {
    Diagnostics,
    CausalGraph,
    CompilerCounters,
    PhaseTimeline,
    ResourcePressure,
    SolverSummary,
    RevisionSummary,
    ReplayMetadata,
}

pub enum IncidentReadiness {
    DiagnosticOnly,
    PartialReplay,
    Reproducible,
}

pub struct IncidentPart {
    pub kind: IncidentComponent,
    pub payload: Rows[u8],
    pub digest: Digest,
    pub complete: bool,
}

pub struct IncidentBundle {
    pub schema: u32,
    pub incident_id: Digest,
    pub build_digest: Digest,
    pub compiler_digest: Digest,
    pub revision_digest: Digest,
    pub trigger: DiagnosticCode,
    pub parts: Rows[IncidentPart],
    pub redaction_policy: Digest,
    pub redacted_fields: u32,
    pub dropped_events: u64,
    pub truncated: bool,
    pub readiness: IncidentReadiness,
    pub digest: Digest,
}
```

The initial policy preserves the strict-redaction behavior at `compiler/diagnostics/incident_bundle_schema.kova:207-225`.

### Default exclusions

- Raw source.
- Absolute user paths.
- Credentials and bearer tokens.
- Environment values.
- Raw solver scripts and models.
- Arbitrary user-provided strings.
- Process addresses.
- Raw command-line arguments.
- Private workspace identifiers.

Secrets are omitted or replaced before encoding, hashing, queue admission and persistence.

### Initial limits

| Limit | Value |
|---|---:|
| Raw bundle | 1 MiB |
| Manifest | 128 KiB |
| Individual component | 256 KiB |
| Total payload | 768 KiB |
| Components | 32 |
| Reference depth | 8 |
| Scan work | 5,000 units |
| Reader output | 64 KiB |

Evidence: `compiler/diagnostics/incident_bundle_schema.kova:359-383`.

Incident production is best effort. It cannot delay compiler cancellation or authorize compilation decisions.

---

# 13. Layered lint engine and transactional autofix

## 13.1 Rule architecture

The existing lint engine has its own tokenization and semantic snapshot interpretation at `compiler/lint/engine.kova:146-197,1628-1697`.

V2 consumes common syntax and semantic products.

```kova
package kova.lint

pub enum LintLayer {
    Lex,
    Syntax,
    Hir,
    Ownership,
    Pir,
}

pub enum LintLevel {
    Allow,
    Warn,
    Deny,
    Forbid,
}

pub struct LintRule {
    pub id: u32,
    pub code: DiagnosticCode,
    pub layer: LintLayer,
    pub required_projections: u16,
    pub requires_trivia: bool,
    pub requires_cst: bool,
    pub requires_complete_facts: bool,
    pub default_level: LintLevel,
    pub machine_applicable: bool,
    pub version: u32,
}

pub struct LintInput {
    pub subject: StableDefKey,
    pub revision: Revision,
    pub source: ContentRef[SourceFile],
    pub outline: ContentRef[FileOutline],
    pub syntax: Option[ContentRef[AstArena]],
    pub cst: Option[ContentRef[CstTree]],
    pub body: Option[ContentRef[DefBodyHir]],
    pub ownership: Option[ContentRef[OwnershipResult]],
    pub pir_digest: Option[Digest],
}

pub fn run_lint_rule(
    mut cx: ProviderCtx,
    rule: LintRule,
    input: LintInput
) -> Result[Published[DiagnosticBatch], Stop]
```

### Layer responsibilities

| Layer | Input | Representative rules |
|---|---|---|
| Lex | Token columns and optional trivia | Numeric literals, invisible characters, lexical hazards |
| Syntax | Outline, AST and optional CST | Redundant syntax, declaration structure, comments, suspicious patterns |
| HIR | Resolved signatures and checked body | Unused results, incorrect API use, redundant conversions |
| Ownership | BorrowProjection, ownership witnesses, CleanupPlan | Arena escape, arena-loop retention, invalid resource patterns |
| PIR | Validated DefPir and loop/CFG facts | Loop allocations, repeated conversions, unnecessary temporaries |

The existing PIR lint entry validates the CBPIR blob before scanning operations at `compiler/lint/pir_pass.kova:16-41`.

V2 uses validated immutable PIR products directly where available.

A lexical rule must not cause semantic body execution. A syntax-only rule must not trigger PIR materialization.

### Stable lint fingerprints

```text
H("kova.lint.v2",
  rule ID,
  rule version,
  stable definition identity,
  semantic operation identity,
  normalized arguments,
  relevant projection digest)
```

This supports baseline migration across line shifts and whitespace-only edits.

## 13.2 Revision-bound autofix

The existing auto-fix implementation already checks machine applicability and UTF-8 boundaries at `compiler/lint/autofix.kova:15-27`.

V2 promotes editing to a transaction.

```kova
pub enum FixTransactionState {
    Prepared,
    Validated,
    Staged,
    Committed,
    Aborted,
}

pub struct FilePrecondition {
    pub file: FileId,
    pub revision: Revision,
    pub content_digest: Digest,
}

@unique
pub struct FixTransaction {
    pub snapshot: u64,
    pub files: Vec[FilePrecondition],
    pub edits: Vec[FixEdit],
    pub diagnostics: Vec[Digest],
    pub state: FixTransactionState,
}

pub enum FixFailure {
    StaleRevision,
    ContentMismatch,
    InvalidUtf8Boundary,
    InvalidReplacement,
    Overlap,
    DuplicateConflict,
    NonMachineApplicable,
    ParseRegression,
    ConcurrentModification,
    WriteFailed,
    Cancelled,
}

pub fn prepare_fixes(
    batch: Published[DiagnosticBatch],
    snapshot: u64
) -> Result[FixTransaction, FixFailure]

pub fn validate_fixes(
    mut transaction: FixTransaction
) -> Result[void, FixFailure]

pub fn commit_fixes(
    move transaction: FixTransaction
) -> Result[Revision, FixFailure]
```

### Commit protocol

1. Pin the original revision.
2. Require every selected fix to be machine-applicable.
3. Validate the expected file and replaced-range digests.
4. Validate UTF-8 boundaries and replacement encoding.
5. Deduplicate identical edits.
6. Reject conflicting and overlapping edits, including ambiguously ordered zero-length edits.
7. Apply edits in reverse byte-offset order to staged immutable source images.
8. Reparse affected files.
9. Reject newly introduced syntax errors.
10. Recheck file preconditions immediately before publication.
11. Publish all staged overlays through one snapshot transaction.
12. For on-disk CLI fixes, use a recoverable journal and staged replacement so partial failures can be rolled back.

LSP code actions use versioned document edits. A client-side document revision change invalidates the transaction.

Semantic analysis cannot write source files directly.

---

# 14. Regression test selection and Test-CAS

## 14.1 Dependency capture

The existing RTS capture adapter traverses `TypedHir` at `compiler/rts/hir_capture.kova:169-252`.

V2 replaces this adapter with definition-level inputs.

```kova
package kova.rts

pub enum TestEdgeKind {
    DirectCall,
    ResolvedCall,
    FunctionPointer,
    TraitSlot,
    Global,
    ConstRead,
    LayoutRead,
    ComptimeRead,
    GenericInstance,
    DerivedItem,
    OwnershipFact,
    EffectFact,
    ManagerContract,
}

pub struct TestDependency {
    pub source: StableDefKey,
    pub target: StableDefKey,
    pub kind: TestEdgeKind,
    pub projection: Projection,
    pub digest: Digest,
}

pub struct TestNode {
    pub item: StableDefKey,
    pub instance: Option[InstanceKey],
    pub is_test: bool,
    pub body_digest: Digest,
    pub transitive_digest: Digest,
    pub dependencies: Rows[TestDependency],
    pub taint: u32,
    pub complete: bool,
}
```

### Graph digest

Compute transitive digests using SCC condensation.

```text
MemberDigest =
    H(body,
      signature-sensitive facts,
      consulted layouts,
      ownership,
      effects,
      comptime results,
      relevant configuration)

SccDigest =
    H(sorted member identities and MemberDigests,
      sorted outgoing edge identities,
      target SCC digests)

TestTransitiveDigest =
    H(test identity, containing SCC digest)
```

Dynamic dispatch edges require a complete conservative target set. Missing target information taints the test.

The existing RTS dependency graph defines direct, trait, function-pointer, global and declaration edges at `compiler/rts/sidecars.kova:31-54`.

## 14.2 Test-CAS contract

```kova
pub struct TestActionKey {
    pub test: StableDefKey,
    pub instance: Option[InstanceKey],
    pub transitive_digest: Digest,
    pub io_manifest: Digest,
    pub toolchain: Digest,
    pub target: Digest,
    pub runtime: Digest,
    pub configuration: Digest,
    pub policy: Digest,
}

pub struct TestPassReceipt {
    pub schema: u32,
    pub action: TestActionKey,
    pub result_digest: Digest,
    pub duration_ns: u64,
    pub integrity_digest: Digest,
}

pub enum TestRunReason {
    NoReceipt,
    ChangedDependency,
    ChangedIo,
    ChangedToolchain,
    ChangedTarget,
    ChangedPolicy,
    TaintedIo,
    UnknownDispatch,
    IncompleteFacts,
    InvalidReceipt,
    MandatoryRun,
    ShadowVerification,
}

pub enum TestSelection {
    Run(TestRunReason),
    PredictedSkip(Digest),
}
```

### Eligibility

A predicted skip requires:

```text
previous status == PASS
&& receipt integrity valid
&& action key equal
&& dependency closure complete
&& taint == 0
&& modeled I/O manifest valid
&& current policy permits reuse
```

Failure, timeout, skipped, interrupted and errored test outcomes cannot populate the reusable pass CAS.

The existing contract explicitly specifies PASS-only caching, I/O taint and the shadow gate at `compiler/rts/test_cas.kova:1-10`. Selection uses taint and receipt lookup at lines 422–457.

Ambient clock reads, unmodeled network access, unknown FFI behavior, untracked environment reads and incomplete dependency closures force execution.

## 14.3 `--verify-rts` graduation gate

```kova
pub struct ShadowGate {
    pub policy_digest: Digest,
    pub verified_skips: u64,
    pub false_negatives: u64,
    pub change_groups: u64,
    pub incomplete_runs: u64,
    pub promoted: bool,
}

pub struct ShadowOutcome {
    pub test: StableDefKey,
    pub predicted_skip: bool,
    pub observed_pass: bool,
    pub observed_complete: bool,
}

pub fn update_shadow_gate(
    previous: ShadowGate,
    outcomes: []ShadowOutcome
) -> ShadowGate
```

Under `--verify-rts`, every test in the expected comparison universe executes independently of the predicted skip decision.

```text
false_negative =
    predicted_skip
    && (!observed_complete || !observed_pass)

promotion =
    verified_skips >= 10,000
    && false_negatives == 0
    && incomplete_runs == 0
```

A missing result for a predicted skip is a failure. The existing implementation follows that conservative interpretation at `compiler/rts/test_cas.kova:648-655`.

The existing cumulative gate appears at lines 673–678.

### Counter integrity

- Count only independently executed shadow comparisons.
- Deduplicate repeated report ingestion.
- Bind evidence to the algorithm, configuration and policy generation.
- Reset qualification after a soundness-affecting selection-policy change.
- Persist receipts and counters through atomic publication.
- A single false negative immediately suspends skip promotion for the affected policy generation.

Until graduation, ordinary qualification runs execute the full expected test set while recording the hypothetical savings.

The 10,000-skip gate is empirical qualification. It does not establish a mathematical guarantee of future zero false negatives.

---

# 15. Self-dogfooded `std.obs`

## 15.1 Existing telemetry

`compiler/obs_compiler_path.kova:33-40` already guards disabled clock access.

The current path tracker maintains single-writer worker chains and joins them after execution at lines 70–97.

Lines 152–193 compute disjoint critical-path intervals, retain unknown wall time and serialize the existing ten phase categories.

V2 preserves critical-path accounting while extending self-observation with a bounded typed event vocabulary.

## 15.2 Fourteen bounded events

The following 14 names constitute the complete initial compiler event registry.

| ID | Event name | Bounded dimensions | Numeric payload |
|---:|---|---|---|
| 0 | `compiler.request.begin` | Command kind | Admitted worker count |
| 1 | `compiler.request.end` | Command kind, outcome | Wall time |
| 2 | `compiler.phase.end` | Phase kind | Duration |
| 3 | `compiler.query.lookup` | Provider kind, hit class | Lookup count |
| 4 | `compiler.query.execute` | Provider kind, outcome | Execution count and duration |
| 5 | `compiler.query.cutoff` | Projection kind | Early-cutoff count |
| 6 | `compiler.syntax.parse` | Parse demand | Bytes and token count |
| 7 | `compiler.sema.body` | Definition class | Actual body executions |
| 8 | `compiler.sema.ownership` | Outcome | Places, loans and CFG size |
| 9 | `compiler.sema.effect_scc` | SCC-size bucket | Worklist updates |
| 10 | `compiler.verify.solver` | Solver class, outcome | Obligations and solve time |
| 11 | `compiler.memory.pressure` | Memory tier, pressure | Used bytes and reclaimed bytes |
| 12 | `compiler.request.cancel` | Cancellation reason | Children pending and drain time |
| 13 | `compiler.diagnostics.seal` | Outcome | Errors, warnings and suppressed facts |

A future event requires an explicit schema and cardinality review.

File names, definition names, hashes, solver scripts, request IDs and free-form user text are forbidden as metric labels.

Trace correlation identifiers may be carried in supported trace envelope fields without becoming metric dimensions.

## 15.3 Event representation

```kova
package kova.obs.compiler

pub enum CompilerEventKind {
    RequestBegin,
    RequestEnd,
    PhaseEnd,
    QueryLookup,
    QueryExecute,
    QueryCutoff,
    SyntaxParse,
    SemaBody,
    SemaOwnership,
    SemaEffectScc,
    VerifySolver,
    MemoryPressure,
    RequestCancel,
    DiagnosticsSeal,
}

pub enum CompilerPhase {
    Parse,
    Resolve,
    Hir,
    Verify,
    Pir,
    Llvm,
    DirectNative,
    Link,
    Io,
    WaitLock,
}

pub enum HitClass {
    Green,
    Red,
    Miss,
    Hydrated,
    Rejected,
}

pub enum Pressure {
    Normal,
    Soft,
    High,
    Hard,
}

pub struct CompilerEvent {
    pub kind: CompilerEventKind,
    pub dimension0: u8,
    pub dimension1: u8,
    pub flags: u16,
    pub value0: u64,
    pub value1: u64,
    pub value2: u64,
}

pub struct ObsGate {
    pub enabled: bool,
    pub event_mask: u16,
    pub generation: u32,
}

pub struct WorkerCounters {
    pub events: [14]u64,
    pub provider_executions: [9]u64,
    pub projection_cutoffs: [13]u64,
    pub phases_ns: [10]u64,
    pub query_hits: [5]u64,
    pub source_bytes: u64,
    pub tokens: u64,
    pub body_typecheck_executions: u64,
    pub ownership_executions: u64,
    pub effect_updates: u64,
    pub solver_executions: u64,
    pub scratch_peak_bytes: u64,
    pub dropped_events: u64,
    pub overflowed: bool,
}

pub struct EventRing {
    pub entries: [256]CompilerEvent,
    pub head: u32,
    pub len: u32,
}

pub struct WorkerObs {
    pub gate: ObsGate,
    pub counters: WorkerCounters,
    pub ring: EventRing,
}
```

`WorkerObs` is allocated once in a worker-local observability domain when instrumentation is enabled.

The mechanism counters required by compiler acceptance tests may also be collected through a separately enabled measurement capability.

## 15.4 Zero-allocation disabled path

```kova
@pure
@no_alloc
@no_suspend
pub fn obs_enabled(gate: ObsGate, id: u8) -> bool {
    if !gate.enabled || id >= 14 {
        return false
    }

    let one: u16 = 1
    return (gate.event_mask & (one << id)) != 0
}

@no_alloc
@no_suspend
pub fn record_body_execution(
    gate: ObsGate,
    mut counters: WorkerCounters
) -> void {
    if !obs_enabled(gate, 7) { return }

    if counters.body_typecheck_executions == 0xffffffffffffffff {
        counters.overflowed = true
        return
    }

    counters.body_typecheck_executions += 1
}
```

At instrumentation sites, guard evaluation must precede construction of the event payload.

```kova
if obs_enabled(gate, 7) {
    record_body_execution(gate, mut counters)
}
```

For the disabled path:

```text
heap allocations              = 0
arena allocations             = 0
host clock calls              = 0
logger initialization         = 0
serialization calls           = 0
queue operations              = 0
trace-context materialization = 0
```

The compiler cannot pass a preformatted string, capturing closure, dynamically evaluated label expression or eagerly read timestamp as an instrumentation argument.

The outer enabled exporter converts bounded event IDs into static names and emits through `std.obs.emit_bounded`.

Existing `ObsEvent` and `EmitReceipt` definitions are at `std/obs/obs.kova:304-319`. The bounded exporter is at `std/obs/obs.kova:494-518`.

This separation is important because the enabled standard-library path performs sanitization and export-record construction.

## 15.5 Worker-local aggregation

Each worker is the sole writer of its counters until its batch barrier.

At the barrier:

```text
counter totals    = saturating sum across workers
scratch peak      = maximum across workers
overflowed        = OR across workers
dropped events    = saturating sum across workers
worker durations  = individual service-time measurements
wall duration     = monotonic request interval
critical path     = predecessor-chain interval union
```

Aggregation order is ascending stable worker-slot index.

No semantic result, query key or diagnostic identity depends on any counter.

When the event ring fills, the producer increments `dropped_events` and proceeds. Telemetry cannot block compilation.

### Critical-path accounting

Retain the established phase vocabulary:

```text
parse
resolve
hir
verify
pir
llvm
direct_native
link
io
wait_lock
```

Normalize observed critical-path intervals to disjoint half-open spans.

```text
sum(observed phase durations) + unknown_ns == wall_ns
```

Parallel CPU service time is reported separately.

The compiler must use real phase entry and exit timestamps. Estimating one phase by duplicating another phase's duration is prohibited.

---

# 16. Verification and regression test plan

## 16.1 Test layout

```text
tests/compiler_v2/
  syntax/
    tokenizer/
    outline/
    recovery/
    cst/
    utf16/

  sema/
    incremental/
    signatures/
    derive/
    coherence/
    generic_instances/
    effects/
    borrow/
      places/
      moves/
      loans/
      views/
      suspension/
      cleanup/
      quiescence/

  verify/
    obligations/
    supervisor/
    authority/
    conflict/
    kernels/
    mutations/

  diagnostics/
    canonical_order/
    causal/
    rendering/
    autofix/

  rts/
    dependency_graph/
    shadow_gate/

  obs/
    disabled/
    aggregation/
    privacy/

  determinism/
  memory/
```

The implementation must register fixtures through the repository's test infrastructure. The names below specify required cases and expected results.

## 16.2 Syntax acceptance matrix

| Test ID | Input or operation | Required assertion |
|---|---|---|
| SYN-01 | Empty file | One EOF token and one logical line |
| SYN-02 | ASCII, CJK, supplementary Unicode and combining marks | Exact UTF-8/UTF-16 round trip at scalar boundaries |
| SYN-03 | CRLF, CR and LF | Correct line starts and rejected split-CRLF edits |
| SYN-04 | LSP edit inside surrogate pair | `InsideSurrogatePair` |
| SYN-05 | Nested templates and comments | Balanced outline boundaries |
| SYN-06 | Function with braces inside strings | Correct body range |
| SYN-07 | Missing parameter separator | One primary diagnostic and recoverable later declaration |
| SYN-08 | Deeply nested expressions/types | Deterministic depth diagnostic |
| SYN-09 | Unterminated block comment | Progress to EOF within budget |
| SYN-10 | Repeated invalid tokens | No stationary parser loop |
| SYN-11 | Whitespace-only edit | Stable declaration identity and unchanged semantic digest |
| SYN-12 | File with 10,000 unrelated declarations | Demanded definition parses without constructing every body AST |
| SYN-13 | Format-preserving CST rebuild | Exact physical byte equality |
| SYN-14 | Ordinary CLI build | Zero CST and trivia allocations |
| SYN-15 | Concurrent overlay modification | Stale edit rejected without partial publication |
| SYN-16 | Reflective body and contract annotations | Required source ranges retained without full token-string duplication |

Property-based recovery tests must assert an upper bound on scanner work, parser work, recovery fuel and diagnostic count.

Every source prefix of the malformed corpus must terminate.

## 16.3 Definition-level incremental parity

For every mutation below, run:

```text
cold clean reference build of revision R
warm build of revision R-1
apply one mutation
incremental build of revision R
compare incremental and clean results
```

Compare:

- Canonical semantic projections.
- Export records.
- Borrow and cleanup projections.
- Effect summaries.
- Selected implementations.
- Generic specialization records.
- Diagnostics.
- Proof-input identities.
- Relevant generated IR and code-generation action keys.

### Mandatory 19-mutation suite

| ID | Mutation | Required invalidation behavior |
|---|---|---|
| INC-01 | No source change | Zero body provider executions |
| INC-02 | Comment or whitespace edit | Semantic projections remain green |
| INC-03 | Private arithmetic leaf-body edit | Exactly one actual body typecheck |
| INC-04 | Public parameter type change | Relevant caller typing and ABI consumers recheck |
| INC-05 | Return-view source changes from parameter 0 to 1 | BorrowDigest changes and dependent caller ownership rechecks |
| INC-06 | Mutable output-view provenance changes | Output projection and consuming ownership facts change |
| INC-07 | Add allocation to a recursive callee | Entire affected SCC gains allocation |
| INC-08 | Remove the final allocating edge from an SCC | Allocation disappears after fresh recomputation |
| INC-09 | Replace a synchronous callback with a suspending callback | Effect specialization, suspension and affected callers invalidate |
| INC-10 | Add an implementation previously missing | Negative lookup invalidates |
| INC-11 | Add a higher-priority inherent method | Previous fallback changes |
| INC-12 | Remove an implementation | Bound solver and selected dispatch invalidate |
| INC-13 | Change public aggregate layout | Layout, ABI and dependent instances invalidate |
| INC-14 | Introduce `Drop` or remove Copy eligibility | Ownership, call transfer and cleanup invalidate |
| INC-15 | Change a derive recipe or consulted field | Only affected generated definitions and downstream facts invalidate |
| INC-16 | Change an upstream generic template body | Demanded specialized instances regenerate |
| INC-17 | Create a previously absent comptime input | Negative comptime read invalidates |
| INC-18 | Change a contract, solver environment or trusted FFI digest | Relevant proof keys invalidate and unsupported optimization authority disappears |
| INC-19 | Change target or target-sensitive configuration | Target-sensitive layout, instance and codegen facts invalidate |

For each test, assert both required invalidations and prohibited unrelated work.

The existing blueprint explicitly requires a 19-mutation clean-vs-incremental suite and one body execution on a leaf edit at `docs/architecture/compiler-v2-query-mem-blueprint.md:107`.

## 16.4 Seven-component ownership tests

### PlaceTable

- Distinct aggregate fields.
- Parent/child overlap.
- Equal and partially overlapping slices.
- Adjacent disjoint half-open intervals.
- Dynamic index uncertainty.
- Shared backing through different local roots.
- Generation mismatch.
- Unknown projection conservatively overlapping.

### FlowState

- Use before initialization.
- Double move.
- One-branch move followed by use.
- Partial field move.
- Reinitialization after move.
- Unreachable predecessor.
- Loop-carried move.
- Guard failure restoring appropriate ownership state.

### LoanGraph

- Shared/shared access.
- Shared/exclusive conflict.
- Exclusive/exclusive conflict.
- Two-phase reservation and activation.
- Holder redefinition killing a prior loan.
- Closure capture causing a deferred conflict.
- Loan needed solely by cleanup.
- Join with merged origin and uncertain disjointness.

### ViewProvenance

- Return borrowed parameter.
- Return local-stack view rejection.
- Copy-parameter inline escape rejection.
- Verified external-carrier forwarding.
- Conditional `true_mask`, `false_mask` and union.
- Unknown condition.
- More than 62 source parameters.
- Cursor advance invalidation.
- Independent snapshot.
- Error-variant projection.
- Cross-package re-export identity preservation.

### SuspendAnalysis

- Check-only poll.
- Short shared view across actual suspend.
- Exclusive mutable view across suspend.
- Protected lease with and without sendability.
- TaskScope-bound value with absent barrier.
- Frame-local view escaping reclamation.
- Callback argument replay on resume.
- Unknown external call.
- Ambient manager context invalidation.

### CleanupBuilder

- Normal fallthrough.
- Explicit return.
- Error return.
- `?` success and failure split.
- Conditional `errdefer`.
- Nested defer registration.
- Break and continue.
- Partial field construction.
- Prefix cleanup.
- Cancellation during suspension.
- Registered unwind guard.
- Manager cleanup before storage release.

### QuiescenceAnalysis

- Reclaim with active pin.
- Reclaim with active write.
- Late external completion.
- Pin handoff.
- Early return without completion.
- Release of wrong generation.
- Double drop.
- Double deallocation.
- Arena reclaim skipping a required drop.
- Cleanup obligation lost at CFG exit.
- Cancellation with draining child.
- Timeout without quiescence.

The reference lifecycle error taxonomy is available at `compiler/hir_facts/drop_quiescence.kova:48-71`. The reference borrow-view error taxonomy is available at `compiler/hir_facts/borrow_views.kova:49-83`.

## 16.5 Effect solver regression tests

Require the following graph families:

| Graph | Assertion |
|---|---|
| Isolated function | Summary equals normalized direct seed |
| Linear chain | Every relevant may-effect reaches upstream callers |
| Diamond | Duplicate reachable paths do not change the semantic result |
| Self-recursion | Finite convergence |
| Mutual recursion | Every reachable effect reaches the component |
| Recursive component with removed edge | Lost effects disappear |
| Split component | Distinct new summaries computed independently |
| Merged components | Fresh component recomputation |
| Concrete callback | Five-dimensional substitution |
| Forwarded callback | Symbolic columns preserved |
| Unknown callback | Conservative upper bound |
| Trait callback | Contract obligations checked against selected implementation |
| Callback parameter 15 | Accepted when otherwise valid |
| Callback parameter 16 | Documented diagnostic |
| Escaped callback | Escape diagnostic |

Compare the SCC engine against a simple independent whole-graph fixed-point oracle on generated small graphs.

Require equality for all normalized effect summaries.

## 16.6 Coherence and monomorphization tests

1. Local trait with foreign receiver.
2. Local receiver with foreign trait.
3. Foreign trait and foreign receiver orphan rejection.
4. Overlapping generic and concrete heads.
5. Provably disjoint receiver heads.
6. Negative method dependency invalidation.
7. Negative trait-bound dependency invalidation.
8. Stable generated identity after unrelated file insertion.
9. Derived and manual implementation collision.
10. Identical instance demands on multiple workers.
11. Different effect arguments producing distinct instances.
12. Different implementation evidence producing distinct instances.
13. Public cross-package generic with a private internal helper.
14. A private nominal argument blocking shared emission.
15. Mutually recursive instance references.
16. Unbounded specialization-depth rejection.
17. Template-body edit invalidating specialized code.
18. Upstream template ownership remaining immutable during downstream specialization.

The following counters are mandatory:

```text
typed_hir_materializations              == 0
upstream_typed_hir_copies               == 0
pkg_exports_merge_from_calls            == 0
unrequested_generic_instances           == 0
duplicate_instance_publications          == 0
```

## 16.7 Z3 verified-kernel CI lane

Proposed independently runnable lane:

```text
compiler-v2-verified-kernels
    ├── verifier capability probes
    ├── proof environment recording
    ├── positive exact and inductive verification
    ├── independent premise-consistency checks
    ├── boundary-value executions
    ├── mutation verification
    ├── production-kernel binding audit
    ├── ghost-erasure audit
    └── evidence publication
```

### Positive lane requirements

Every verified kernel must satisfy:

```text
discovered_required_obligations > 0
emitted_required_obligations == discovered_required_obligations
discharged_required_obligations == emitted_required_obligations

unsupported_obligations == 0
unknown_obligations == 0
timeout_obligations == 0
contradictory_premises == 0
vacuous_obligations == 0
unreviewed_exemptions == 0
bounded_only_obligations == 0
```

The solver lane records solver executable identity, version, target representation, verification environment and exact obligation identities.

A generated SMT file without solver execution cannot satisfy this lane.

### Mandatory non-vacuity protocol

For every kernel:

1. Verify that its preconditions are satisfiable.
2. Exhibit reachable accepted inputs.
3. Exhibit reachable rejected inputs.
4. Check applicable boundary values.
5. Verify the genuine implementation.
6. Introduce one semantic mutation while retaining the original contracts.
7. Require an actual counterexample or arithmetic safety violation for that mutant.
8. Confirm that the original implementation remains proved after removing the mutation.

A mutation rejected by ordinary parsing or type checking does not count as a successful verification mutant.

### Mutation qualification matrix

| Kernel | Minimum mandatory mutants | Required result |
|---|---:|---|
| VK-01 | 5 | 100% detected |
| VK-02 | 6 | 100% detected |
| VK-03 | 5 | 100% detected |
| VK-04 | 8 | 100% detected |
| VK-05 | 7 | 100% detected |
| VK-06 | 8 | 100% detected |
| VK-07 | 7 | 100% detected |
| VK-08 | 9 | 100% detected |

**Total minimum qualification corpus: 55 mandatory mutants.**

Mutants covering shell responsibilities, including stale SCC seeds, multi-resource atomicity, topological dependency ordering and pin-token identities, receive their counterexamples through the corresponding integration checks. The proof report must distinguish these from solver-discovered pure-kernel violations.

The runtime interpreter or native implementation should independently execute generated boundary-value fixtures to check the verified encoding against production behavior.

## 16.8 Solver supervision and authority tests

Use controlled solver substitutes and real Z3 executions in separate fixture groups.

| Test | Expected result |
|---|---|
| Missing executable | `MissingSolver` |
| Exit 0 with valid `unsat` | Successful expected-polarity check |
| Exit nonzero with `unsat` | Protocol error |
| Exit 0 with `sat` for safety obligation | Counterexample |
| `unsat` for premise consistency | Contradictory premises |
| `unknown` with timeout reason | Timeout |
| Resource-limit reason | ResourceLimit |
| Malformed UTF-8 | Protocol error |
| Two verdicts | Protocol error |
| Unexpected stderr | Protocol error |
| Output totaling 4,194,303 bytes | Eligible for protocol validation |
| Output totaling 4,194,304 bytes | OutputLimit |
| Child ignores initial termination | Forced kill and bounded reap |
| Child cannot immediately reap | Draining ownership retained |
| Cancellation during witness minimization | Primary SAT result preserved |
| Superseded revision | Authority unavailable |
| Valid cached report | Rendering only |
| Validated certificate without live execution | Manager-PCO denied |
| Bounded proof | Manager-PCO denied |
| Changed operand or path identity | Manager-PCO denied |
| Changed manager generation or footprint | Manager-PCO denied |
| Missing caller entry discharge | Manager-PCO denied |
| Quarantined or revoked fact | Runtime check retained |
| Reused consumed authority | Rejected |

Additionally verify that no process capability can be duplicated, serialized, double-closed or left without an owning supervisor.

## 16.9 OBS conflict tests

Required reconciliation scenarios:

- Same-build proof contradiction.
- Cross-build coexistence.
- Specification drift.
- Rule implementation change.
- Observation model mismatch.
- Premise not satisfied.
- Probe gap.
- Missing coverage.
- Contradictory premises.
- Direct quarantine.
- Transitive quarantine.
- Recovery blocked by an upstream quarantine.
- Recovery with a mismatched theorem.
- Recovery with complete fresh evidence.
- Forged observation claiming unconditional proof.

Reconciliation output must preserve existing bounded witness information and deterministic revocation behavior.

## 16.10 Diagnostic and autofix tests

Require canonical equality across:

- Cold and incremental execution.
- Disk-hydrated and freshly computed facts.
- CLI and daemon execution.
- Different worker counts.
- Different completion schedules.

Format-specific tests verify:

- Human display coordinates.
- JSON schema and identity stability.
- Agent invariant and repair metadata.
- LSP UTF-16 ranges.
- Origin truncation.
- Causal graph cycle handling.
- Stable duplicate suppression.
- Diagnostic budget enforcement after canonical sorting.

Autofix tests include overlapping edits, duplicate edits, stale revisions, changed content digests, Unicode boundaries, concurrent document modifications, partial write failures and parse regressions.

## 16.11 RTS acceptance

The shadow campaign must span edits involving:

1. Arithmetic bodies.
2. Generic instances.
3. Trait dispatch.
4. Function pointers.
5. Constants.
6. Aggregate layout.
7. Derived methods.
8. Comptime inputs.
9. Global initializers.
10. Memory ownership.
11. Runtime configuration.
12. External I/O manifests.

Graduation is prohibited while:

```text
verified_skips < 10,000
OR false_negatives != 0
OR incomplete_runs != 0
```

An intentionally incomplete dependency edge must be included as a negative campaign fixture and must cause the shadow gate to detect a false negative.

## 16.12 Determinism across 1, 4, 8 and 16 workers

For each workload, execute the same pinned source snapshot across all four configurations.

| Product | Required equality |
|---|---|
| Stable definition keys | Byte-identical |
| Declaration index | Canonically identical |
| All 13 semantic projection digests | Identical |
| Generic instance identities | Identical |
| Derived item identities | Identical |
| Normalized effect summaries | Identical |
| Borrow projections | Identical |
| Cleanup routes | Identical |
| Diagnostic facts | Identical |
| JSON and agent diagnostics | Byte-identical after excluding declared volatile metadata |
| SMT semantic formulas | Identical |
| Proof obligation keys | Identical |
| RTS selected tests | Identical |
| Code-generation action keys | Identical |

The fixture runner must introduce randomized task completion delays and repeated warm/cold execution.

Timing, process IDs, allocated addresses, operational resource counters and trace identifiers are exempt from semantic byte-equality comparisons.

A worker-count change cannot alter a successful compilation's semantic output.

Resource exhaustion must produce a resource outcome, without silently changing semantic analysis.

## 16.13 Disabled telemetry zero-allocation proof

The test requires three independent forms of evidence.

### A. Static effect verification

Annotate disabled-path predicates and leaf counter operations with:

```kova
@no_alloc
@no_suspend
```

Introduce a negative fixture that constructs a `String`, grows a `Vec` or allocates an event payload before the disabled gate. Compilation must reject the allocation contract where it applies.

### B. Allocation instrumentation

Measure a warmed worker executing at least 10 million disabled instrumentation calls.

```text
native_alloc_count_delta == 0
native_alloc_bytes_delta == 0
arena_alloc_count_delta  == 0
arena_alloc_bytes_delta  == 0
clock_call_delta         == 0
obs_queue_delta          == 0
```

The measurement excludes fixture construction and teardown.

Repeat inside:

- Token scanning.
- Body checking.
- Loan traversal.
- Effect propagation.
- Solver scheduling.
- Diagnostic collection.

The compiler event gate must remain free of allocations even when initialization of the enabled observability subsystem has never occurred.

### C. Generated-code audit

Inspect optimized native code for the disabled gate.

Require:

- A direct enabled-state branch or compile-time elimination.
- No allocator call.
- No formatter call.
- No logger registration.
- No clock call.
- No unconditional event-object initialization.

At least one deliberately broken instrumentation site must cause the allocation test to fail.

## 16.14 Memory and cancellation qualification

Adopt the blueprint's T0–T4 budget model.

| Tier | Soft | Hard |
|---|---:|---:|
| T0 process/daemon | 32 MiB | 48 MiB |
| T1 structural interning | 64 MiB | 96 MiB |
| T2 immutable artifacts and facts | 160 MiB | 224 MiB |
| T3 scratch | 64 MiB | 96 MiB |
| T4 reusable worker state | 32 MiB | 48 MiB |

The global soft/hard envelope remains 384/512 MiB for the eight-worker debug reference. Individual tier ceilings are reservations under the global governor.

Reference: `docs/architecture/compiler-v2-query-mem-blueprint.md:60-74`.

Mandatory stress cases:

1. One exceptionally large function.
2. Thousands of independent small definitions.
3. Deep generic specialization.
4. Dense recursive effect SCCs.
5. Highly branching borrow CFGs.
6. 1,000 alternating source edits.
7. 10,000 cancelled queries.
8. Concurrent old and new source snapshots.
9. Solver cancellation during output draining.
10. T2 publication failure after successful T3 analysis.
11. Nested query cancellation.
12. Memory-pressure-induced retention reduction.

Required invariants:

```text
leases_after_request_drain == 0
scratch_frames_after_drain == 0
orphaned_process_owners == 0
unaccounted_publication_bytes == 0
dangling_scratch_references == 0
double_cleanup_count == 0
retired_domain_ledger_used_bytes == 0
```

The 1,000-edit daemon campaign must preserve the blueprint's steady-state growth objective of at most 32 MiB.

---

# 17. Breaking implementation sequence

The replacement can be developed in independently reviewable checkpoints while keeping the final compiler cutover atomic.

No checkpoint introduces a compatibility materializer.

| Checkpoint | Deliverable | Completion gate |
|---|---|---|
| S04-01 | Core IDs, stable identity, projection and storage contracts | Canonical encoding and independent ownership tests |
| S04-02 | SourceFile, overlays and LineIndex | Unicode and snapshot tests |
| S04-03 | Tokenizer and compact token columns | Allocation and scanner-progress tests |
| S04-04 | FileOutline, anchors and declaration indexing | Stable identity and body-boundary tests |
| S04-05 | AstArena, recovery and opt-in CST | Lossless syntax and bounded recovery |
| S04-06 | DiagnosticFact, collectors and sealing | Deterministic no-formatting producer tests |
| S04-07 | Declaration resolution and checked signatures | Independent signature publication |
| S04-08 | Typed derive expansion | Deterministic generated identities |
| S04-09 | Definition-local body checking | Actual single-function execution |
| S04-10 | PlaceTable and FlowState | Move and partial-initialization parity |
| S04-11 | LoanGraph and ViewProvenance | Lifetime and cross-package projection parity |
| S04-12 | SuspendAnalysis | Suspension admission matrix |
| S04-13 | CleanupBuilder and QuiescenceAnalysis | Four-exit cleanup parity |
| S04-14 | Effect SCC solver | Fresh-seed and callback fixed-point tests |
| S04-15 | Coherence and negative dependencies | Lookup invalidation tests |
| S04-16 | GenericTemplate and instance specialization | Zero upstream HIR copies |
| S04-17 | Definition finalization and downstream contract integration | DefinitionFacts consumption without package materialization |
| S04-18 | Seven-module SMT engine | Formula, coverage and verdict parity |
| S04-19 | One-shot Z3 supervision | Cancellation, cap and reap tests |
| S04-20 | Evidence separation and six-module conflict engine | Live-authority and quarantine tests |
| S04-21 | VK-01 through VK-03 | P0 proof and mutation gates |
| S04-22 | VK-04 through VK-06 | P1 proof and mutation gates |
| S04-23 | VK-07 and VK-08 | P2 proof and mutation gates |
| S04-24 | Lazy renderers and incident bundles | Format parity and redaction |
| S04-25 | Layered lint and transactional fixes | Projection-demand and stale-edit tests |
| S04-26 | RTS and Test-CAS | Shadow-mode soundness campaign |
| S04-27 | Compiler `std.obs` | Disabled zero-allocation qualification |
| S04-28 | Remove legacy semantic execution and switch consumers | Clean import graph and complete breaking cutover |
| S04-29 | Integrated compiler qualification | Incremental, determinism, bootstrap and memory gates |

Each checkpoint is an independently reviewable implementation unit. The user-requested read-only scope applies to this design exercise, so these are future implementation checkpoints.

## 17.1 Legacy deletion manifest

The final integration removes or replaces the following responsibilities.

| Legacy location | V2 destination |
|---|---|
| `compiler/kova_syntax*.kova` | `kova.source`, `kova.syntax` |
| `compiler/kova_hir_model.kova` package aggregate | Immutable `kova.hir` products |
| `compiler/kova_hir_resolve*.kova` | `sema/declarations`, `sema/resolve`, `sema/types` |
| `compiler/kova_hir_check*.kova` | Definition-level body and signature services |
| `compiler/kova_hir_borrow.kova` | Seven-component `sema/borrow` engine |
| `compiler/kova_hir_effects.kova` | `sema/effects` |
| `compiler/kova_hir_derive.kova` | `sema/derive` |
| `compiler/kova_hir_mono*.kova` | `sema/mono` |
| `compiler/kova_hir_coherence.kova` | `sema/coherence` |
| `compiler/hir_facts/` | Typed `kova.hir.facts` contracts and verified shared analysis primitives |
| `compiler/verify/hir_to_smt.kova` | Seven verification domain modules |
| `compiler/verify/verify_obs_conflict.kova` | Six evidence reconciliation modules |
| `compiler/diagnostics/` | Structured diagnostic model, rendering, causal and incident services |
| `compiler/lint/engine.kova` | Layered rule execution |
| `compiler/rts/hir_capture.kova` | Definition-level dependency capture |
| `compiler/obs_compiler_path.kova` | Typed compiler observation service |

The PIR, comptime, verification, lint, RTS, daemon and LSP consumers must be migrated in the same breaking integration.

A repository boundary audit must reject new references to:

```text
TypedHir
DomainVec[TypedHir]
upstream_hirs
mono_import_src_func_body
package-wide mutable borrow state
semantic string-attribute fact transport
semantic diagnostic message concatenation
```

Historical fixtures and documentation may retain identifiers when explicitly recording removed behavior.

## 17.2 Bootstrap qualification

The compiler receives no language-feature exemptions.

Follow the holistic blueprint's B0–B5 qualification requirements at `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:22-35,107`.

| Gate | Requirement |
|---|---|
| B0 | Record feature use, ownership, negative fixture and intended payoff |
| B1 | Establish `N-1` compiler capability for required syntax and runtime interfaces |
| B2 | Complete direct and portable Stage-0 → Stage-1 bootstrap lanes |
| B3 | Establish Stage-2/Stage-3 fixed point and Stage-0 independence |
| B4 | Complete differential, incremental, determinism and memory qualification |
| B5 | Promote qualified features and verified compiler products |

The independently hosted Z3 verification lane must not introduce a solver dependency into offline compiler bootstrap.

The final production compiler may call the qualified pure kernels without loading Z3 during ordinary compilation.

---

# 18. Final acceptance criteria

SDD-04 is complete only when every mandatory gate below passes.

| ID | Acceptance gate | Required result |
|---|---|---|
| AC-01 | Legacy semantic aggregate | Zero `TypedHir` production references |
| AC-02 | Compatibility materialization | Zero implementations and invocations |
| AC-03 | Leaf body edit | Exactly one body typecheck execution |
| AC-04 | Unchanged revision | Zero body typecheck executions |
| AC-05 | Cross-package eager export merging | Zero calls |
| AC-06 | Upstream HIR copying | Zero copies |
| AC-07 | Ordinary compiler CST demand | Zero CST/trivia allocations |
| AC-08 | Syntax recovery | Bounded progress on every malformed fixture |
| AC-09 | Ownership decomposition | All seven component suites pass |
| AC-10 | Cleanup coverage | Normal, error, unwind and cancel routes validated |
| AC-11 | Effect soundness | Fresh recomputation handles added and removed edges |
| AC-12 | Coherence soundness | Negative dependencies invalidate all affected lookups |
| AC-13 | Incremental parity | All 19 mutation classes pass |
| AC-14 | Verified kernels | All eight families qualified |
| AC-15 | Mutation coverage | All 55 mandatory mutations detected |
| AC-16 | Solver supervision | Combined 4 MiB cap, bounded escalation and eventual reap |
| AC-17 | Manager-PCO | Only live operation-bound authority can remove a check |
| AC-18 | Structured diagnostics | Zero eager semantic diagnostic formatting |
| AC-19 | Determinism | Equal semantic outputs across 1/4/8/16 workers |
| AC-20 | RTS | At least 10,000 verified skips and zero false negatives |
| AC-21 | Disabled compiler telemetry | Zero allocations, clock calls and queue operations |
| AC-22 | Cancellation | 10,000 cancelled queries with zero leaked leases and frames |
| AC-23 | Daemon memory | At most 32 MiB steady-state growth across 1,000 alternating edits |
| AC-24 | Bootstrap | B0–B5 qualification complete |

## Architectural conclusion

The central unit of compiler v2 is an **independently owned, immutable definition product**.

`FileOutline` discovers it. Semantic providers establish its meaning. The ownership engine establishes its lifetime and cleanup obligations. The SCC solver establishes its effects. Generic specialization creates independently keyed concrete definitions. Verification establishes explicitly scoped evidence. Diagnostics and observability explain execution without becoming semantic dependencies.

The principal breaking change is the complete removal of package-wide mutable `TypedHir` execution. Definition-level ownership, dependency recording, immutable publication and evidence authority become the contracts shared by every downstream compiler consumer.