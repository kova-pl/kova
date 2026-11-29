// TypeScript progressive-disclosure contract for the P0 12-primitive Keel Agent REPL.
// Tier 0 exposes facade names and method return types only; k.info(...) expands Tier 1/2 declarations on demand.

export type SymbolKind = "fn" | "struct" | "enum" | "trait" | "impl" | "const" | "type";
export type RefAccess = "read" | "mutate" | "construct" | "wildcard_match";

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
  file: string;
  line: number;
  endLine: number;
  methods: { name: string; signature: string; line: number; maySuspend: boolean }[];
}

export interface DiagnosticItem {
  code: string;
  severity: "error" | "warning" | "note";
  file: string;
  line: number;
  col: number;
  message: string;
  hint?: string;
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

export interface OverlayTx {
  readonly label: string;
  patch(symbol: string, oldSnippet: string, newSnippet: string): OverlayTx;
  replace(symbol: string, fullDeclCode: string): OverlayTx;
  diff(): string;
  check(): TxCheckReport;
  commit(opts?: { runAffectedTests?: boolean }): CommitResult;
  rollback(): void;
}

export declare const k: {
  // 1. Progressive disclosure & session state (primitives 1-2)
  info(...targets: string[]): string;
  vars(): string[];
  clear(name?: string): void;

  // 2. Signature skeleton & 1-hop cross-package slice (primitives 3-4)
  readonly sym: {
    outline(scope?: string, opts?: { pubOnly?: boolean }): SymbolSummary[];
    slice(symbol: string, hops?: 1 | 2): SliceBundle;
  };

  // 3. MVS read/mutate/wildcard refs & Trait impl penetration (primitives 5-6)
  readonly hir: {
    refs(target: string, opts?: { access?: RefAccess[] }): RefEdge[];
    impls(traitOrType: string): ImplBinding[];
  };

  // 4. Stateful multi-symbol overlay transaction (primitives 7-10)
  readonly tx: {
    begin(label?: string): OverlayTx;
  };

  // 5. Workspace-wide semantic rename staged into OverlayTx (primitive 11)
  readonly refactor: {
    rename(tx: OverlayTx, target: string, newName: string): number;
  };

  // 6. HIR dependency-filtered inline test execution (primitive 12)
  readonly verify: {
    testAffected(symbols?: string[]): TestRunSummary;
  };
};
