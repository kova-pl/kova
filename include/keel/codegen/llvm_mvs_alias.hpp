#pragma once

#include <cstdint>
#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

#include <llvm/IR/Attributes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Metadata.h>
#include <llvm/IR/Module.h>
#include <llvm/Passes/OptimizationLevel.h>

namespace keel::codegen::mvs {

// KIR v2.1 orthogonal parameter ownership & memory contracts (RFC-0013 §6.1).
// Derived deterministically from Stage-1 MVS / modal checks; zero .bmeta wire change.
enum class KirParamOwnershipContract : uint8_t {
    None = 0,               // Plain value, extern "C" raw pointer, UnsafeCell, or cross-suspend borrow
    ExclMut = 1,            // `mut self` / `mut x: T` (`borrowed && !borrowed_readonly`) -> `param_excl_mut`
    SharedReadOnly = 2,     // Immutable borrowed aggregate (`borrowed_readonly`) -> `param_shared_ro`
    SliceExclMut = 3,       // `s: mut [T]` (`slice_mut:`) -> `field0: ptr_excl`
    SliceSharedReadOnly = 4 // `s: [T]` (`slice:`) -> `field0: ptr_ro`
};

enum class KirReturnContract : uint8_t {
    None = 0,
    FreshUnique = 1 // `@unique` return handle / fresh Arena allocation -> `ret_fresh_unique`
};

enum class KirStorageKind : uint8_t {
    TypedValue = 0,
    RawByte = 1 // Provenance-preserving raw byte storage (`std.bytes` / Pod wire views, RFC-0013 §6.5)
};

struct ParamContractDesc {
    KirParamOwnershipContract ownership = KirParamOwnershipContract::None;
    uint64_t dereferenceable_bytes = 0;
    uint64_t natural_align = 1;
    bool is_packed_place = false;       // `@packed` field projection: MUST keep align 1
    bool escapes_function = false;      // Controls `captures(none)` on SharedReadOnly
    bool crosses_coro_suspend = false;  // Controls safety downgrade when `may_suspend == true`
    bool contains_unsafe_cell = false;  // Exempts interior-mutable containers from `noalias`
    bool is_extern_c_ffi = false;       // Exempts C FFI boundary pointers from `noalias`
};

struct FunctionContractDesc {
    std::string symbol;
    bool is_extern_c = false;
    bool may_suspend = false;
    bool is_pure = false;
    bool has_bounded_loops = true;
    KirReturnContract ret_contract = KirReturnContract::None;
    uint64_t ret_align = 1;
    uint64_t ret_deref_bytes = 0;
    std::vector<ParamContractDesc> params{};
};

// Per-function Scoped NoAlias tracker for value-passed `{ ptr, i64 }` slices (RFC-0013 §6.2).
struct ScopedSliceAliasTracker {
    llvm::MDNode* domain = nullptr;
    bool active = false;
    bool suspended_truncated = false;
    std::vector<llvm::MDNode*> excl_mut_scopes{};
    std::vector<llvm::MDNode*> shared_ro_scopes{};

