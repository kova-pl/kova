#pragma once

#include <string_view>

namespace keel::driver::repl {

inline constexpr std::string_view kTier0Overview = R"DTS(Available facades on `k` (34 primitives across 7 facades):
  k.info(...targets) -> string              Progressive .d.ts disclosure (facades, methods, types)
  k.vars() / k.clear(name?) / k.help(topic) Session bindings & multi-step refactoring recipes
  k.sym.{outline, slice, search, pkgGraph, doc}
  k.hir.{refs, impls, callGraph, contextChain, errorFlow, islandFlow, fieldImpact, purityAudit}
  k.diag.{workspace, hole, suggestFix, explain}
  k.tx.begin(label?) -> OverlayTx           In-process <2ms SourceOverlay (.patch/.replace/.insertAfter/.deleteSymbol/.manageImports/.check/.commit)
  k.refactor.{rename, updateSignature, addEnumVariant, extractFn, moveSymbol}
  k.verify.{testAffected, updateSnapshots, allocProfile, simDeterminism})DTS";

inline constexpr std::string_view kKeelReplDts = R"DTS(export type SymbolKind = "fn" | "struct" | "enum" | "trait" | "impl" | "const" | "type";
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
  info(...targets: string[]): string;
  vars(): string[];
  clear(name?: string): void;
  stats(): WorkspaceStats;
  help(topic?: string): string;
  readonly sym: {
    outline(scope?: string, opts?: { pubOnly?: boolean }): SymbolSummary[];
    slice(symbol: string, hops?: 1 | 2): SliceBundle;
    search(query: string, filter?: SymbolSearchFilter): SymbolSummary[];
    pkgGraph(pkg?: string): PackageNode[];
    doc(symbol: string): DocBundle;
  };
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
  readonly diag: {
    workspace(severity?: DiagSeverity): DiagnosticItem[];
    hole(tx: OverlayTx | null, symbol: string, holeName?: string): HoleContext;
    suggestFix(codeOrRule: string, file?: string, line?: number): QuickFixCandidate[];
    explain(code: string): CodeExplanation;
  };
  readonly tx: {
    begin(label?: string): OverlayTx;
  };
  readonly refactor: {
    rename(tx: OverlayTx, target: string, newName: string): number;
    updateSignature(tx: OverlayTx, fnOrTraitMethod: string, spec: SignatureUpdateSpec): { updatedDecls: number; updatedCalls: number };
    addEnumVariant(tx: OverlayTx, enumSymbol: string, variantDecl: string): EnumEvolutionPlan;
    extractFn(tx: OverlayTx, symbol: string, opts: { snippet: string; newName: string }): { newSymbol: string; signature: string };
    moveSymbol(tx: OverlayTx, symbol: string, destFile: string): { movedSymbol: string; updatedFiles: string[] };
  };
  readonly verify: {
    testAffected(symbols?: string[]): TestRunSummary;
    updateSnapshots(symbols?: string[]): SnapshotUpdateReport;
    allocProfile(testFile: string, category?: string): { ok: boolean; exitCode: number; evidenceCount: number; output: string };
    simDeterminism(testFile: string, seeds?: number[]): { deterministic: boolean; seedsChecked: number[]; digests: string[] };
  };
};)DTS";

inline std::string help_recipe(std::string_view topic) {
    if (topic == "enum_evolution") {
        return "const tx = k.tx.begin('add_variant');\n"
               "const plan = k.refactor.addEnumVariant(tx, 'OrderStatus', 'Disputed');\n"
               "// Inspect both plan.exhaustiveSitesToFill AND plan.wildcardHazards (`_ =>`), patch each, then:\n"
               "tx.commit({ runAffectedTests: true });";
    }
    if (topic == "trait_signature") {
        return "const tx = k.tx.begin('sig_update');\n"
               "k.refactor.updateSignature(tx, 'PaymentChannel.refund', {\n"
               "  addParam: { name: 'idem_key', type: 'i64', defaultArg: '1' }\n"
               "});\n"
               "tx.commit({ runAffectedTests: true });";
    }
    if (topic == "context_propagation") {
        return "const chain = k.hir.contextChain('book_net_settlement');\n"
               "// Check chain.transitiveChains for unbound slots with `hasOrelseFallback: true`, then wrap caller in `with (SLOT: ...)`";
    }
    if (topic == "typed_hole") {
        return "const tx = k.tx.begin('hole_probe');\n"
               "tx.patch('my_fn', 'return 0', 'return ?hole');\n"
               "const ctx = k.diag.hole(tx, 'my_fn', '?hole'); // returns expectedType, localsInScope, matchingCandidates";
    }
    if (topic == "snapshot_update") {
        return "k.verify.updateSnapshots(['pricing_rules']); // runs inline tests and updates inspect(..., content: '...') literals";
    }
    return "Topics: 'enum_evolution' | 'trait_signature' | 'context_propagation' | 'typed_hole' | 'snapshot_update'";
}

struct DiagDocEntry {
    const char* code;
    const char* category;
    const char* summary;
    const char* remediation;
};

inline DiagDocEntry explain_diag_code(std::string_view code) {
    static constexpr DiagDocEntry table[] = {
        {"E0201", "resolution", "Undefined symbol, function, or type identifier in current package scope.",
         "Check `k.sym.search(name)` for the defining package and add an explicit `import <pkg>` via `tx.manageImports`."},
        {"E0211", "visibility", "Attempted cross-package access to a private function, method, or struct field.",
         "Mark the declaration or `impl` method `pub` in its owning package, or call a public constructor/accessor."},
        {"E0308", "type_mismatch", "Expression type does not match the declared parameter, binding, or return type.",
         "Use `k.diag.hole(tx, symbol)` at the expression site to inspect exact expectedType and matching in-scope bindings."},
        {"E1902", "modal_isolation", "ErrorManager.decide unconditionally returns IsolateTask while holding a shared lock.",
         "Branch on `holding_shared_lock` and escalate or abort instead of isolating a task that holds shared lock state."},
        {"W0101", "lint_imports", "Unused `import` declaration in module header.",
         "Apply `k.diag.suggestFix('W0101', file)` or `tx.manageImports(file, { remove: [pkg] })`."},
        {"W0102", "lint_locals", "Local variable binding is never read.",
         "Prefix intentional unused bindings with `_` or remove the dead binding."},
        {"W0103", "lint_mutability", "Local binding declared `let mut` is never mutated.",
         "Remove `mut` to keep local bindings immutable by default."},
        {"W0104", "lint_dead_code", "Private function, nominal type, or constant has zero workspace references.",
         "Delete via `tx.deleteSymbol(symbol)` or export with `pub` if part of package surface."},
        {"W0108", "lint_resource", "Value owning a `close`/`destroy` lifecycle method exits scope without explicit cleanup.",
         "Register `defer val.close()` or bind with `using` immediately upon acquisition."},
    };
    for (const auto& item : table) {
        if (code == item.code) return item;
    }
    return {
        "GENERIC",
        "compiler_diagnostic",
        "Stage-1 semantic or pattern-exhaustiveness constraint violation.",
        "Run `tx.check()` or `k.diag.workspace('error')` to inspect exact span, expectedType, and enclosing symbol.",
    };
}

}  // namespace keel::driver::repl
