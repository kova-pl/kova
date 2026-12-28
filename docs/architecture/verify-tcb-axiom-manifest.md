# Kova Verify TCB & 16-Axiom Kernel Manifest (`KOV-1873`)

> Status: Audited against `#930` (`std/contracts/axioms.kova`, `compiler/verify/*`), `#953` (RFC-0012 Evidence Honesty), and PR `#959` (`KOV-1872` G1 bounded-range quantifiers)
> Kernel Version: `rfc0023-16-axiom-v1`
> Verifier Version: `kova-verify-v2`
> Receipt Schema: `kova.verify.receipt.v1` / Report Schema: `kova.verify.v1`

## 1. Trusted Computing Base (TCB) Surface

A `kova verify` verdict depends strictly on the following trusted components, all of which are surfaced in `kova verify --json` and `kova.verify.receipt.v1` (`tcb.trusted_entry_points`, `identity`, `invalidation`):

| TCB Entry Point | Kind | Source / Location | Version / Identity | Notes |
| --- | --- | --- | --- | --- |
| Stage-1 Frontend & HIR Contract Checker | `compiler_frontend` | `compiler/kova_syntax*`, `compiler/kova_hir*`, `compiler/kova_hir_contracts.kova` | `kova-verify-v2` | Parses/typechecks `@requires`, `@ensures`, `@invariant`, `@trusted_premise`, `@ghost` (E0988 info-flow). |
| HIR-to-SMT VC Generator | `vc_generator` | `compiler/verify/hir_to_smt.kova`, `compiler/verify/smt_emit.kova` | `kova-verify-v2` | Encodes `QF_BV` / `QF_ABV` / `ALL` VCs and provides native SMT semantics for `std.contracts.axioms`. |
| 16-Axiom Kernel (`std.contracts.axioms`) | `axiom_kernel` | `std/contracts/axioms.kova` + `compiler/verify/hir_to_smt.kova` | `rfc0023-16-axiom-v1` | **Only axioms actually invoked by a target** are counted in `tcb.used_axioms` and `targets[].used_axioms`. Unused axioms are excluded. |
| External SMT Solver (Z3) | `smt_solver` | `--solver` / `Z3_BIN` / `PATH` (`compiler/verify/z3_runner.kova`) | Probed live via `--version` (`identity.solver_version`) | Runs over stdin (`-smt2 -in -t:<ms>`); malformed stdout, non-zero exit, timeout, and rlimit are strictly classified. |
| Explicit Human Premises (Mode B) | `trusted_premise` | `@trusted_premise(expr, reason: "...")` (fn-level & `unsafe` stmt-level) | Audited per target (`trusted_premises[]`) | Transitively propagated across call chains (`origin_function`, `call_chain`, `propagated`); downgrades target from Mode A (`proved`) to Mode B (`conditionally_proved`) and bars `--emit-facts` PCO export. |
| Unchecked Compiler Assumptions (Mode B) | `builtin_assume` | `builtin.assume(cond)` | Audited per target (`builtin_assumes[]`) | Transitively propagated; downgrades target to Mode B (`conditionally_proved`) and bars `--emit-facts` PCO export. |

### Non-TCB / Explicitly Excluded from Formal Proof Credit
- **Debug Runtime Guards (`evidence.debug_runtime_guards`)**: Non-ghost `@requires`, `@ensures`, `@trusted_premise` emit `CBPIR_OP_ASSERT` in debug builds only (`enforced_in_debug: true`, `enforced_in_release: false`); runtime `assert` / `assert_msg` / `assert_eq` emit runtime checks (`enforced_in_debug: true`, `enforced_in_release: true`). All carry `proves_obligation: false` and `evidence.debug_runtime_guards_do_not_prove: true` — they **never** upgrade a formal verification verdict.
- **External Certificates / PCO Consumption**: `kova verify` does **not** default-consume external certificates or `#938` incubation PCO artifacts.

---

## 2. RFC-0023 16-Axiom Kernel Audit & Honest Reconciliation

