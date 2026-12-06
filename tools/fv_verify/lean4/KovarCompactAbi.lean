-- FV2-07 (KOV-897): Mechanized Refinement Proofs for Kovar High-Risk Compact ABIs
-- 1. 24-byte German `String` (byte-23 inline/heap tag & `len ≤ 23` boundary)
-- 2. `Option` non-null pointer compression (`OPT_REF`: `0 = None`, `ptr > 0 = Some`)
-- 3. `Result[T, E]` `{i1, ok, err}` discriminant polarity (`true = Ok`, `false = Err`)
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarCompactAbi

structure GermanStr24 where
  word0_len32 : Nat
  word0_prefix32 : Nat
  heap_ptr : Nat
  byte23_tag : Nat

def encodeGermanStr (len prefix4 heap_ptr : Nat) : GermanStr24 :=
  if len ≤ 23 then
    -- Inline mode: byte 23 holds `len` (`0..23`, bit 7 == 0)
    { word0_len32 := prefix4, word0_prefix32 := 0, heap_ptr := 0, byte23_tag := len }
  else
    -- Heap mode (`len > 23`): byte 23 holds heap tag `128` (`0x80`), word0 holds 32-bit `len` & 4B prefix
    { word0_len32 := len, word0_prefix32 := prefix4, heap_ptr := heap_ptr, byte23_tag := 128 }

def isHeapGermanStr (repr : GermanStr24) : Bool :=
  decide (repr.byte23_tag ≥ 128)

def decodeGermanStrLen (repr : GermanStr24) : Nat :=
  if isHeapGermanStr repr then repr.word0_len32 else repr.byte23_tag

/-- Theorem 1: 24B German `String` encoding at byte-offset 23 partitions `len ≤ 23` (inline)
    and `len > 23` (heap) disjointly and recovers exact string length without off-by-one ambiguity. -/
theorem german_str_mode_disjoint (len prefix4 ptr : Nat) :
    let repr := encodeGermanStr len prefix4 ptr
    decodeGermanStrLen repr = len ∧ (isHeapGermanStr repr = decide (23 < len)) := by
  unfold encodeGermanStr decodeGermanStrLen isHeapGermanStr
  by_cases h : len ≤ 23 <;> simp [h] <;> omega

/-- Non-null pointer wrapper (`addr > 0`). -/
structure NonNullPtr where
  addr : Nat
  h_pos : 0 < addr
  deriving DecidableEq

def encodeOptRef : Option NonNullPtr → Nat
  | none => 0
  | some p => p.addr

def decodeOptRef (word : Nat) : Option NonNullPtr :=
  if h : 0 < word then some ⟨word, h⟩ else none

/-- Theorem 2: `OPT_REF` single-word representation (`0 ↔ None`, `addr > 0 ↔ Some`) is a
    lossless bijection whenever the inner reference satisfies the non-null invariant. -/
theorem opt_ref_nonnull_bijective (opt : Option NonNullPtr) :
    decodeOptRef (encodeOptRef opt) = opt := by
  cases opt with
  | none =>
    simp [encodeOptRef, decodeOptRef]
  | some p =>
    rcases p with ⟨addr, h_pos⟩
    simp [encodeOptRef, decodeOptRef, h_pos]

/-- Abstract `Result[T, E]` vs lowered `{discrim : Bool, ok_val : T, err_val : E}` ABI (`true = Ok`). -/
inductive AbsResult (T E : Type) where
  | ok : T → AbsResult T E
  | err : E → AbsResult T E
  deriving DecidableEq

structure LoweredResult (T E : Type) where
  discrim_i1 : Bool
  ok_slot : T
  err_slot : E

def lowerResult {T E : Type} (defOk : T) (defErr : E) : AbsResult T E → LoweredResult T E
  | .ok v => { discrim_i1 := true, ok_slot := v, err_slot := defErr }
  | .err e => { discrim_i1 := false, ok_slot := defOk, err_slot := e }

def liftResult {T E : Type} (lr : LoweredResult T E) : AbsResult T E :=
  if lr.discrim_i1 then .ok lr.ok_slot else .err lr.err_slot

/-- Theorem 3: Lowering `Result[T, E]` with `discrim_i1 = true` for `Ok` and `false` for `Err`
    strictly refines abstract `Result` semantics and preserves `?` branch polarity. -/
theorem result_i1_discrim_refines {T E : Type} (defOk : T) (defErr : E) (r : AbsResult T E) :
    liftResult (lowerResult defOk defErr r) = r := by
  cases r <;> simp [lowerResult, liftResult]

#print axioms german_str_mode_disjoint
#print axioms opt_ref_nonnull_bijective
#print axioms result_i1_discrim_refines

end KovarCompactAbi
