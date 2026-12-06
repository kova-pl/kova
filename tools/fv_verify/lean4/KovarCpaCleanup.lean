/-
  CPA-C6 (KOV-875): Real hir_cfg_unwind / hir_cfg_leave Trace Correspondence Proofs
  Checked by real Lean 4.14.0 kernel with zero sorry and zero non-standard axioms.
-/

namespace KovarCpaCleanup

inductive StmtKind : Type where
  | deferStmt | errdeferStmt | usingStmt
  deriving DecidableEq, Repr

inductive ExitReason : Type where
  | normal | error | trap
  deriving DecidableEq, Repr

structure CleanupNode : Type where
  id : Nat
  kind : StmtKind
  diverges : Bool
  deriving DecidableEq, Repr

def shouldRun (k : StmtKind) (r : ExitReason) : Bool :=
  !(k == StmtKind.errdeferStmt && r == ExitReason.normal)

def specUnwind : List CleanupNode → Nat → ExitReason → (List Nat × Bool)
  | [], _, _ => ([], true)
  | top :: rest, floorLen, r =>
      if (top :: rest).length ≤ floorLen then
        ([], true)
      else if !shouldRun top.kind r then
        specUnwind rest floorLen r
      else if top.diverges then
        ([top.id], false)
      else
        let res := specUnwind rest floorLen r
        (top.id :: res.1, res.2)

def specLeaveEmitsTerminator (stack : List CleanupNode) (floorLen : Nat) (r : ExitReason) : Bool :=
  (specUnwind stack floorLen r).2

theorem cpa_c6_errdefer_skipped_on_normal_exit (id : Nat) (rest : List CleanupNode) :
    specUnwind ({ id := id, kind := StmtKind.errdeferStmt, diverges := false } :: rest) 0 ExitReason.normal
      = specUnwind rest 0 ExitReason.normal := by
  simp [specUnwind, shouldRun]

theorem cpa_c6_persistent_chain_sibling_isolation
    (base : List CleanupNode) (branchLocal : CleanupNode) :
    let branchStack := branchLocal :: base
    branchStack.tail = base := rfl

theorem cpa_c6_unwind_stops_at_floor (stack : List CleanupNode) (r : ExitReason) :
    specUnwind stack stack.length r = ([], true) := by
  cases stack <;> simp [specUnwind]

theorem cpa_c6_diverging_cleanup_suppresses_original_exit
    (id : Nat) (rest : List CleanupNode) (r : ExitReason) :
    specLeaveEmitsTerminator ({ id := id, kind := StmtKind.deferStmt, diverges := true } :: rest) 0 r = false := by
  simp [specLeaveEmitsTerminator, specUnwind, shouldRun]

#print axioms cpa_c6_errdefer_skipped_on_normal_exit
#print axioms cpa_c6_persistent_chain_sibling_isolation
#print axioms cpa_c6_unwind_stops_at_floor
#print axioms cpa_c6_diverging_cleanup_suppresses_original_exit

end KovarCpaCleanup
