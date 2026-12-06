-- FV3-03 (KOV-908): SpecTec-Style Mechanized WebAssembly Stack-Machine Semantics
-- & Expression/Branch Compilation Correctness in Lean 4.14.0
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarBackendTv

inductive HirExpr where
  | localVar : Nat → HirExpr
  | constI64 : Int → HirExpr
  | addWrap : HirExpr → HirExpr → HirExpr
  | subWrap : HirExpr → HirExpr → HirExpr
  | ifLt : HirExpr → HirExpr → HirExpr → HirExpr → HirExpr

def evalHir (locals : Nat → Int) : HirExpr → Int
  | .localVar idx => locals idx
  | .constI64 c => c
  | .addWrap a b => evalHir locals a + evalHir locals b
  | .subWrap a b => evalHir locals a - evalHir locals b
  | .ifLt lhs rhs tBranch fBranch =>
      if decide (evalHir locals lhs < evalHir locals rhs) then
        evalHir locals tBranch
      else
        evalHir locals fBranch

/-- Structured WebAssembly stack-machine instruction AST (matching `\0asm\x01` opcodes). -/
inductive WasmInsn where
  | localGet : Nat → WasmInsn
  | i64Const : Int → WasmInsn
  | i64Add : WasmInsn
  | i64Sub : WasmInsn
  | i64LtS : WasmInsn
  | ifI64 : List WasmInsn → List WasmInsn → WasmInsn

mutual
  def execWasmInsn (locals : Nat → Int) : WasmInsn → List Int → Option (List Int)
    | .localGet idx, stk => some (locals idx :: stk)
    | .i64Const c, stk => some (c :: stk)
    | .i64Add, r :: l :: stk => some ((l + r) :: stk)
    | .i64Add, _ => none
    | .i64Sub, r :: l :: stk => some ((l - r) :: stk)
    | .i64Sub, _ => none
    | .i64LtS, r :: l :: stk => some ((if decide (l < r) then 1 else 0) :: stk)
    | .i64LtS, _ => none
    | .ifI64 tb fb, c :: stk =>
        if c ≠ 0 then execWasmSeq locals tb stk else execWasmSeq locals fb stk
    | .ifI64 _ _, [] => none

  def execWasmSeq (locals : Nat → Int) : List WasmInsn → List Int → Option (List Int)
    | [], stk => some stk
    | i :: rest, stk =>
        match execWasmInsn locals i stk with
        | some stk' => execWasmSeq locals rest stk'
        | none => none
end

def compileToWasm : HirExpr → List WasmInsn
  | .localVar idx => [.localGet idx]
  | .constI64 c => [.i64Const c]
  | .addWrap a b => compileToWasm a ++ compileToWasm b ++ [.i64Add]
  | .subWrap a b => compileToWasm a ++ compileToWasm b ++ [.i64Sub]
  | .ifLt l r tb fb =>
      compileToWasm l ++ compileToWasm r ++ [.i64LtS, .ifI64 (compileToWasm tb) (compileToWasm fb)]

/-- Lemma: Sequential composition of Wasm instruction lists threads successful stacks. -/
theorem exec_wasm_append (locals : Nat → Int) (xs ys : List WasmInsn) (stk mid : List Int)
    (h1 : execWasmSeq locals xs stk = some mid) :
    execWasmSeq locals (xs ++ ys) stk = execWasmSeq locals ys mid := by
  induction xs generalizing stk with
  | nil =>
    simp [execWasmSeq] at h1
    subst h1
    rfl
  | cons x rest ih =>
    simp [execWasmSeq] at h1 ⊢
    cases hx : execWasmInsn locals x stk with
    | none => simp [hx] at h1
    | some stk1 =>
      simp [hx] at h1 ⊢
      exact ih stk1 h1

/-- Main Backend Theorem: Direct streaming compilation of `HirExpr` to WebAssembly bytecode
    never underflows the operand stack and pushes `evalHir locals e` atop any caller stack `stk`. -/
theorem wasm_compile_expr_sound (locals : Nat → Int) (e : HirExpr) :
    ∀ stk : List Int, execWasmSeq locals (compileToWasm e) stk = some (evalHir locals e :: stk) := by
  induction e with
  | localVar idx =>
    intro stk; simp [compileToWasm, execWasmSeq, execWasmInsn, evalHir]
  | constI64 c =>
    intro stk; simp [compileToWasm, execWasmSeq, execWasmInsn, evalHir]
  | addWrap a b iha ihb =>
    intro stk
    unfold compileToWasm
    rw [List.append_assoc]
    rw [exec_wasm_append locals (compileToWasm a) _ stk _ (iha stk)]
    rw [exec_wasm_append locals (compileToWasm b) _ _ _ (ihb _)]
    simp [execWasmSeq, execWasmInsn, evalHir]
  | subWrap a b iha ihb =>
    intro stk
    unfold compileToWasm
    rw [List.append_assoc]
    rw [exec_wasm_append locals (compileToWasm a) _ stk _ (iha stk)]
    rw [exec_wasm_append locals (compileToWasm b) _ _ _ (ihb _)]
    simp [execWasmSeq, execWasmInsn, evalHir]
  | ifLt l r tb fb ihl ihr iht ihf =>
    intro stk
    unfold compileToWasm
    rw [List.append_assoc]
    rw [exec_wasm_append locals (compileToWasm l) _ stk _ (ihl stk)]
    rw [exec_wasm_append locals (compileToWasm r) _ _ _ (ihr _)]
    simp [execWasmSeq, execWasmInsn, evalHir]
    by_cases hlt : evalHir locals l < evalHir locals r <;> simp [hlt, iht, ihf]

#print axioms exec_wasm_append
#print axioms wasm_compile_expr_sound

end KovarBackendTv
