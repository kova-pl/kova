-- FV2-01 (KOV-890): Mechanized Structured `while` Loop Induction Meta-Theorem & Concrete Kovar Loop Proofs
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarLoopInduction

/-- Fuel-indexed execution of a structured `while` loop `while cond s { s := step s }`. -/
def runWhile {State : Type} (cond : State → Bool) (step : State → State) : Nat → State → Option State
  | 0, s => if cond s then none else some s
  | fuel + 1, s =>
      if cond s then
        runWhile cond step fuel (step s)
      else
        some s

/-- General total-correctness induction theorem:
    Given an inductive invariant `inv`, non-negative `Int` variant `measure`,
    step preservation, strict variant decrease, and exit implication,
    `runWhile` with `fuel` exceeding `measure s` deterministically terminates in `some sf` satisfying `post sf`. -/
theorem while_total_correctness_by_measure
    {State : Type}
    (cond : State → Bool)
    (step : State → State)
    (inv : State → Prop)
    (post : State → Prop)
    (measure : State → Int)
    (h_preserve : ∀ s, inv s → cond s = true → inv (step s))
    (h_nonneg : ∀ s, inv s → cond s = true → 0 ≤ measure s)
    (h_dec : ∀ s, inv s → cond s = true → measure (step s) < measure s)
    (h_exit : ∀ s, inv s → cond s = false → post s) :
    ∀ (fuel : Nat) (s : State),
      inv s →
      (cond s = true → measure s < (fuel : Int)) →
      ∃ sf, runWhile cond step fuel s = some sf ∧ inv sf ∧ cond sf = false ∧ post sf := by
  intro fuel
  induction fuel with
  | zero =>
    intro s h_inv h_bound
    cases h_c : cond s with
    | false =>
      refine ⟨s, ?_, h_inv, h_c, h_exit s h_inv h_c⟩
      simp [runWhile, h_c]
    | true =>
      have h0 : 0 ≤ measure s := h_nonneg s h_inv h_c
      have hlt : measure s < (0 : Nat) := h_bound h_c
      omega
  | succ k ih =>
    intro s h_inv h_bound
    cases h_c : cond s with
    | false =>
      refine ⟨s, ?_, h_inv, h_c, h_exit s h_inv h_c⟩
      simp [runWhile, h_c]
    | true =>
      have h_inv_next : inv (step s) := h_preserve s h_inv h_c
      have h_step_lt : measure (step s) < measure s := h_dec s h_inv h_c
      have h_cur_lt : measure s < ((k + 1 : Nat) : Int) := h_bound h_c
      have h_next_bound : cond (step s) = true → measure (step s) < (k : Int) := by
        intro _
        omega
      obtain ⟨sf, h_run, h_inv_f, h_cf, h_post_f⟩ := ih (step s) h_inv_next h_next_bound
      refine ⟨sf, ?_, h_inv_f, h_cf, h_post_f⟩
      simp [runWhile, h_c, h_run]

/-- Concrete Kovar loop theorem 1: Bounded linear counter accumulation preserves bounds & terminates. -/
theorem bounded_counter_loop_inductive
    (n i acc : Int)
    (h_inv : 0 ≤ i ∧ i ≤ n ∧ acc = i * 2)
    (h_cond : i < n) :
    let i' := i + 1
    let acc' := acc + 2
    (0 ≤ i' ∧ i' ≤ n ∧ acc' = i' * 2) ∧ (0 ≤ n - i ∧ n - i' < n - i) := by
  omega

/-- Concrete Kovar loop theorem 2: Binary search `[lo, hi)` window midpoint strictly shrinks `hi - lo`. -/
theorem binary_search_window_decreases
    (lo hi mid : Int)
    (h_cond : lo < hi)
    (h_mid : mid = (lo + hi) / 2) :
    (0 ≤ hi - lo) ∧ ((hi - (mid + 1) < hi - lo) ∧ (mid - lo < hi - lo)) := by
  omega

#print axioms while_total_correctness_by_measure
#print axioms bounded_counter_loop_inductive
#print axioms binary_search_window_decreases

end KovarLoopInduction
