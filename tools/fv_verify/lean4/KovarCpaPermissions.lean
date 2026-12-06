/-
  CPA-C1 (KOV-870): Permission Exactness, Per-Case Adaptation & Non-Total-Order Proof
  Checked by real Lean 4.14.0 kernel with zero sorry and zero non-standard axioms.
-/

namespace KovarCpaPermissions

inductive RefMode : Type where
  | none | mut | frozen | any | tempRo
  deriving DecidableEq, Repr

def implRefSubtype (actual expected : RefMode) : Bool :=
  (actual == expected) ||
    ((expected == RefMode.any) &&
      ((actual == RefMode.mut) || (actual == RefMode.frozen) || (actual == RefMode.tempRo)))

inductive SpecAllowed : RefMode → RefMode → Prop where
  | refl (m : RefMode) : SpecAllowed m m
  | mutAny : SpecAllowed RefMode.mut RefMode.any
  | frozenAny : SpecAllowed RefMode.frozen RefMode.any
  | tempRoAny : SpecAllowed RefMode.tempRo RefMode.any

theorem cpa_c1_subtype_biconditional (a e : RefMode) :
    implRefSubtype a e = true ↔ SpecAllowed a e := by
  cases a <;> cases e <;> constructor <;> intro h
  all_goals
    first
    | exact SpecAllowed.refl _
    | exact SpecAllowed.mutAny
    | exact SpecAllowed.frozenAny
    | exact SpecAllowed.tempRoAny
    | rfl
    | cases h

theorem cpa_c1_no_escalation_to_mut (a : RefMode) :
    implRefSubtype a RefMode.mut = true → a = RefMode.mut := by
  cases a <;> intro h <;> first | rfl | cases h

def implAdaptRef (receiver field : RefMode) : RefMode :=
  if field != RefMode.none then
    if receiver == RefMode.tempRo then RefMode.tempRo
    else if receiver == RefMode.any then RefMode.any
    else if receiver == RefMode.frozen && field == RefMode.mut then RefMode.frozen
    else field
  else field

def specAdaptRefCases (receiver field : RefMode) : RefMode :=
  match field with
  | RefMode.none => RefMode.none
  | _ =>
    match receiver with
    | RefMode.tempRo => RefMode.tempRo
    | RefMode.any => RefMode.any
    | RefMode.frozen => if field == RefMode.mut then RefMode.frozen else field
    | _ => field

theorem cpa_c1_adapt_ref_exact_spec (r f : RefMode) :
    implAdaptRef r f = specAdaptRefCases r f := by
  cases r <;> cases f <;> rfl

theorem cpa_c1_adapt_ref_never_invents_mut (r f : RefMode) (hf : f ≠ RefMode.mut) :
    implAdaptRef r f ≠ RefMode.mut := by
  cases r <;> cases f <;> simp [implAdaptRef] at hf ⊢

theorem cpa_c1_ref_modes_not_linearly_ordered :
    ¬ ∃ (rank : RefMode → Int), ∀ a e : RefMode, (SpecAllowed a e ↔ rank a ≤ rank e) := by
  intro ⟨rank, h⟩
  have h2 : ¬ SpecAllowed RefMode.none RefMode.any := by intro hc; cases hc
  have h3 : ¬ SpecAllowed RefMode.any RefMode.none := by intro hc; cases hc
  have r2 : ¬ (rank RefMode.none ≤ rank RefMode.any) := fun le => h2 ((h _ _).mpr le)
  have r3 : ¬ (rank RefMode.any ≤ rank RefMode.none) := fun le => h3 ((h _ _).mpr le)
  omega

#print axioms cpa_c1_subtype_biconditional
#print axioms cpa_c1_no_escalation_to_mut
#print axioms cpa_c1_adapt_ref_exact_spec
#print axioms cpa_c1_adapt_ref_never_invents_mut
#print axioms cpa_c1_ref_modes_not_linearly_ordered

end KovarCpaPermissions
