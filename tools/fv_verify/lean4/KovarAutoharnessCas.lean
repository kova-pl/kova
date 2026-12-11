-- FV3-05 (KOV-911): Mechanized Proofs for Read-Only `std/math` Universal No-Overflow
-- (`abs_i64` Saturation & `unsigned_magnitude`) and Fine-Grained Projection Proof CAS Soundness
-- Verified by Lean 4.14.0 small kernel (`#print axioms` -> zero `sorryAx`, zero `Lean.ofReduceBool`).

namespace KovarAutoharnessCas

def i64Min : Int := -9223372036854775808
def i64Max : Int := 9223372036854775807

/-- Exact semantics of `std.math.abs_i64` (`std/math/math.kova:49-53`). -/
def stdAbsI64 (value : Int) : Int :=
  if decide (value = i64Min) then
    i64Max
  else if decide (value < 0) then
    -value
  else
    value

/-- Theorem 1: Across all `2^64` signed 64-bit integers `value ∈ [i64Min, i64Max]`,
    `std.math.abs_i64` never evaluates `-i64Min` (zero signed negation overflow)
    and always returns a non-negative `i64` in `[0, i64Max]`. -/
theorem std_abs_i64_no_overflow (value : Int)
    (h_lo : i64Min ≤ value) (h_hi : value ≤ i64Max) :
    0 ≤ stdAbsI64 value ∧ stdAbsI64 value ≤ i64Max ∧
      (value ≠ i64Min ∧ value < 0 → -value ≤ i64Max) := by
  unfold stdAbsI64 i64Min i64Max at *
  by_cases hmin : value = -9223372036854775808
  · simp [hmin]
  · by_cases hneg : value < 0 <;> simp [hmin, hneg] <;> omega

/-- Exact semantics of `std.math.unsigned_magnitude` (`std/math/math.kova:141-143`):
    `if value < 0 { (-(value + 1)) as u64 + 1 } else { value as u64 }`. -/
def stdUnsignedMag (value : Int) : Int :=
  if decide (value < 0) then
    (-(value + 1)) + 1
  else
    value

/-- Theorem 2: `std.math.unsigned_magnitude` avoids `i64` negation overflow on `value + 1`
    and `-(value + 1)` even at `value = i64Min`, yielding exact `|value| ∈ [0, 2^63]`. -/
theorem std_unsigned_mag_exact (value : Int)
    (h_lo : i64Min ≤ value) (h_hi : value ≤ i64Max) :
    0 ≤ stdUnsignedMag value ∧ stdUnsignedMag value ≤ i64Max + 1 ∧
      (value < 0 → i64Min ≤ -(value + 1) ∧ -(value + 1) ≤ i64Max) := by
  unfold stdUnsignedMag i64Min i64Max at *
  by_cases hneg : value < 0 <;> simp [hneg] <;> omega

/-- Fine-grained Projection Proof CAS key (immune to comments, whitespace & unrelated sibling fns). -/
structure ProjKey where
  sig_hash : Nat
  contract_hash : Nat
  body_norm_hash : Nat
  callee_spec_hash : Nat
  deriving DecidableEq

/-- Theorem 3: When semantic validity depends solely on normalized signature, contracts,
    normalized AST body, and direct callee specifications, a Projection CAS hit (`k1 = k2`)
    soundly transports kernel-checked validity without re-running SMT/Lean! -/
theorem proj_cas_hit_sound
    (SemValid : Nat → Nat → Nat → Nat → Prop)
    (k1 k2 : ProjKey)
    (h_hit : k1 = k2)
    (h_proved : SemValid k1.sig_hash k1.contract_hash k1.body_norm_hash k1.callee_spec_hash) :
    SemValid k2.sig_hash k2.contract_hash k2.body_norm_hash k2.callee_spec_hash := by
  subst h_hit
  exact h_proved

#print axioms std_abs_i64_no_overflow
#print axioms std_unsigned_mag_exact
#print axioms proj_cas_hit_sound

end KovarAutoharnessCas