RFC-0023 specifies **16 orthogonal axioms across 5 families**. The actual implementation in `std/contracts/axioms.kova` (246 LOC) + `compiler/verify/hir_to_smt.kova` implements:
- **2 `@ghost` container types** (`GhostSet[K]` with 10 methods, `GhostMap[K, V]` with 7 methods) covering Axioms **A1–A2** (SMT Array theory & extensionality/combinators),
- **6 `@ghost` permission/token structs** (`PointsToBytes`, `FrozenPerm`, `ArenaToken`, `InArena`, `UniquePerm`, `MutexGhost`),
- **24 `axiom_*` functions**: 18 covering Axioms **A3–A16**, plus 6 G1 bounded-range quantifier/capability helpers (`KOV-1872`).

### Complete Per-Axiom Inventory & RFC Delta Table

| Axiom ID | Family | RFC-0023 Specification | Actual Implemented Symbol(s) | Definition Location (`std/contracts/axioms.kova`) | SMT Encoding (`compiler/verify/hir_to_smt.kova`) | Reconciliation / Honest Delta |
| --- | --- | --- | --- | --- | --- | --- |
| **A1** | `smt_array_theory` | SMT Array `select`/`store`/`as const` container ops | `GhostSet.{empty,full,contains,insert,remove}`, `GhostMap.{empty,with_default,contains_key,get,get_or,insert,remove}` | L15–33 (`GhostSet`), L54–79 (`GhostMap`) | `eval_ghost_or_axiom_call` (native Z3 `(Array K Bool)` / `(Array K V)` `select`/`store`/`as const`) | Grouped onto container methods rather than standalone `axiom_*` fns; Kova bodies in `axioms.kova` are ghost stubs while SMT semantics live in `hir_to_smt.kova`. |
| **A2** | `smt_array_theory` | SMT Array extensionality & pointwise combinators | `GhostSet.{union,intersect,diff,is_subset,is_disjoint}`, `GhostSet`/`GhostMap` `==`/`!=` (`extensionality`) | L15, L36–48 (`GhostSet`), L54 (`GhostMap`) | `eval_ghost_or_axiom_call` (`(_ map or/and/not)`) + `eval_structural_eq` (`=`) | Requires Z3 `ALL` logic (`uses_ext_arrays = true`) for `(_ map ...)` combinators; `GhostMap` supports extensional `==` but has no `union`/`diff` combinator methods. |
| **A3** | `smt_array_theory` | Well-founded termination measure step | `axiom_decreases_step(before: i64, after: i64) -> bool` | L83–85 | `before >= 0 && after >= 0 && after < before` (`bvsge`/`bvslt`) | Implemented as a single-step non-negative rank decrease predicate; automatic `@decreases` loop/recursion checking is separate from this axiom. |
| **A4** | `raw_memory_permissions` | Allocation / deallocation byte validity | `axiom_alloc_bytes_valid(p)`, `axiom_free_bytes(p)` (+ `PointsToBytes`) | L90–109 (`L100`, `L107`) | Non-null, `len > 0`, pow2 `align`, aligned `addr`, no `u64` wrap; `free` clears `alive`/`init` | **2 functions** implement Axiom 4 (`alloc` validity predicate + `free` state transformer). |
| **A5** | `raw_memory_permissions` | Disjoint byte-range split / join | `axiom_split_bytes_valid(whole, left, right, mid)` | L113–118 | `whole.alive && 0 < mid < whole.len` + exact left/right partition | **Delta**: Comment mentions "split / join", but only the `axiom_split_bytes_valid` predicate is defined; there is no separate `axiom_join_bytes` function. |
| **A6** | `raw_memory_permissions` | Typed pointer read / write permission checks | `axiom_ptr_read_valid(p, addr, size)`, `axiom_ptr_write_valid(p, addr, size)` | L122–131 (`L122`, `L128`) | Read requires `alive && init`; write requires `alive`; both check `size > 0`, no wrap, range containment | **2 functions** implement Axiom 6 (separate read vs write predicates). |
| **A7** | `raw_memory_permissions` | Witnessed byte-to-`T` / `T`-to-byte reinterpretation | `axiom_bytes_to_t_valid(p, t_size, t_align, bit_witness_ok)` | L135–138 | `bit_witness_ok && alive && init && len >= t_size` + pow2 `t_align` & alignment | **Delta**: Comment mentions both directions, but only `axiom_bytes_to_t_valid` exists, and `bit_witness_ok: bool` is caller-supplied rather than derived from type bit-validity metadata. |
| **A8** | `raw_memory_permissions` | Disjointness of simultaneously live unique permissions | `axiom_disjoint_unique(a, b)` | L142–146 | `(a.alive && b.alive) => (a.end <= b.addr \|\| b.end <= a.addr)` (overflow-safe) | Matches RFC specification directly. |
| **A9** | `phase_domain_lifetimes` | Irreversible freeze (`PointsToBytes -> FrozenPerm`) | `axiom_freeze(p)` (+ `FrozenPerm`) | L151–155, L171–173 | Copies `addr`/`len`, sets `frozen = alive && init` | Implemented as pure ghost value constructor; irreversibility is enforced by absence of an unfreeze axiom. |
| **A10** | `phase_domain_lifetimes` | Scoped arena binding & collective invalidation | `axiom_arena_valid(tok, slot)`, `axiom_arena_destroy(tok)` (+ `ArenaToken`, `InArena`) | L158–167, L177–184 (`L177`, `L182`) | `tok.alive && tok.epoch == slot.epoch`; `destroy` sets `alive = false` | **2 functions** implement Axiom 10 (liveness predicate + invalidation transformer). |
| **A11** | `phase_domain_lifetimes` | Reference-count clone/drop & `rc == 1` unique upgrade | `axiom_rc_is_unique(rc)` | L188–190 | `(= rc (_ bv1 64))` | **Delta**: Comment mentions "clone/drop & `rc == 1` unique upgrade (COW)", but only `axiom_rc_is_unique` is implemented; no `axiom_rc_clone` or `axiom_rc_drop` helper functions exist. |
| **A12** | `async_sync_concurrency` | `@unique` ownership transfer across tasks/threads | `axiom_send_transfer_valid(sender_before, sender_after, receiver_after, dst_owner)` (+ `UniquePerm`) | L195–198, L209–214 | `sender_before.alive && !sender_after.alive && receiver_after.alive && receiver_after.owner_id == dst_owner && sender_before.owner_id != dst_owner` | Matches RFC specification directly. |
| **A13** | `async_sync_concurrency` | Mutex lock/unlock invariant & lock-level partial order | `axiom_mutex_lock_valid(m, thread_max_level)`, `axiom_mutex_unlock_valid(m, restored_inv)` (+ `MutexGhost`) | L201–205, L218–225 (`L218`, `L223`) | Lock: `!locked && inv_holds && lock_level > thread_max_level`; unlock: `locked && restored_inv` | **2 functions** implement Axiom 13 (acquire + release predicates). |
| **A14** | `async_sync_concurrency` | Sequentially consistent atomic single-step invariant | `axiom_atomic_step_valid(inv_before, inv_after)` | L229–231 | `inv_before && inv_after` | Minimal pure boolean preservation witness; does not model relaxed/acquire-release memory orderings. |
| **A15** | `async_sync_concurrency` | Async suspend barrier (invariants restored, 0 held linear perms) | `axiom_suspend_barrier_valid(inv_restored, held_linear_perms)` | L235–237 | `inv_restored && held_linear_perms == 0` | Matches RFC specification directly. |
| **A16** | `trusted_boundary` | Mode B external boundary escape hatch | `axiom_trusted_boundary_audited(premise_holds)` + compiler `@trusted_premise` / `builtin.assume` | L244–246 (`axioms.kova`) + `hir_to_smt.kova` | Identity predicate (`premise_holds`) for the ghost helper; `@trusted_premise` & `builtin.assume` assert path-guarded assumptions and downgrade trust mode to Mode B | **Delta**: `axiom_trusted_boundary_audited` alone is an identity witness; the actual Mode B audit trail, transitive cross-function propagation, and PCO export gate are enforced by compiler `@trusted_premise` and `builtin.assume`. |

