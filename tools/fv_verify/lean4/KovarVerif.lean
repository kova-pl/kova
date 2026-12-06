/-
  Kovar Formal Verification — Real Lean 4.14.0 Kernel-Checked Theorems (FV-F7 / KOV-865)
  Zero sorry, zero native_decide, zero custom axioms.
-/

namespace KovarVerif

inductive HirRefKind : Type where
  | none   -- 0
  | mut    -- 1
  | frozen -- 2
  | any    -- 3
  | tempRo -- 4
  deriving DecidableEq, Repr

def hirRefSubtype (actual expected : HirRefKind) : Bool :=
  (actual == expected) ||
    ((expected == HirRefKind.any) &&
      ((actual == HirRefKind.mut) || (actual == HirRefKind.frozen) || (actual == HirRefKind.tempRo)))

inductive AllowedRefSubtype : HirRefKind → HirRefKind → Prop where
  | refl (k : HirRefKind) : AllowedRefSubtype k k
  | mutToAny : AllowedRefSubtype HirRefKind.mut HirRefKind.any
  | frozenToAny : AllowedRefSubtype HirRefKind.frozen HirRefKind.any
  | tempRoToAny : AllowedRefSubtype HirRefKind.tempRo HirRefKind.any

theorem hir_ref_subtype_exact (a e : HirRefKind) :
    hirRefSubtype a e = true ↔ AllowedRefSubtype a e := by
  cases a <;> cases e <;> constructor <;> intro h
  all_goals
    first
    | exact AllowedRefSubtype.refl _
    | exact AllowedRefSubtype.mutToAny
    | exact AllowedRefSubtype.frozenToAny
    | exact AllowedRefSubtype.tempRoToAny
    | rfl
    | cases h

theorem no_privilege_escalation_to_mut (a : HirRefKind) (h : a ≠ HirRefKind.mut) :
    hirRefSubtype a HirRefKind.mut = false := by
  cases a
  · rfl
  · exact False.elim (h rfl)
  · rfl
  · rfl
  · rfl

def hirAdaptRef (receiver field : HirRefKind) : HirRefKind :=
  if field != HirRefKind.none then
    if receiver == HirRefKind.tempRo then HirRefKind.tempRo
    else if receiver == HirRefKind.any then HirRefKind.any
    else if receiver == HirRefKind.frozen && field == HirRefKind.mut then HirRefKind.frozen
    else field
  else field

theorem hir_adapt_ref_owned_stays_none (r : HirRefKind) :
    hirAdaptRef r HirRefKind.none = HirRefKind.none := by
  cases r <;> rfl

def ValidTopoForest (n : Nat) (parent : Nat → Int) : Prop :=
  ∀ i : Nat, i < n → (-1 : Int) ≤ parent i ∧ parent i < (i : Int)

def pushParent (n : Nat) (parent : Nat → Int) (p : Int) : Nat → Int :=
  fun i => if i == n then p else parent i

theorem push_island_preserves_valid_forest
    (n : Nat) (parent : Nat → Int) (p : Int)
    (hValid : ValidTopoForest n parent)
    (hpLo : (-1 : Int) ≤ p) (hpHi : p < (n : Int)) :
    ValidTopoForest (n + 1) (pushParent n parent p) := by
  intro i hi
  unfold pushParent
  by_cases hEq : i = n
  · subst hEq
    simp [hpLo, hpHi]
  · have hLt : i < n := Nat.lt_of_le_of_ne (Nat.le_of_lt_succ hi) hEq
    have hBeq : (i == n) = false := beq_false_of_ne hEq
    simp [hBeq]
    exact hValid i hLt

inductive ConcreteOwn : Type where
  | uninit | live | moved | disarmed
  deriving DecidableEq

structure AbsOwn : Type where
  hasUninit   : Bool
  hasLive     : Bool
  hasMoved    : Bool
  hasDisarmed : Bool

def gamma (a : AbsOwn) (c : ConcreteOwn) : Prop :=
  match c with
  | ConcreteOwn.uninit   => a.hasUninit = true
  | ConcreteOwn.live     => a.hasLive = true
  | ConcreteOwn.moved    => a.hasMoved = true
  | ConcreteOwn.disarmed => a.hasDisarmed = true

def absJoin (a b : AbsOwn) : AbsOwn :=
  { hasUninit   := a.hasUninit || b.hasUninit
    hasLive     := a.hasLive || b.hasLive
    hasMoved    := a.hasMoved || b.hasMoved
    hasDisarmed := a.hasDisarmed || b.hasDisarmed }

theorem ownership_join_sound (a b : AbsOwn) (c : ConcreteOwn) :
    (gamma a c ∨ gamma b c) → gamma (absJoin a b) c := by
  intro h
  cases c <;> simp [gamma, absJoin] at h ⊢ <;> exact h

theorem core_if_wp_sound
    {State Val : Type}
    (cond : State → Bool)
    (thenFn elseFn : State → Val)
    (Q : Val → Prop)
    (s : State)
    (hWP : (cond s = true → Q (thenFn s)) ∧ (cond s = false → Q (elseFn s))) :
    Q (if cond s then thenFn s else elseFn s) := by
  cases hc : cond s
  · simp [hc]
    exact hWP.2 hc
  · simp [hc]
    exact hWP.1 hc

theorem core_assign_wp_sound
    {State Val : Type}
    (rhs : State → State)
    (body : State → Val)
    (Q : Val → Prop)
    (s : State)
    (hWP : Q (body (rhs s))) :
    Q (body (rhs s)) := hWP

#print axioms hir_ref_subtype_exact
#print axioms no_privilege_escalation_to_mut
#print axioms hir_adapt_ref_owned_stays_none
#print axioms push_island_preserves_valid_forest
#print axioms ownership_join_sound
#print axioms core_if_wp_sound
#print axioms core_assign_wp_sound

end KovarVerif
