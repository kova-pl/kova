#ifndef KEEL_LLVM_MVS_ALIAS_INC_INCLUDED
#define KEEL_LLVM_MVS_ALIAS_INC_INCLUDED

#include <cstdint>

#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/Support/Alignment.h>

namespace keel::codegen::mvs {

inline void mark_vtable_global_immutable(llvm::GlobalVariable& vtable_gv) {
    vtable_gv.setConstant(true);
    vtable_gv.setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
}

inline void mark_dyn_vtable_slot_load(llvm::LoadInst& load, bool known_nonnull) {
    auto* empty_md = llvm::MDNode::get(load.getContext(), {});
    load.setMetadata(llvm::LLVMContext::MD_invariant_load, empty_md);
    if (known_nonnull) {
        load.setMetadata(llvm::LLVMContext::MD_nonnull, empty_md);
        load.setMetadata(llvm::LLVMContext::MD_noundef, empty_md);
    }
}

inline llvm::CallInst* emit_raw_byte_copy(
    llvm::IRBuilder<>& builder,
    llvm::Value* dst_ptr,
    uint64_t dst_align,
    llvm::Value* src_ptr,
    uint64_t src_align,
    llvm::Value* byte_len,
    bool may_overlap) {
    const llvm::MaybeAlign da(dst_align == 0 ? 1 : dst_align);
    const llvm::MaybeAlign sa(src_align == 0 ? 1 : src_align);
    if (may_overlap) {
        return builder.CreateMemMove(dst_ptr, da, src_ptr, sa, byte_len);
    }
    return builder.CreateMemCpy(dst_ptr, da, src_ptr, sa, byte_len);
}

} // namespace keel::codegen::mvs

#if __has_include("keel/codegen/llvm_mvs_alias.hpp")
#include "keel/codegen/llvm_mvs_alias.hpp"

#include <charconv>
#include <sstream>
#include <utility>

#include <llvm/ADT/SmallVector.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/MDBuilder.h>
#include <llvm/Support/ModRef.h>