    void truncate_at_coro_suspend() noexcept { suspended_truncated = true; }
    [[nodiscard]] bool can_attach_metadata() const noexcept { return active && !suspended_truncated; }
};

struct SliceScopeHandle {
    llvm::MDNode* scope = nullptr;
    bool is_mutable = false;
    uint32_t slot_index = 0;
};

// Derives a parameter contract while strictly preserving `jihuayu/keel` KIR 2 invariants:
// 1. `borrowed == true && !borrowed_readonly` is a mutable borrow (`ExclMut`), NEVER `ReadOnly`.
// 2. `is_packed_place == true` forces alignment cap to 1 (`align 1`).
// 3. `may_suspend && crosses_coro_suspend`, `contains_unsafe_cell`, or `is_extern_c_ffi` downgrades to `None`.
[[nodiscard]] ParamContractDesc derive_param_contract(
    bool borrowed,
    bool borrowed_readonly,
    bool is_slice,
    bool is_slice_mut,
    uint64_t deref_bytes,
    uint64_t align_bytes,
    bool is_packed_place = false,
    bool escapes_function = false,
    bool may_suspend = false,
    bool crosses_coro_suspend = false,
    bool contains_unsafe_cell = false,
    bool is_extern_c_ffi = false) noexcept;

// Applies pointer parameter attributes to an `llvm::Function` without touching plain scalar parameters
// (preserving exact scalar signatures such as `define i32 @keel_fn_sync_increment(i32`).
void apply_function_ir_contracts(llvm::Function& fn, const FunctionContractDesc& contract);

// Initializes per-function `!alias.scope` domain for aggregate `{ ptr, i64 }` slice parameters.
[[nodiscard]] ScopedSliceAliasTracker init_scoped_slice_tracker(
    llvm::Function& fn,
    const FunctionContractDesc& contract);

// Registers a `{ ptr, i64 }` slice scope and optionally emits `llvm.experimental.noalias.scope.decl`.
[[nodiscard]] SliceScopeHandle register_slice_alias_scope(
    llvm::IRBuilder<>& builder,
    llvm::Module& mod,
    ScopedSliceAliasTracker& tracker,
    std::string_view slice_name,
    bool is_mutable_slice);

// Creates a child reborrow scope that inherits conflicting scopes from its parent without claiming
// mutual exclusion against the parent borrow itself (RFC-0013 §6.2.2).
[[nodiscard]] SliceScopeHandle derive_reborrow_scope(
    llvm::LLVMContext& ctx,
    ScopedSliceAliasTracker& tracker,
    const SliceScopeHandle& parent_scope,
    std::string_view reborrow_label);

// Attaches `!alias.scope` and mutually exclusive `!noalias` metadata to slice-derived memory accesses.
void attach_slice_access_metadata(
    llvm::Instruction& mem_inst,
    const ScopedSliceAliasTracker& tracker,
    const SliceScopeHandle& handle);

// Marks `FrozenIsland` snapshot loads with `!invariant.load !{}` (exempting C FFI pointers).
void mark_frozen_island_load(llvm::LoadInst& load, bool is_extern_c_provenance = false);

// Checked / compiler-synthesized indexing & VPlan-friendly arithmetic helpers (RFC-0013 §6.3).
[[nodiscard]] llvm::Value* emit_bounded_index_step(
    llvm::IRBuilder<>& builder,
    llvm::Value* index_val,
    llvm::Value* positive_step,
    std::string_view name = "idx.next");

[[nodiscard]] llvm::Value* emit_bounded_byte_offset(
    llvm::IRBuilder<>& builder,
    llvm::Value* bounded_index,
    llvm::Value* elem_byte_size,
    std::string_view name = "byte.off");

[[nodiscard]] llvm::Value* emit_bounded_slice_gep(
    llvm::IRBuilder<>& builder,
    llvm::Type* elem_type,
    llvm::Value* base_ptr,
    llvm::Value* bounded_index,
    std::string_view name = "slice.elem");

void mark_proven_no_overflow_nsw(llvm::Instruction& arith_inst, bool is_wrapping_op = false);

// Custom scalar pass tier predicates: lower non-aggressive passes to -O2 / -Os (RFC-0013 §6.3.3).
[[nodiscard]] constexpr bool should_run_scalar_contract_passes(llvm::OptimizationLevel opt) noexcept {
    return opt == llvm::OptimizationLevel::O2 ||
           opt == llvm::OptimizationLevel::O3 ||
           opt == llvm::OptimizationLevel::Os;
}

[[nodiscard]] constexpr bool should_run_aggressive_loop_inline_budget(llvm::OptimizationLevel opt) noexcept {
    return opt == llvm::OptimizationLevel::O2 ||
           opt == llvm::OptimizationLevel::O3;
}

// `dyn Trait` fat-pointer vtable immutability & nonnull slot contracts (RFC-0013 §6.4 / Issue #94).
void mark_vtable_global_immutable(llvm::GlobalVariable& vtable_gv);

[[nodiscard]] llvm::LoadInst* emit_dyn_vtable_slot_load(
    llvm::IRBuilder<>& builder,
    llvm::Value* vtable_ptr,
    uint32_t slot_index,
    std::string_view name = "vtable.fn");

// Provenance-safe `RawByte` storage & `llvm.memcpy`/`llvm.memmove` lowering (RFC-0013 §6.5).
[[nodiscard]] llvm::Type* raw_byte_storage_type(llvm::LLVMContext& ctx);

[[nodiscard]] llvm::CallInst* emit_raw_byte_copy(
    llvm::IRBuilder<>& builder,
    llvm::Value* dst_ptr,
    uint64_t dst_align,
    llvm::Value* src_ptr,
    uint64_t src_align,
    llvm::Value* byte_len,
    bool may_overlap = false);

// Parses top-level KIR v2.1 `ATTR fn <name> ...` contract directives after `ENDFN`.
[[nodiscard]] bool parse_kir_mvs_attr_line(
    std::string_view line,
    std::unordered_map<std::string, FunctionContractDesc>& out_contracts);

} // namespace keel::codegen::mvs