### Summary of RFC-0023 vs Implementation Deltas
1. **Symbol Count**: 16 RFC axioms map to **18 RFC `axiom_*` functions** (4 split pairs: A4, A6, A10, A13), plus **6 G1 bounded-range quantifier/capability helpers** for **24 implemented `axiom_*` symbols** in total. The container surface adds **17 ghost container methods** (`GhostSet` 10 + `GhostMap` 7) + **2 extensionality operators** (`==`/`!=`).
2. **Dual Representation**: `std/contracts/axioms.kova` declares ghost-erased Kova signatures/reference bodies, while `compiler/verify/hir_to_smt.kova` hardcodes their SMT-LIB2 translations. Both are tracked in receipts: `tcb.used_axioms[].definition_digest` hashes the live definition snippet in `std/contracts/axioms.kova`, and `identity.verifier_version` + `tcb.kernel_version` version the compiler SMT encoding.
3. **Partial Helper Surfaces**: A5 omits `join`, A7 takes an explicit caller-supplied `bit_witness_ok` bool (no `t_to_bytes`), A11 omits `rc_clone`/`rc_drop`, and A3 is a single-step predicate only.

### KOV-1872 / G1 Bounded-Range Quantifier Extensions

These six symbols extend the implemented axiom catalog without changing the RFC-0023 kernel's 16-axiom count (`tcb.rfc_axiom_count == 16`). Five are lowered to native SMT bounded-range quantifiers; `axiom_forall_unbounded_not_checked` is an explicit capability boundary that the verifier reports as `NOT_CHECKED` / `unsupported`.