namespace keel::codegen::mvs {

inline ParamContractDesc derive_param_contract(
    bool borrowed,
    bool borrowed_readonly,
    bool is_slice,
    bool is_slice_mut,
    uint64_t deref_bytes,
    uint64_t align_bytes,
    bool is_packed_place,
    bool escapes_function,
    bool /*may_suspend*/,
    bool crosses_coro_suspend,
    bool contains_unsafe_cell,
    bool is_extern_c_ffi) noexcept {
    ParamContractDesc desc{};
    desc.dereferenceable_bytes = deref_bytes;
    desc.is_packed_place = is_packed_place;
    desc.natural_align = is_packed_place ? 1 : (align_bytes == 0 ? 1 : align_bytes);
    desc.escapes_function = escapes_function;
    desc.crosses_coro_suspend = crosses_coro_suspend;
    desc.contains_unsafe_cell = contains_unsafe_cell;
    desc.is_extern_c_ffi = is_extern_c_ffi;

    if (is_extern_c_ffi || contains_unsafe_cell || crosses_coro_suspend) {
        desc.ownership = KirParamOwnershipContract::None;
        return desc;
    }

    if (is_slice) {
        desc.ownership = is_slice_mut
            ? KirParamOwnershipContract::SliceExclMut
            : KirParamOwnershipContract::SliceSharedReadOnly;
        return desc;
    }

    if (borrowed_readonly) {
        desc.ownership = KirParamOwnershipContract::SharedReadOnly;
    } else if (borrowed) {
        // Verified `jihuayu/keel` KIR 2 invariant: `borrowed` without `borrowed_readonly` is `mut` borrow.
        desc.ownership = KirParamOwnershipContract::ExclMut;
    }
    return desc;
}

inline void add_safe_ptr_alignment_and_deref(
    llvm::AttrBuilder& attrs,
    uint64_t align_bytes,
    uint64_t deref_bytes,
    bool is_packed_place) {
    if (!is_packed_place && align_bytes > 1 && llvm::isPowerOf2_64(align_bytes)) {
        attrs.addAlignmentAttr(llvm::Align(align_bytes));
    }
    if (deref_bytes > 0) {
        attrs.addDereferenceableAttr(deref_bytes);
    }
}

inline void apply_function_ir_contracts(llvm::Function& fn, const FunctionContractDesc& contract) {
    if (contract.is_extern_c) {
        return;
    }

    llvm::LLVMContext& ctx = fn.getContext();

    // Pure function memory effects (`@pure` -> `memory(argmem: read)` + `nosync` + `nounwind` + `willreturn`).
    if (contract.is_pure && !contract.may_suspend) {
        bool has_any_ptr_or_slice = false;
        for (const auto& arg : fn.args()) {
            if (arg.getType()->isPointerTy() || arg.getType()->isStructTy()) {
                has_any_ptr_or_slice = true;
                break;
            }
        }
        fn.setMemoryEffects(has_any_ptr_or_slice
            ? llvm::MemoryEffects::argMemOnly(llvm::ModRefInfo::Ref)
            : llvm::MemoryEffects::none());
        fn.addFnAttr(llvm::Attribute::NoSync);
        fn.addFnAttr(llvm::Attribute::NoUnwind);
        if (contract.has_bounded_loops) {
            fn.addFnAttr(llvm::Attribute::WillReturn);
        }
    }

    // Fresh `@unique` / Arena return pointer contract (`ret_fresh_unique`).
    if (!contract.may_suspend && contract.ret_contract == KirReturnContract::FreshUnique &&
        fn.getReturnType()->isPointerTy()) {
        llvm::AttrBuilder ret_attrs(ctx);
        ret_attrs.addAttribute(llvm::Attribute::NoAlias);
        ret_attrs.addAttribute(llvm::Attribute::NonNull);
        ret_attrs.addAttribute(llvm::Attribute::NoUndef);
        add_safe_ptr_alignment_and_deref(ret_attrs, contract.ret_align, contract.ret_deref_bytes, false);
        fn.addRetAttrs(ret_attrs);
    }

    // Descriptors are indexed by LLVM argument. If an ABI splits a slice, the
    // caller supplies a descriptor for its pointer and leaves the length unannotated.
    for (size_t i = 0; i < contract.params.size() && i < fn.arg_size(); ++i) {
        const auto& p = contract.params[i];
        auto* arg = fn.getArg(static_cast<unsigned>(i));

        if (!arg->getType()->isPointerTy() || p.is_extern_c_ffi || p.contains_unsafe_cell ||
            p.crosses_coro_suspend || p.ownership == KirParamOwnershipContract::None) {
            continue;
        }

        llvm::AttrBuilder attrs(ctx);
        const bool slice = p.ownership == KirParamOwnershipContract::SliceExclMut ||
                           p.ownership == KirParamOwnershipContract::SliceSharedReadOnly;
        // Keel represents a zero-length slice with a null data pointer.
        if (!slice || p.dereferenceable_bytes > 0) attrs.addAttribute(llvm::Attribute::NonNull);
        attrs.addAttribute(llvm::Attribute::NoUndef);
        add_safe_ptr_alignment_and_deref(
            attrs, p.natural_align, p.dereferenceable_bytes, p.is_packed_place);
        switch (p.ownership) {
            case KirParamOwnershipContract::ExclMut:
            case KirParamOwnershipContract::SliceExclMut:
                attrs.addAttribute(llvm::Attribute::NoAlias);
                break;
            case KirParamOwnershipContract::SharedReadOnly:
            case KirParamOwnershipContract::SliceSharedReadOnly:
                attrs.addAttribute(llvm::Attribute::ReadOnly);
                if (!p.escapes_function) attrs.addCapturesAttr(llvm::CaptureInfo::none());
                break;
            case KirParamOwnershipContract::None:
                break;
        }
        arg->addAttrs(attrs);
    }
}

inline ScopedSliceAliasTracker init_scoped_slice_tracker(
    llvm::Function& fn,
    const FunctionContractDesc& contract) {
    ScopedSliceAliasTracker tracker{};
    if (contract.is_extern_c) {
        return tracker;
    }
    llvm::MDBuilder mdb(fn.getContext());
    tracker.domain = mdb.createAnonymousAliasScopeDomain("keel.mvs.domain." + fn.getName().str());
    tracker.active = true;
    return tracker;
}

inline SliceScopeHandle register_slice_alias_scope(
    llvm::IRBuilder<>& builder,
    llvm::Module& mod,
    ScopedSliceAliasTracker& tracker,
    std::string_view slice_name,
    bool is_mutable_slice) {
    SliceScopeHandle handle{};
    if (!tracker.can_attach_metadata() || tracker.domain == nullptr) {
        return handle;
    }

    llvm::LLVMContext& ctx = mod.getContext();
    llvm::MDBuilder mdb(ctx);
    llvm::MDNode* scope = mdb.createAnonymousAliasScope(tracker.domain, slice_name);
    handle.scope = scope;
    handle.is_mutable = is_mutable_slice;

    if (is_mutable_slice) {
        handle.slot_index = static_cast<uint32_t>(tracker.excl_mut_scopes.size());
        tracker.excl_mut_scopes.push_back(scope);
    } else {
        handle.slot_index = static_cast<uint32_t>(tracker.shared_ro_scopes.size());
        tracker.shared_ro_scopes.push_back(scope);
    }

    llvm::Function* decl_fn = llvm::Intrinsic::getOrInsertDeclaration(
        &mod, llvm::Intrinsic::experimental_noalias_scope_decl);
    llvm::MDNode* scope_list = llvm::MDNode::get(ctx, {scope});
    builder.CreateCall(decl_fn, {llvm::MetadataAsValue::get(ctx, scope_list)});
    return handle;
}

inline SliceScopeHandle derive_reborrow_scope(
    llvm::LLVMContext& ctx,
    ScopedSliceAliasTracker& tracker,
    const SliceScopeHandle& parent_scope,
    std::string_view reborrow_label) {
    (void)ctx;
    (void)reborrow_label;
    if (!tracker.can_attach_metadata() || parent_scope.scope == nullptr) {
        return {};
    }
    // Reborrows inherit the parent scope identity rather than registering as a disjoint sibling scope,
    // preventing unsound self-noalias if both parent and child are live in the same basic block region.
    return parent_scope;
}

inline void attach_slice_access_metadata(
    llvm::Instruction& mem_inst,
    const ScopedSliceAliasTracker& tracker,
    const SliceScopeHandle& handle) {
    if (!tracker.can_attach_metadata() || handle.scope == nullptr) {
        return;
    }

    llvm::LLVMContext& ctx = mem_inst.getContext();
    mem_inst.setMetadata(llvm::LLVMContext::MD_alias_scope, llvm::MDNode::get(ctx, {handle.scope}));

    llvm::SmallVector<llvm::Metadata*, 8> disjoint_scopes;
    if (handle.is_mutable) {
        // An exclusive mutable slice aliases neither any other `mut [T]` nor any shared `[T]`.
        for (llvm::MDNode* s : tracker.excl_mut_scopes) {
            if (s != handle.scope) {
                disjoint_scopes.push_back(s);
            }
        }
        for (llvm::MDNode* s : tracker.shared_ro_scopes) {
            disjoint_scopes.push_back(s);
        }
    } else {
        // A shared read-only slice `[T]` never aliases any exclusive `mut [T]`,
        // while remaining allowed to alias other shared `[T]` slices.
        for (llvm::MDNode* s : tracker.excl_mut_scopes) {
            disjoint_scopes.push_back(s);
        }
    }

    if (!disjoint_scopes.empty()) {
        mem_inst.setMetadata(llvm::LLVMContext::MD_noalias, llvm::MDNode::get(ctx, disjoint_scopes));
    }
}

inline void mark_frozen_island_load(llvm::LoadInst& load, bool is_extern_c_provenance) {
    if (is_extern_c_provenance) {
        return;
    }
    llvm::LLVMContext& ctx = load.getContext();
    load.setMetadata(llvm::LLVMContext::MD_invariant_load, llvm::MDNode::get(ctx, {}));
}

inline llvm::Value* emit_bounded_index_step(
    llvm::IRBuilder<>& builder,
    llvm::Value* index_val,
    llvm::Value* positive_step,
    std::string_view name) {
    return builder.CreateAdd(index_val, positive_step, name, /*HasNUW=*/true, /*HasNSW=*/true);
}

inline llvm::Value* emit_bounded_byte_offset(
    llvm::IRBuilder<>& builder,
    llvm::Value* bounded_index,
    llvm::Value* elem_byte_size,
    std::string_view name) {
    return builder.CreateMul(bounded_index, elem_byte_size, name, /*HasNUW=*/true, /*HasNSW=*/true);
}

inline llvm::Value* emit_bounded_slice_gep(
    llvm::IRBuilder<>& builder,
    llvm::Type* elem_type,
    llvm::Value* base_ptr,
    llvm::Value* bounded_index,
    std::string_view name) {
    return builder.CreateInBoundsGEP(elem_type, base_ptr, bounded_index, name);
}

inline void mark_proven_no_overflow_nsw(llvm::Instruction& arith_inst, bool is_wrapping_op) {
    if (is_wrapping_op) {
        return;
    }
    if (auto* bin = llvm::dyn_cast<llvm::BinaryOperator>(&arith_inst)) {
        const auto op = bin->getOpcode();
        if (op == llvm::Instruction::Add || op == llvm::Instruction::Sub || op == llvm::Instruction::Mul) {
            bin->setHasNoSignedWrap(true);
        }
    }
}

inline llvm::LoadInst* emit_dyn_vtable_slot_load(
    llvm::IRBuilder<>& builder,
    llvm::Value* vtable_ptr,
    uint32_t slot_index,
    std::string_view name) {
    llvm::LLVMContext& ctx = builder.getContext();
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Value* slot_gep = builder.CreateInBoundsGEP(
        ptr_ty, vtable_ptr, builder.getInt64(slot_index), "vtable.slot");
    llvm::LoadInst* fn_load = builder.CreateLoad(ptr_ty, slot_gep, name);
    mark_dyn_vtable_slot_load(*fn_load, /*known_nonnull=*/true);
    return fn_load;
}

inline llvm::Type* raw_byte_storage_type(llvm::LLVMContext& ctx) {
    // Single-point abstraction for `KirStorageKind::RawByte`: maps to restricted `i8` storage on
    // LLVM 23 mainline (accessed exclusively via memcpy/memmove/bitcast) and ready for native `b8`.
    return llvm::Type::getInt8Ty(ctx);
}

inline bool parse_kir_mvs_attr_line(
    std::string_view line,
    std::unordered_map<std::string, FunctionContractDesc>& out_contracts) {
    // KIR v2.1 top-level function contract syntax (placed at module top level after `ENDFN`):
    //   ATTR fn <symbol> borrow_ro <param_idx> [deref <bytes>] [align <bytes>] [packed]
    //   ATTR fn <symbol> excl_mut <param_idx> [deref <bytes>] [align <bytes>] [packed]
    //   ATTR fn <symbol> slice_mut <param_idx>
    //   ATTR fn <symbol> slice_ro <param_idx>
    //   ATTR fn <symbol> ret_unique [align <bytes>] [deref <bytes>]
    //   ATTR fn <symbol> pure_ro
    // For parameter directives, the caller pre-sizes params to the declared parameter count.
    std::istringstream iss{std::string(line)};
    std::string kw_attr;
    std::string kw_fn;
    std::string fn_sym;
    std::string kind;
    if (!(iss >> kw_attr >> kw_fn >> fn_sym >> kind)) {
        return false;
    }
    if (kw_attr != "ATTR" || kw_fn != "fn") {
        return false;
    }

    if (kind == "pure_ro" || kind == "ret_unique") {
        auto& entry = out_contracts[fn_sym];
        entry.symbol = fn_sym;

        if (kind == "pure_ro") {
            entry.is_pure = true;
            return true;
        }
        entry.ret_contract = KirReturnContract::FreshUnique;
        std::string tok;
        while (iss >> tok) {
            if (tok == "align") {
                iss >> entry.ret_align;
            } else if (tok == "deref") {
                iss >> entry.ret_deref_bytes;
            }
        }
        return true;
    }

    const auto it = out_contracts.find(fn_sym);
    std::string index_token;
    if (it == out_contracts.end() || !(iss >> index_token)) {
        return false;
    }

    size_t param_idx = 0;
    const char* index_end = index_token.data() + index_token.size();
    const auto [end, error] = std::from_chars(index_token.data(), index_end, param_idx);
    auto& entry = it->second;
    if (error != std::errc{} || end != index_end || param_idx >= entry.params.size()) {
        return false;
    }
    auto& p = entry.params[param_idx];
    if (kind == "borrow_ro") {
        p.ownership = KirParamOwnershipContract::SharedReadOnly;
    } else if (kind == "excl_mut") {
        p.ownership = KirParamOwnershipContract::ExclMut;
    } else if (kind == "slice_mut") {
        p.ownership = KirParamOwnershipContract::SliceExclMut;
    } else if (kind == "slice_ro") {
        p.ownership = KirParamOwnershipContract::SliceSharedReadOnly;
    } else {
        return false;
    }
    entry.symbol = fn_sym;

    std::string tok;
    while (iss >> tok) {
        if (tok == "deref") {
            iss >> p.dereferenceable_bytes;
        } else if (tok == "align") {
            iss >> p.natural_align;
        } else if (tok == "packed") {
            p.is_packed_place = true;
            p.natural_align = 1;
        } else if (tok == "escapes") {
            p.escapes_function = true;
        } else if (tok == "cross_suspend") {
            p.crosses_coro_suspend = true;
            entry.may_suspend = true;
        }
    }
    return true;
}

} // namespace keel::codegen::mvs

#endif // llvm_mvs_alias.hpp

#endif // KEEL_LLVM_MVS_ALIAS_INC_INCLUDED
