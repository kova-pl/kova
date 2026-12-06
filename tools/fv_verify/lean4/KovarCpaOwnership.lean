/-
  CPA-C3 (KOV-872): Ownership Abstract Domain Transfer, Join & Allow Soundness
  Checked by real Lean 4.14.0 kernel with zero sorry and zero non-standard axioms.
-/

namespace KovarCpaOwnership

inductive ConcreteOwn : Type where
  | uninit | live | moved | disarmed
  deriving DecidableEq, Repr

inductive OwnOp : Type where
  | init | read | move | disarm | cleanup | unknown (target : ConcreteOwn)
  deriving DecidableEq, Repr

structure AbsOwn : Type where
  u : Bool
  l : Bool
  m : Bool
  d : Bool
  deriving DecidableEq, Repr

def gamma (a : AbsOwn) (c : ConcreteOwn) : Prop :=
  match c with
  | ConcreteOwn.uninit   => a.u = true
  | ConcreteOwn.live     => a.l = true
  | ConcreteOwn.moved    => a.m = true
  | ConcreteOwn.disarmed => a.d = true

def concreteStep (op : OwnOp) (c : ConcreteOwn) : ConcreteOwn :=
  match op with
  | OwnOp.init => ConcreteOwn.live
  | OwnOp.read => c
  | OwnOp.move => match c with | ConcreteOwn.live => ConcreteOwn.moved | other => other
  | OwnOp.disarm => match c with | ConcreteOwn.live => ConcreteOwn.disarmed | other => other
  | OwnOp.cleanup => match c with | ConcreteOwn.live => ConcreteOwn.disarmed | other => other
  | OwnOp.unknown target => target

def absTop : AbsOwn := { u := true, l := true, m := true, d := true }

def absJoin (a b : AbsOwn) : AbsOwn :=
  { u := a.u || b.u, l := a.l || b.l, m := a.m || b.m, d := a.d || b.d }

def absTransfer (op : OwnOp) (a : AbsOwn) : AbsOwn :=
  if !a.u && !a.l && !a.m && !a.d then
    a
  else
    match op with
    | OwnOp.init => { u := false, l := true, m := false, d := false }
    | OwnOp.read => a
    | OwnOp.move => { u := a.u, l := false, m := a.m || a.l, d := a.d }
    | OwnOp.disarm => { u := a.u, l := false, m := a.m, d := a.d || a.l }
    | OwnOp.cleanup => { u := a.u, l := false, m := a.m, d := a.d || a.l }
    | OwnOp.unknown _ => absTop

def allowUse (a : AbsOwn) : Bool :=
  (!a.u) && a.l && (!a.m) && (!a.d)

theorem cpa_c3_transfer_sound (op : OwnOp) (a : AbsOwn) (c : ConcreteOwn)
    (hc : gamma a c) :
    gamma (absTransfer op a) (concreteStep op c) := by
  rcases a with ⟨u, l, m, d⟩
  rcases op with _ | _ | _ | _ | _ | target
  all_goals
    cases u <;> cases l <;> cases m <;> cases d <;> cases c <;> try cases target
    all_goals simp_all [gamma, concreteStep, absTransfer, absTop]

theorem cpa_c3_join_sound (a b : AbsOwn) (c : ConcreteOwn)
    (h : gamma a c ∨ gamma b c) :
    gamma (absJoin a b) c := by
  cases c <;> simp [gamma, absJoin] at h ⊢ <;> exact h

theorem cpa_c3_allow_use_sound (a : AbsOwn) (c : ConcreteOwn)
    (hAllow : allowUse a = true) (hc : gamma a c) :
    c = ConcreteOwn.live := by
  rcases a with ⟨u, l, m, d⟩
  cases u <;> cases l <;> cases m <;> cases d <;> cases c <;> simp_all [allowUse, gamma]

theorem cpa_c3_may_live_moved_rejected :
    allowUse { u := false, l := true, m := true, d := false } = false := rfl

#print axioms cpa_c3_transfer_sound
#print axioms cpa_c3_join_sound
#print axioms cpa_c3_allow_use_sound
#print axioms cpa_c3_may_live_moved_rejected

end KovarCpaOwnership
