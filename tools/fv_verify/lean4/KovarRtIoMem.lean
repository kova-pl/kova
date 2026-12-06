-- FV2-06 (KOV-895): Mechanized Proofs for Pure-Kovar `rt.io` Cancelled Orphan DMA/IOCP Buffer Quiescence
-- and `rt.mem` `FrozenVersionSlot` / `FrozenLease` Reference-Counted Reclamation Safety
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarRtIoMem

inductive IoOpPhase where
  | submitted
  | orphanedCanceling
  | orphanQuiesced
  | reclaimed
  deriving DecidableEq

structure IoOrphanState where
  phase : IoOpPhase
  task_canceled : Bool
  kernel_in_flight : Bool
  buffer_freed : Bool

def initIoState : IoOrphanState :=
  { phase := .submitted, task_canceled := false, kernel_in_flight := true, buffer_freed := false }

inductive IoStep : IoOrphanState → IoOrphanState → Prop where
  | normalComplete (s : IoOrphanState) :
      s.phase = .submitted →
      s.kernel_in_flight = true →
      IoStep s { s with phase := .orphanQuiesced, kernel_in_flight := false }
  | requestCancelOrTimeout (s : IoOrphanState) :
      s.phase = .submitted →
      IoStep s { s with phase := .orphanedCanceling, task_canceled := true }
  | orphanCqeDrain (s : IoOrphanState) :
      s.phase = .orphanedCanceling →
      s.kernel_in_flight = true →
      IoStep s { s with phase := .orphanQuiesced, kernel_in_flight := false }
  | reclaimQuiescedRegion (s : IoOrphanState) :
      s.phase = .orphanQuiesced →
      s.kernel_in_flight = false →
      IoStep s { s with phase := .reclaimed, buffer_freed := true }

inductive IoReachable : IoOrphanState → Prop where
  | init : IoReachable initIoState
  | step {s s' : IoOrphanState} : IoReachable s → IoStep s s' → IoReachable s'

theorem io_reachable_invariants {s : IoOrphanState} (h : IoReachable s) :
    (s.phase = .orphanQuiesced → s.kernel_in_flight = false) ∧
    (s.phase = .reclaimed → s.kernel_in_flight = false) ∧
    (s.buffer_freed = true → s.phase = .reclaimed) := by
  induction h with
  | init =>
    simp [initIoState]
  | step _ hstep ih =>
    rcases ih with ⟨h_oq, h_rec, h_bf⟩
    cases hstep with
    | normalComplete hp _ =>
      refine ⟨?_, ?_, ?_⟩ <;> intro h <;> simp_all
    | requestCancelOrTimeout hp =>
      refine ⟨?_, ?_, ?_⟩ <;> intro h <;> simp_all
    | orphanCqeDrain hp _ =>
      refine ⟨?_, ?_, ?_⟩ <;> intro h <;> simp_all
    | reclaimQuiescedRegion _ hk =>
      refine ⟨?_, ?_, ?_⟩ <;> intro h <;> simp_all

theorem io_orphan_buf_safe_until_cqe {s : IoOrphanState}
    (h_reach : IoReachable s) (h_freed : s.buffer_freed = true) :
    s.kernel_in_flight = false ∧ s.phase = .reclaimed := by
  have ⟨_, h_rec, h_bf⟩ := io_reachable_invariants h_reach
  have hp : s.phase = .reclaimed := h_bf h_freed
  exact ⟨h_rec hp, hp⟩

theorem io_token_rejects_stale_cqe
    (slot_idx cqe_idx cqe_epoch cur_epoch next_epoch : Nat)
    (h_stale : cqe_epoch ≤ cur_epoch)
    (h_recycle : next_epoch = cur_epoch + 1) :
    ¬ (slot_idx = cqe_idx ∧ next_epoch = cqe_epoch) := by
  omega

structure FrozenSlotState where
  retired : Bool
  active_leases : Nat
  island_freed : Bool

def initFrozenSlot : FrozenSlotState :=
  { retired := false, active_leases := 0, island_freed := false }

inductive FrozenSlotStep : FrozenSlotState → FrozenSlotState → Prop where
  | acquireLease (s : FrozenSlotState) :
      s.retired = false →
      s.island_freed = false →
      FrozenSlotStep s { s with active_leases := s.active_leases + 1 }
  | releaseLease (s : FrozenSlotState) (k : Nat) :
      s.active_leases = k + 1 →
      FrozenSlotStep s { s with active_leases := k }
  | publishNewVersionRetireOld (s : FrozenSlotState) :
      s.retired = false →
      FrozenSlotStep s { s with retired := true }
  | reclaimRetiredIsland (s : FrozenSlotState) :
      s.retired = true →
      s.active_leases = 0 →
      FrozenSlotStep s { s with island_freed := true }

inductive FrozenSlotReachable : FrozenSlotState → Prop where
  | init : FrozenSlotReachable initFrozenSlot
  | step {s s' : FrozenSlotState} : FrozenSlotReachable s → FrozenSlotStep s s' → FrozenSlotReachable s'

theorem frozen_slot_lease_safe {s : FrozenSlotState}
    (h_reach : FrozenSlotReachable s) :
    s.island_freed = true → s.retired = true ∧ s.active_leases = 0 := by
  induction h_reach with
  | init =>
    simp [initFrozenSlot]
  | step _ hstep ih =>
    cases hstep with
    | acquireLease hret hnf =>
      intro hf; simp [hnf] at hf
    | releaseLease k hleases =>
      intro hf
      have ⟨hr, hl0⟩ := ih hf
      dsimp only at *
      omega
    | publishNewVersionRetireOld hret =>
      intro hf
      have ⟨hr, _⟩ := ih hf
      dsimp only at *
      rw [hret] at hr
      contradiction
    | reclaimRetiredIsland hret hl0 =>
      intro _
      exact ⟨hret, hl0⟩

#print axioms io_orphan_buf_safe_until_cqe
#print axioms io_token_rejects_stale_cqe
#print axioms frozen_slot_lease_safe

end KovarRtIoMem
