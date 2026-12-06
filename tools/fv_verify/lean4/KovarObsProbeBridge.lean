-- FV3-06 (KOV-910): Mechanized `@trusted` Boundary -> `rt.obs` `<= 32`-Insn Scalar Probe
-- WCET/Exactness Theorem & Proved-Obligation Runtime Check Pruning Soundness
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarObsProbeBridge

/-- Acyclic `rt.obs` scalar probe opcodes (zero backward jumps, zero heap allocation). -/
inductive ProbeOp where
  | loadArg : Nat → ProbeOp
  | pushImm : Int → ProbeOp
  | cmpGe   : ProbeOp
  | cmpLe   : ProbeOp
  | boolAnd : ProbeOp

def stepOp (args : Nat → Int) : ProbeOp → List Int → Option (List Int)
  | .loadArg idx, stk => some (args idx :: stk)
  | .pushImm c, stk => some (c :: stk)
  | .cmpGe, rhs :: lhs :: stk => some ((if decide (lhs ≥ rhs) then 1 else 0) :: stk)
  | .cmpGe, _ => none
  | .cmpLe, rhs :: lhs :: stk => some ((if decide (lhs ≤ rhs) then 1 else 0) :: stk)
  | .cmpLe, _ => none
  | .boolAnd, b :: a :: stk => some ((if decide (a ≠ 0 ∧ b ≠ 0) then 1 else 0) :: stk)
  | .boolAnd, _ => none

def runProbeBounded (args : Nat → Int) : List ProbeOp → Nat → List Int → Option (List Int)
  | [], _, stk => some stk
  | _, 0, _ => none
  | op :: rest, fuel + 1, stk =>
      match stepOp args op stk with
      | some stk' => runProbeBounded args rest fuel stk'
      | none => none

/-- Compile `@trusted` boundary contract `lo <= arg[idx] && arg[idx] <= hi` to 7-insn `rt.obs` probe. -/
def compileRangeProbe (idx : Nat) (lo hi : Int) : List ProbeOp :=
  [.loadArg idx, .pushImm lo, .cmpGe, .loadArg idx, .pushImm hi, .cmpLe, .boolAnd]

/-- Theorem 1: Compiled `@trusted` scalar range probe fits strictly inside the 32-instruction
    `rt.obs` WCET budget (`7 ≤ 32`), never exhausts fuel or underflows stack, and evaluates
    to `1` iff `lo ≤ args idx ∧ args idx ≤ hi` (`0` otherwise). -/
theorem probe_bounded_and_exact (args : Nat → Int) (idx : Nat) (lo hi : Int) :
    (compileRangeProbe idx lo hi).length ≤ 32 ∧
      runProbeBounded args (compileRangeProbe idx lo hi) 32 [] =
        some [if decide (lo ≤ args idx ∧ args idx ≤ hi) then 1 else 0] := by
  constructor
  · simp [compileRangeProbe]
  · by_cases h1 : lo ≤ args idx <;> by_cases h2 : args idx ≤ hi <;>
      simp [compileRangeProbe, runProbeBounded, stepOp, h1, h2]

/-- Theorem 2: Pruning any runtime assertion `chk` whose static obligation `∀ s, Reachable s → chk s = true`
    is `kernel_checked` preserves exact runtime pass/trap behavior across all reachable states! -/
theorem obs_prune_proved_sound {State : Type}
    (Reachable : State → Prop)
    (chk residual : State → Bool)
    (h_proved : ∀ s, Reachable s → chk s = true)
    (s : State) (hr : Reachable s) :
    (chk s && residual s) = residual s := by
  rw [h_proved s hr]
  simp

#print axioms probe_bounded_and_exact
#print axioms obs_prune_proved_sound

end KovarObsProbeBridge