| Symbol | Purpose | Definition Location (`std/contracts/axioms.kova`) | SMT Encoding (`compiler/verify/hir_to_smt.kova`) |
| --- | --- | --- | --- |
| `axiom_forall_set_range(s, lo, hi)` | Every key in `[lo, hi)` is a member of `s` | L257–259 | `(forall ((qk (_ BitVec 64))) (=> (and (bvuge qk lo) (bvult qk hi)) (select s qk)))` with range guards |
| `axiom_exists_set_range(s, lo, hi)` | Some key in `[lo, hi)` is a member of `s` | L262–264 | `(exists ((qk (_ BitVec 64))) (and (bvuge qk lo) (bvult qk hi) (select s qk)))` with range guards |
| `axiom_forall_map_range_eq(m, lo, hi, expected)` | Every key in `[lo, hi)` is present and maps to `expected` | L267–269 | Bounded `forall` over `m.dom` with `m.val[qk] == expected` |
| `axiom_forall_map_range_ge(m, lo, hi, min_val)` | Every key in `[lo, hi)` is present and maps to an unsigned value `>= min_val` | L272–274 | Bounded `forall` over `m.dom` with `(bvuge (select m.val qk) min_val)` |
| `axiom_exists_map_range_eq(m, lo, hi, target)` | Some key in `[lo, hi)` is present and maps to `target` | L277–279 | Bounded `exists` over `m.dom` with `m.val[qk] == target` |
| `axiom_forall_unbounded_not_checked(cond)` | Explicit marker for unsupported unbounded quantification | L283–285 | **No encoding**: verifier fails with `NOT_CHECKED: unbounded quantifier lacks backend capability` |

---

## 3. Dependency Tracking & Invalidation Guarantees

- **Per-Target Attribution**: Every target in `targets[]` and every goal in `results[]` records only the axioms actually evaluated while generating its VCs (`used_axioms`). Unused axioms (even when imported via `import std.contracts.axioms.{...}`) are **never** recorded in `used_axioms` or `tcb.used_axioms`.
- **Change/Removal Pinpointing**: Each entry in `tcb.used_axioms` carries `definition_digest` (SHA-256 of the axiom's live definition block in `std/contracts/axioms.kova`) and `targets` (the exact functions depending on it). When `--check-receipt` detects that a depended axiom was modified or removed, it reports `STALE` (or pinpoints `affected_targets` even on compile error) naming **only** the targets that depended on that axiom.
