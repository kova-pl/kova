#ifndef KEEL_LLVM_GENERIC_ICF_INC_INCLUDED
#define KEEL_LLVM_GENERIC_ICF_INC_INCLUDED

#include "keel/ir/generic_coalesce.hpp"

#include <cstdint>
#include <string>
#include <vector>

#include <llvm/ADT/SmallVector.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalValue.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/Module.h>

namespace keel::codegen::icf {

enum class LinkerFlavor : uint8_t {
    ELF = 0,
    MachO = 1,
    COFF = 2,
    Wasm = 3
};

inline void mark_unnamed_addr_if_safe(llvm::GlobalValue& gv, bool address_taken) {
    if (!address_taken) {
        gv.setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
    }
}

// Emits a zero-frame `musttail` forwarding thunk so `address_taken` generic specializations preserve
// distinct C/Keel function pointer addresses while sharing 100% of the implementation body (RFC-0015 §6.1.3).
inline llvm::Function* emit_musttail_generic_thunk(
    llvm::Module& mod,
    std::string_view thunk_symbol,
    llvm::Function& target_rep_fn,
    llvm::GlobalValue::LinkageTypes linkage = llvm::GlobalValue::ExternalLinkage) {
    llvm::LLVMContext& ctx = mod.getContext();
    auto* thunk_fn = llvm::Function::Create(
        target_rep_fn.getFunctionType(), linkage, thunk_symbol, mod);
    thunk_fn->setCallingConv(target_rep_fn.getCallingConv());
    thunk_fn->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::None);
    thunk_fn->addFnAttr(llvm::Attribute::NoUnwind);

    llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "thunk.entry", thunk_fn);
    llvm::IRBuilder<> builder(entry);

    llvm::SmallVector<llvm::Value*, 8> forwarded_args;
    forwarded_args.reserve(thunk_fn->arg_size());
    for (llvm::Argument& arg : thunk_fn->args()) {
        forwarded_args.push_back(&arg);
    }

    llvm::CallInst* call = builder.CreateCall(&target_rep_fn, forwarded_args);
    call->setCallingConv(target_rep_fn.getCallingConv());
    call->setTailCallKind(llvm::CallInst::TCK_MustTail);

    if (thunk_fn->getReturnType()->isVoidTy()) {
        builder.CreateRetVoid();
    } else {
        builder.CreateRet(call);
    }
    return thunk_fn;
}

// Appends safe Identical Code Folding flags across all 4 Embedded LLD backends (RFC-0015 §6.2.2).
// Never enables `--icf=all` so distinct function pointer comparisons remain standards-compliant.
inline void append_safe_icf_lld_flags(
    LinkerFlavor flavor,
    bool is_release,
    std::vector<std::string>& out_flags) {
    if (!is_release) {
        return;
    }
    switch (flavor) {
        case LinkerFlavor::ELF:
        case LinkerFlavor::Wasm:
            out_flags.emplace_back("--icf=safe");
            break;
        case LinkerFlavor::MachO:
            out_flags.emplace_back("-icf=safe");
            break;
        case LinkerFlavor::COFF:
            out_flags.emplace_back("/OPT:ICF");
            break;
    }
}

// Guards against O(Module) debug-metadata cloning blowup during `CoroSplitPass` (RFC-0015 §6.3.2):
// defaults unbreakpointed `-O0` coroutine helper clones to `DebugDirectivesOnly`/`LineTablesOnly`.
[[nodiscard]] inline llvm::DICompileUnit::DebugEmissionKind select_coro_helper_debug_emission(
    bool may_suspend,
    int opt_level,
    bool full_debug_requested,
    bool has_explicit_coro_breakpoint) noexcept {
    if (!full_debug_requested) {
        return llvm::DICompileUnit::NoDebug;
    }
    if (may_suspend && opt_level == 0 && !has_explicit_coro_breakpoint) {
        return llvm::DICompileUnit::LineTablesOnly;
    }
    return llvm::DICompileUnit::FullDebug;
}

} // namespace keel::codegen::icf

#endif // KEEL_LLVM_GENERIC_ICF_INC_INCLUDED
