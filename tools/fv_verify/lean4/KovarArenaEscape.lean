-- FV2-08 (KOV-896): Mechanized Proofs for Local `Arena` Non-Escaping & Non-Suspending Stack Scalarization
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarArenaEscape

structure EscapeFacts where
  escapes_return : Bool
  escapes_heap_or_global : Bool
  escapes_unknown_call : Bool
  crosses_may_suspend : Bool
  bounded_static_bytes : Bool

def canScalarizeToStack (f : EscapeFacts) : Bool :=
  !f.escapes_return &&
  !f.escapes_heap_or_global &&
  !f.escapes_unknown_call &&
  !f.crosses_may_suspend &&
  f.bounded_static_bytes

/-- Abstract memory lifetime safety of replacing `keel_chunk_mgr_alloc` with a stack/SSA slot:
    safe iff no reference outlives the stack frame (`¬escapes_*`) and no stackless frame
    relocation/yield invalidates interior stack pointers (`¬crosses_may_suspend`), with bounded stack bytes. -/
def stackSlotObservationallySafe (f : EscapeFacts) : Prop :=
  f.escapes_return = false ∧
  f.escapes_heap_or_global = false ∧
  f.escapes_unknown_call = false ∧
  f.crosses_may_suspend = false ∧
  f.bounded_static_bytes = true

/-- Theorem 1: `canScalarizeToStack f = true` is both sound and exact for `stackSlotObservationallySafe f`. -/
theorem arena_scalarize_iff_safe (f : EscapeFacts) :
    canScalarizeToStack f = true ↔ stackSlotObservationallySafe f := by
  rcases f with ⟨er, eh, ec, cs, bs⟩
  cases er <;> cases eh <;> cases ec <;> cases cs <;> cases bs <;>
    simp [canScalarizeToStack, stackSlotObservationallySafe]

/-- Theorem 2: Crossing a `may_suspend` point strictly forbids stack scalarization
    (preventing stack-slot pointer invalidation across coroutine yield/resume). -/
theorem suspend_forbids_arena_scalarize (f : EscapeFacts)
    (h_susp : f.crosses_may_suspend = true) :
    canScalarizeToStack f = false := by
  unfold canScalarizeToStack
  simp [h_susp]

#print axioms arena_scalarize_iff_safe
#print axioms suspend_forbids_arena_scalarize

end KovarArenaEscape
