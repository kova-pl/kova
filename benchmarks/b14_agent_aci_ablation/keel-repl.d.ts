// TypeScript progressive-disclosure contract for the 7-facade / 34-primitive Keel Agent REPL (`keelc mcp`).
// Tier 0 exposes facade names and method return types (~150 tokens); `k.info(...)` expands Tier 1/2 declarations on demand.

export type SymbolKind = "fn" | "struct" | "enum" | "trait" | "impl" | "const" | "type";
export type RefAccess = "read" | "mutate" | "construct" | "wildcard_match";
export type CallDirection = "callees" | "callers" | "both";
export type DiagSeverity = "error" | "warning" | "note";

export interface SymbolSummary {
  name: string;
  qualifiedName: string;
  kind: SymbolKind;
  file: string;
  line: number;
  endLine: number;
  signature: string;
  declaredEffects: string[];
  inferred: {
    maySuspend: boolean;
    allocates: boolean;
    hasSideEffects: boolean;
    evacuates: boolean;
    contextReads: string[];
    transitiveContextReads: string[];
    hasOrelseFallback: boolean;
  };
}

export interface SliceBundle {
  target: SymbolSummary;
  body: string;
  referencedTypes: { qualifiedName: string; file: string; definition: string }[];
  directCallees: SymbolSummary[];
  inlineTests: { name: string; file: string; line: number; source: string }[];
}

export interface SymbolSearchFilter {
  kind?: SymbolKind;
  returnType?: string;
  paramType?: string;
  effect?: string;
  annotation?: string;
  pubOnly?: boolean;
  package?: string;
}

export interface PackageNode {
  package: string;
  file: string;
  imports: string[];
  importedBy: string[];
  symbolCount: number;
  surfaceDigest: string;
}

export interface DocBundle {
  qualifiedName: string;
  signature: string;
  moduleDoc: string;
  symbolDoc: string;
  deprecated: string;
  inlineTests: { name: string; line: number; source: string }[];
}

export interface RefEdge {
  target: string;
  access: RefAccess;
  file: string;
  line: number;
  col: number;
  enclosingSymbol: string;
  snippet: string;
}

export interface ImplBinding {
  traitName: string;
  forType: string;
  qualifiedImpl: string;
  file: string;
  line: number;
  endLine: number;
  methods: { name: string; qualifiedName: string; signature: string; line: number; maySuspend: boolean }[];
}

export interface CallGraphResult {
  root: string;
  direction: CallDirection;
  depth: number;
  edges: { caller: string; callee: string; kind: string; line: number }[];
  reachable: string[];
}

export interface ContextChainReport {
  symbol: string;
  directReads: string[];
  directBinds: string[];
  transitiveChains: { slot: string; chain: string[]; hasOrelseFallback: boolean; boundAlongPath: boolean }[];
}

export interface ErrorFlowReport {
  symbol: string;
  returnType: string;
  returnsResult: boolean;
  trySites: { line: number; snippet: string }[];
  catchSites: { line: number; snippet: string }[];
  orelseSites: { line: number; snippet: string }[];
  errOrigins: { line: number; snippet: string }[];
}

export interface IslandFlowReport {
  symbol: string;
  evacuates: boolean;
  allocations: { line: number; kind: string; inLoop: boolean; managed: boolean }[];
  managerNodes: { id: string; kind: string; name: string }[];
  managerEdges: { from: string; to: string; kind: string; field: string }[];
  evacuateSites: { line: number; kind: string; copiesBuffers: boolean }[];
}

export interface FieldImpactReport {
  targetType: string;
  member: string;
  directSites: RefEdge[];
  impactedFunctions: string[];
  impactedTests: string[];
}

export interface PurityAuditReport {
  symbol: string;
  canBePure: boolean;
  canBeNoAlloc: boolean;
  canBeNoSuspend: boolean;
  blockers: { reason: string; sourceSymbol: string; detail: string }[];
}

export interface DiagnosticItem {
  code: string;
  severity: DiagSeverity;
  file: string;
  line: number;
  col: number;
  message: string;
  expectedType?: string;
  actualType?: string;
  hint?: string;
}

export interface HoleContext {
  symbol: string;
  holeName: string;
  line: number;
  col: number;
  expectedType: string;
  requiredEffects: string[];
  localsInScope: { name: string; expr: string; type: string; isMut: boolean; compatible: boolean }[];
  matchingCandidates: { qualifiedName: string; kind: string; signature: string }[];
  allHoles?: HoleContext[];
}

export interface WorkspaceStats {
  snapshotId: string;
  fileCount: number;
  symbolCount: number;
  sharedCache: {
    memoryHits: number;
    sharedDiskHits: number;
    misses: number;
    lastFingerprint: string;
  };
}

export interface QuickFixCandidate {
  code: string;
  title: string;
  file: string;
  startOffset: number;
  endOffset: number;
  replacement: string;
}

export interface CodeExplanation {
  code: string;
  category: string;
  summary: string;
  remediation: string;
}

