-- FV3-01 (KOV-906): Mechanized Soundness of Houdini/CEGIS Conjunctive Invariant Synthesis
-- and Anti-Reward-Hacking Specification Freeze
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarInvSynth

/-- Conjunction of all synthesized candidate predicates over loop state `S`. -/
def allHold {S : Type} (preds : List (S → Prop)) (s : S) : Prop :=
  ∀ p ∈ preds, p s

/-- Theorem 1: Houdini / CEGIS conjunctive fixed-point soundness.
    If every retained candidate predicate `p ∈ invs` holds at `s0` and is preserved by `step`
    whenever `allHold invs s ∧ cond s = true`, then `allHold invs` is a valid inductive loop invariant. -/
theorem houdini_conj_inductive
    {S : Type}
    (invs : List (S → Prop))
    (cond : S → Bool)
    (step : S → S)
    (s0 : S)
    (h_init : ∀ p ∈ invs, p s0)
    (h_pres : ∀ p ∈ invs, ∀ s, allHold invs s → cond s = true → p (step s)) :
    allHold invs s0 ∧ (∀ s, allHold invs s → cond s = true → allHold invs (step s)) := by
  refine ⟨h_init, ?_⟩
  intro s h_all h_c p hp
  exact h_pres p hp s h_all h_c

/-- Frozen specification contract wrapper ensuring candidate synthesis cannot weaken postconditions
    or strengthen preconditions (Anti-Reward-Hacking Theorem). -/
structure SpecContract (In Out : Type) where
  req : In → Prop
  ens : In → Out → Prop

theorem anti_reward_hacking_sound
    {In Out : Type}
    (frozen cand : SpecContract In Out)
    (impl : In → Out)
    (h_req_eq : frozen.req = cand.req)
    (h_ens_eq : frozen.ens = cand.ens)
    (h_cand_proved : ∀ x, cand.req x → cand.ens x (impl x)) :
    ∀ x, frozen.req x → frozen.ens x (impl x) := by
  intro x hx
  rw [h_req_eq] at hx
  rw [h_ens_eq]
  exact h_cand_proved x hx

#print axioms houdini_conj_inductive
#print axioms anti_reward_hacking_sound

end KovarInvSynth
