-- FV2-04 (KOV-893): Mechanized Proofs for Pure-Kovar `rt.coro` Safe Exit State Machine & O(1) Trampoline
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarRtCoro

inductive CoroPhase where
  | running
  | exitIntent
  | unwinding
  | quiescentChildren
  | reclaimable
  deriving DecidableEq

inductive TrampolineAction where
  | resumeNext
  | yieldToSched
  | parkWait
  | completeCoro
  deriving DecidableEq

structure CoroState where
  phase : CoroPhase
  cleanup_pending : Nat
  active_children : Nat
  frame_destroyed : Bool
  parent_write_restored : Bool
  host_stack_depth : Nat

def initCoroState (cleanups children : Nat) : CoroState :=
  { phase := .running
    cleanup_pending := cleanups
    active_children := children
    frame_destroyed := false
    parent_write_restored := false
    host_stack_depth := 1 }

inductive CoroStep : CoroState → CoroState → Prop where
  | reqCancel (s : CoroState) :
      s.phase = .running →
      CoroStep s { s with phase := .exitIntent }
  | beginUnwind (s : CoroState) :
      s.phase = .exitIntent →
      CoroStep s { s with phase := .unwinding }
  | stepCleanup (s : CoroState) (k : Nat) :
      s.phase = .unwinding →
      s.cleanup_pending = k + 1 →
      CoroStep s { s with cleanup_pending := k }
  | finishUnwind (s : CoroState) :
      s.phase = .unwinding →
      s.cleanup_pending = 0 →
      CoroStep s { s with phase := .quiescentChildren }
  | childQuiesce (s : CoroState) (c : Nat) :
      s.active_children = c + 1 →
      CoroStep s { s with active_children := c }
  | enterReclaimable (s : CoroState) :
      s.phase = .quiescentChildren →
      s.cleanup_pending = 0 →
      s.active_children = 0 →
      CoroStep s { s with phase := .reclaimable, parent_write_restored := true }
  | destroyFrame (s : CoroState) :
      s.phase = .reclaimable →
      CoroStep s { s with frame_destroyed := true }
  | trampolineDispatch (s : CoroState) (_act : TrampolineAction) :
      s.host_stack_depth = 1 →
      CoroStep s { s with host_stack_depth := 1 }

inductive CoroReachable : CoroState → Prop where
  | init (cleanups children : Nat) : CoroReachable (initCoroState cleanups children)
  | step {s s' : CoroState} : CoroReachable s → CoroStep s s' → CoroReachable s'

/-- Auxiliary inductive invariant strengthening all reachable `rt.coro` states. -/
theorem coro_reachable_invariants {s : CoroState} (h : CoroReachable s) :
    (s.phase = .quiescentChildren → s.cleanup_pending = 0) ∧
    (s.phase = .reclaimable → s.cleanup_pending = 0 ∧ s.active_children = 0) ∧
    (s.frame_destroyed = true → s.phase = .reclaimable) ∧
    (s.parent_write_restored = true → s.phase = .reclaimable) ∧
    s.host_stack_depth ≤ 1 := by
  induction h with
  | init cleanups children =>
    simp [initCoroState]
  | @step s0 _ _ hstep ih =>
    rcases ih with ⟨h_qc, h_rec, h_fd, h_pw, h_stk⟩
    cases hstep with
    | reqCancel h_run =>
      refine ⟨?_, ?_, ?_, ?_, h_stk⟩ <;> intro hp <;> simp_all
    | beginUnwind h_ei =>
      refine ⟨?_, ?_, ?_, ?_, h_stk⟩ <;> intro hp <;> simp_all
    | stepCleanup k h_unw h_cp =>
      refine ⟨?_, ?_, ?_, ?_, h_stk⟩ <;> intro hp <;> simp_all
    | finishUnwind h_unw h_cp0 =>
      refine ⟨?_, ?_, ?_, ?_, h_stk⟩ <;> intro hp <;> simp_all
    | childQuiesce c h_ac =>
      refine ⟨?_, ?_, ?_, ?_, h_stk⟩
      · intro hp; exact h_qc hp
      · intro hp
        have ⟨_, hac0⟩ := h_rec hp
        dsimp only at *
        omega
      · intro hfd; exact h_fd hfd
      · intro hpw; exact h_pw hpw
    | enterReclaimable h_pqc h_cp0 h_ac0 =>
      refine ⟨?_, ?_, ?_, ?_, h_stk⟩ <;> intro hp <;> simp_all
    | destroyFrame h_prec =>
      refine ⟨?_, ?_, ?_, ?_, h_stk⟩ <;> intro hp <;> simp_all
    | trampolineDispatch _ _ =>
      refine ⟨h_qc, h_rec, h_fd, h_pw, by simp⟩

/-- Theorem 1: Cancel never triggers frame UAF — `frame_destroyed` implies `reclaimable`,
    zero pending cleanups, and zero active child coroutines. -/
theorem coro_cancel_never_uaf_frame {s : CoroState}
    (h_reach : CoroReachable s) (h_destroyed : s.frame_destroyed = true) :
    s.phase = .reclaimable ∧ s.cleanup_pending = 0 ∧ s.active_children = 0 := by
  have ⟨_, h_rec, h_fd, _, _⟩ := coro_reachable_invariants h_reach
  have hp : s.phase = .reclaimable := h_fd h_destroyed
  exact ⟨hp, (h_rec hp).1, (h_rec hp).2⟩

/-- Theorem 2: Parent island exclusive write permission is never restored until child coroutine
    reaches `reclaimable` with all cleanups and sub-children drained. -/
theorem parent_island_write_locked_until_child_reclaimable {s : CoroState}
    (h_reach : CoroReachable s) (h_restored : s.parent_write_restored = true) :
    s.phase = .reclaimable ∧ s.cleanup_pending = 0 ∧ s.active_children = 0 := by
  have ⟨_, h_rec, _, h_pw, _⟩ := coro_reachable_invariants h_reach
  have hp : s.phase = .reclaimable := h_pw h_restored
  exact ⟨hp, (h_rec hp).1, (h_rec hp).2⟩

/-- Theorem 3: 4-path O(1) trampoline keeps native host call stack depth bounded by `1`. -/
theorem trampoline_bounded_host_stack {s : CoroState} (h_reach : CoroReachable s) :
    s.host_stack_depth ≤ 1 :=
  (coro_reachable_invariants h_reach).2.2.2.2

#print axioms coro_cancel_never_uaf_frame
#print axioms parent_island_write_locked_until_child_reclaimable
#print axioms trampoline_bounded_host_stack

end KovarRtCoro