export interface TxCheckReport {
  ok: boolean;
  snapshotId: string;
  touchedFiles: string[];
  touchedSymbols: string[];
  newDiagnostics: DiagnosticItem[];
  preExistingCount: number;
  checkWallMs: number;
}

export interface TestRunSummary {
  ok: boolean;
  selectedFiles: string[];
  selectedTests: string[];
  skippedFiles: number;
  passedCount: number;
  wallMs: number;
  output: string;
}

export interface CommitResult {
  committed: boolean;
  snapshotId: string;
  writtenFiles: string[];
  check: TxCheckReport;
  tests?: TestRunSummary;
}

export interface SignatureUpdateSpec {
  addParam?: { name: string; type: string; defaultArg?: string };
  newReturnType?: string;
}

export interface EnumEvolutionPlan {
  enumSymbol: string;
  addedVariant: string;
  exhaustiveSitesToFill: { file: string; line: number; enclosingSymbol: string; message: string }[];
  wildcardHazards: RefEdge[];
}

export interface SnapshotUpdateReport {
  updatedCount: number;
  updatedFiles: string[];
  diff: string;
  testsOk: boolean;
}

export interface OverlayTx {
  readonly label: string;
  patch(symbolOrTest: string, oldSnippet: string, newSnippet: string): OverlayTx;
  replace(symbol: string, fullDeclCode: string): OverlayTx;
  insertAfter(anchorSymbol: string, newDeclCode: string): OverlayTx;
  deleteSymbol(symbol: string): OverlayTx;
  manageImports(file: string, opts: { add?: string[]; remove?: string[] }): OverlayTx;
  diff(): string;
  check(): TxCheckReport;
  commit(opts?: { runAffectedTests?: boolean }): CommitResult;
  rollback(): void;
}

export declare const k: {
  // Facade 1: Session & progressive disclosure (3 primitives)
  info(...targets: string[]): string;
  vars(): string[];
  clear(name?: string): void;
  stats(): WorkspaceStats;
  help(topic?: string): string;

  // Facade 2: Signature skeleton, 1-hop slice & package DAG (5 primitives)
  readonly sym: {
    outline(scope?: string, opts?: { pubOnly?: boolean }): SymbolSummary[];
    slice(symbol: string, hops?: 1 | 2): SliceBundle;
    search(query: string, filter?: SymbolSearchFilter): SymbolSummary[];
    pkgGraph(pkg?: string): PackageNode[];
    doc(symbol: string): DocBundle;
  };

  // Facade 3: Stage-1 Typed HIR semantic flow queries (8 primitives)
  readonly hir: {
    refs(target: string, opts?: { access?: RefAccess[] }): RefEdge[];
    impls(traitOrType: string): ImplBinding[];
    callGraph(symbol: string, dir?: CallDirection, depth?: number): CallGraphResult;
    contextChain(symbol: string): ContextChainReport;
    errorFlow(symbol: string): ErrorFlowReport;
    islandFlow(symbol: string): IslandFlowReport;
    fieldImpact(structOrEnum: string, fieldOrVariant?: string): FieldImpactReport;
    purityAudit(symbol: string): PurityAuditReport;
  };

  // Facade 4: Compact diagnostics & typed holes (4 primitives)
  readonly diag: {
    workspace(severity?: DiagSeverity): DiagnosticItem[];
    hole(tx: OverlayTx | null, symbol: string, holeName?: string): HoleContext;
    suggestFix(codeOrRule: string, file?: string, line?: number): QuickFixCandidate[];
    explain(code: string): CodeExplanation;
  };

  // Facade 5: Stateful multi-symbol overlay transactions (7 primitives: begin + patch/replace + insertAfter + deleteSymbol + manageImports + check + commit)
  readonly tx: {
    begin(label?: string): OverlayTx;
  };

  // Facade 6: Compiler-grade cross-package semantic refactorings (5 primitives)
  readonly refactor: {
    rename(tx: OverlayTx, target: string, newName: string): number;
    updateSignature(tx: OverlayTx, fnOrTraitMethod: string, spec: SignatureUpdateSpec): { updatedDecls: number; updatedCalls: number };
    addEnumVariant(tx: OverlayTx, enumSymbol: string, variantDecl: string): EnumEvolutionPlan;
    extractFn(tx: OverlayTx, symbol: string, opts: { snippet: string; newName: string }): { newSymbol: string; signature: string };
    moveSymbol(tx: OverlayTx, symbol: string, destFile: string): { movedSymbol: string; updatedFiles: string[] };
  };

  // Facade 7: Incremental verification, inline snapshots & DST simulation (4 primitives)
  readonly verify: {
    testAffected(symbols?: string[]): TestRunSummary;
    updateSnapshots(symbols?: string[]): SnapshotUpdateReport;
    allocProfile(testFile: string, category?: string): { ok: boolean; exitCode: number; evidenceCount: number; output: string };
    simDeterminism(testFile: string, seeds?: number[]): { deterministic: boolean; seedsChecked: number[]; digests: string[] };
  };
};
