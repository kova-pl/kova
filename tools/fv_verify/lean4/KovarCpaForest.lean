/-
  CPA-C2 (KOV-871): Region Forest Init -> Insert -> Outlives Query Precondition Closure
  Checked by real Lean 4.14.0 kernel with zero sorry and zero non-standard axioms.
-/

namespace KovarCpaForest

def ValidTopoForest (n : Nat) (parent : Nat → Int) : Prop :=
  ∀ i : Nat, i < n → (-1 : Int) ≤ parent i ∧ parent i < (i : Int)

def ValidQueryRegion (n : Nat) (r : Int) : Prop :=
  (-1 : Int) ≤ r ∧ r < (n : Int)

def emptyParent : Nat → Int := fun _ => -1

def pushNode (n : Nat) (parent : Nat → Int) (p : Int) : Nat → Int :=
  fun i => if i == n then p else parent i

theorem cpa_c2_empty_forest_valid : ValidTopoForest 0 emptyParent := by
  intro i hi
  omega

theorem cpa_c2_push_root_preserves_valid
    (n : Nat) (parent : Nat → Int)
    (hValid : ValidTopoForest n parent) :
    ValidTopoForest (n + 1) (pushNode n parent (-1)) := by
  intro i hi
  unfold pushNode
  by_cases hEq : i = n
  · subst hEq
    simp
    omega
  · have hLt : i < n := by omega
    have hBeq : (i == n) = false := beq_false_of_ne hEq
    simp [hBeq]
    exact hValid i hLt

theorem cpa_c2_push_child_preserves_valid
    (n : Nat) (parent : Nat → Int) (p : Nat)
    (hValid : ValidTopoForest n parent)
    (hp : p < n) :
    ValidTopoForest (n + 1) (pushNode n parent (p : Int)) := by
  intro i hi
  unfold pushNode
  by_cases hEq : i = n
  · subst hEq
    simp
    omega
  · have hLt : i < n := by omega
    have hBeq : (i == n) = false := beq_false_of_ne hEq
    simp [hBeq]
    exact hValid i hLt

theorem cpa_c2_step_strictly_decreases_nat_rank
    (n : Nat) (parent : Nat → Int) (cur : Nat)
    (hValid : ValidTopoForest n parent)
    (hCur : cur < n) :
    (parent cur + 1).toNat < cur + 1 := by
  have hBounds := hValid cur hCur
  omega

def outlivesFuel : Nat → (Nat → Int) → Int → Int → Bool
  | 0, _, _, _ => false
  | fuel + 1, parent, world, cur =>
      if world < 0 then true
      else if cur < 0 then false
      else if cur == world then true
      else outlivesFuel fuel parent world (parent cur.toNat)

theorem cpa_c2_outlives_reflexive_on_valid_region
    (n : Nat) (parent : Nat → Int) (r : Int)
    (hReg : ValidQueryRegion n r) :
    outlivesFuel (n + 1) parent r r = true := by
  unfold outlivesFuel
  by_cases hNeg : r < 0
  · simp [hNeg]
  · simp [hNeg]

theorem cpa_c2_init_push_query_end_to_end_closed :
    let f0 := emptyParent
    let f1 := pushNode 0 f0 (-1)
    let f2 := pushNode 1 f1 0
    ValidTopoForest 2 f2 ∧ outlivesFuel 3 f2 0 1 = true ∧ outlivesFuel 3 f2 1 0 = false := by
  refine ⟨?_, ?_, ?_⟩
  · apply cpa_c2_push_child_preserves_valid 1 _ 0
    · exact cpa_c2_push_root_preserves_valid 0 emptyParent cpa_c2_empty_forest_valid
    · omega
  · decide
  · decide

#print axioms cpa_c2_empty_forest_valid
#print axioms cpa_c2_push_root_preserves_valid
#print axioms cpa_c2_push_child_preserves_valid
#print axioms cpa_c2_step_strictly_decreases_nat_rank
#print axioms cpa_c2_outlives_reflexive_on_valid_region
#print axioms cpa_c2_init_push_query_end_to_end_closed

end KovarCpaForest
