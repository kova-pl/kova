#include <cstdint>
#include <cassert>
#include <iostream>
#include <string>

#include "keel/codegen/llvm_mvs_alias.hpp"
#include "../src/codegen/llvm_mvs_alias.inc"

#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/PassManager.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Passes/OptimizationLevel.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Transforms/Scalar/GVN.h>
#include <llvm/Transforms/Vectorize/LoopVectorize.h>

namespace {

using namespace keel::codegen::mvs;

std::string dump_ir(const llvm::Module& mod) {
    std::string text;
    llvm::raw_string_ostream os(text);
    mod.print(os, nullptr);
    os.flush();
    return text;
}

void verify_or_abort(const llvm::Module& mod) {
    std::string err;
    llvm::raw_string_ostream os(err);
    if (llvm::verifyModule(mod, &os)) {
        os.flush();
        std::cerr << "LLVM module verification failed:\n" << err << "\n" << dump_ir(mod) << "\n";
        assert(false && "invalid LLVM IR module");
    }
}

void run_module_o2(llvm::Module& mod) {
    llvm::LoopAnalysisManager lam;
    llvm::FunctionAnalysisManager fam;
    llvm::CGSCCAnalysisManager cgam;
    llvm::ModuleAnalysisManager mam;
    llvm::PassBuilder pb;
    pb.registerModuleAnalyses(mam);
    pb.registerCGSCCAnalyses(cgam);
    pb.registerFunctionAnalyses(fam);
    pb.registerLoopAnalyses(lam);
    pb.crossRegisterProxies(lam, fam, cgam, mam);
    auto mpm = pb.buildPerModuleDefaultPipeline(llvm::OptimizationLevel::O2);
    mpm.run(mod, mam);
}

void test_param_and_scalar_signature_invariants() {
    llvm::LLVMContext ctx;
    llvm::Module mod("mvs_param_contracts", ctx);
    llvm::Type* i32_ty = llvm::Type::getInt32Ty(ctx);
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);

    // 1. Plain scalar signature MUST keep exact substring `define i32 @keel_fn_sync_increment(i32`
    auto* scalar_fn_ty = llvm::FunctionType::get(i32_ty, {i32_ty}, false);
    auto* scalar_fn = llvm::Function::Create(
        scalar_fn_ty, llvm::Function::ExternalLinkage, "keel_fn_sync_increment", mod);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", scalar_fn);
        llvm::IRBuilder<> b(entry);
        b.CreateRet(emit_bounded_index_step(b, scalar_fn->getArg(0), b.getInt32(1)));
    }
    FunctionContractDesc scalar_contract{};
    scalar_contract.symbol = "keel_fn_sync_increment";
    scalar_contract.params.push_back(ParamContractDesc{});
    apply_function_ir_contracts(*scalar_fn, scalar_contract);

    // 2. Borrowed mutable vs borrowed read-only vs `@packed` place (`align 1` preserved!)
    auto* borrow_fn_ty = llvm::FunctionType::get(ptr_ty, {ptr_ty, ptr_ty, ptr_ty}, false);
    auto* borrow_fn = llvm::Function::Create(
        borrow_fn_ty, llvm::Function::ExternalLinkage, "keel_fn_modal_borrows", mod);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", borrow_fn);
        llvm::IRBuilder<> b(entry);
        auto* frozen_ld = b.CreateLoad(i32_ty, borrow_fn->getArg(1), "frozen.val");
        mark_frozen_island_load(*frozen_ld);
        b.CreateStore(frozen_ld, borrow_fn->getArg(0));
        b.CreateRet(borrow_fn->getArg(0));
    }

    FunctionContractDesc borrow_contract{};
    borrow_contract.symbol = "keel_fn_modal_borrows";
    borrow_contract.ret_contract = KirReturnContract::FreshUnique;
    borrow_contract.ret_align = 16;
    borrow_contract.ret_deref_bytes = 32;
    // Param 0: `borrowed=true, borrowed_readonly=false` -> MUST be ExclMut (noalias, NOT readonly!)
    borrow_contract.params.push_back(derive_param_contract(
        /*borrowed=*/true, /*borrowed_readonly=*/false, false, false, 24, 8));
    // Param 1: `borrowed_readonly=true` -> SharedReadOnly (`readonly` + `captures(none)`)
    borrow_contract.params.push_back(derive_param_contract(
        /*borrowed=*/true, /*borrowed_readonly=*/true, false, false, 24, 8));
    // Param 2: `@packed` field mutable borrow -> MUST NOT emit `align 8`!
    borrow_contract.params.push_back(derive_param_contract(
        /*borrowed=*/true, /*borrowed_readonly=*/false, false, false, 8, 8, /*is_packed_place=*/true));
    apply_function_ir_contracts(*borrow_fn, borrow_contract);

    verify_or_abort(mod);
    const std::string ir = dump_ir(mod);
    assert(ir.find("define i32 @keel_fn_sync_increment(i32") != std::string::npos);
    assert(borrow_fn->getArg(0)->hasNoAliasAttr());
    assert(!borrow_fn->getArg(0)->onlyReadsMemory());
    assert(borrow_fn->getArg(1)->onlyReadsMemory());
    assert(!borrow_fn->getArg(1)->hasNoAliasAttr());
    assert(borrow_fn->getArg(2)->hasNoAliasAttr());
    assert(borrow_fn->getArg(2)->getParamAlign() == std::nullopt);
    assert(borrow_fn->hasRetAttr(llvm::Attribute::NoAlias));
    assert(ir.find("!invariant.load") != std::string::npos);
}

llvm::Function* build_saxpy_slice_kernel(llvm::Module& mod, const char* name, bool with_scoped_noalias) {
    llvm::LLVMContext& ctx = mod.getContext();
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* i64_ty = llvm::Type::getInt64Ty(ctx);
    llvm::Type* f32_ty = llvm::Type::getFloatTy(ctx);
    auto* slice_ty = llvm::StructType::get(ctx, {ptr_ty, i64_ty});

    auto* fn_ty = llvm::FunctionType::get(
        llvm::Type::getVoidTy(ctx), {slice_ty, slice_ty, f32_ty}, false);
    auto* fn = llvm::Function::Create(fn_ty, llvm::Function::ExternalLinkage, name, mod);

    llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", fn);
    llvm::BasicBlock* loop_bb = llvm::BasicBlock::Create(ctx, "loop", fn);
    llvm::BasicBlock* exit_bb = llvm::BasicBlock::Create(ctx, "exit", fn);

    llvm::IRBuilder<> b(entry);
    FunctionContractDesc contract{};
    contract.symbol = name;
    auto tracker = init_scoped_slice_tracker(*fn, contract);
    SliceScopeHandle dst_scope{};
    SliceScopeHandle src_scope{};
    if (with_scoped_noalias) {
        dst_scope = register_slice_alias_scope(b, mod, tracker, "dst_mut_slice", /*is_mutable=*/true);
        src_scope = register_slice_alias_scope(b, mod, tracker, "src_ro_slice", /*is_mutable=*/false);
    }

    llvm::Value* dst_ptr = b.CreateExtractValue(fn->getArg(0), {0}, "dst.ptr");
    llvm::Value* src_ptr = b.CreateExtractValue(fn->getArg(1), {0}, "src.ptr");
    b.CreateBr(loop_bb);

    b.SetInsertPoint(loop_bb);
    auto* iv = b.CreatePHI(i64_ty, 2, "i");
    iv->addIncoming(b.getInt64(0), entry);

    llvm::Value* src_elem_ptr = emit_bounded_slice_gep(b, f32_ty, src_ptr, iv, "src.gep");
    llvm::Value* dst_elem_ptr = emit_bounded_slice_gep(b, f32_ty, dst_ptr, iv, "dst.gep");

    auto* x_ld = b.CreateLoad(f32_ty, src_elem_ptr, "x");
    auto* y_ld = b.CreateLoad(f32_ty, dst_elem_ptr, "y");
    llvm::Value* fma = b.CreateFAdd(b.CreateFMul(fn->getArg(2), x_ld), y_ld, "fma");
    auto* y_st = b.CreateStore(fma, dst_elem_ptr);

    if (with_scoped_noalias) {
        attach_slice_access_metadata(*x_ld, tracker, src_scope);
        attach_slice_access_metadata(*y_ld, tracker, dst_scope);
        attach_slice_access_metadata(*y_st, tracker, dst_scope);
    }

    llvm::Value* next_iv = emit_bounded_index_step(b, iv, b.getInt64(1), "i.next");
    iv->addIncoming(next_iv, loop_bb);
    llvm::Value* cond = b.CreateICmpULT(next_iv, b.getInt64(64), "loop.cond");
    auto* latch_br = b.CreateCondBr(cond, loop_bb, exit_bb);

    // Deterministic vector width = 4 across all host architectures.
    llvm::Metadata* enable_ops[] = {
        llvm::MDString::get(ctx, "llvm.loop.vectorize.enable"),
        llvm::ConstantAsMetadata::get(b.getTrue())
    };
    llvm::Metadata* width_ops[] = {
        llvm::MDString::get(ctx, "llvm.loop.vectorize.width"),
        llvm::ConstantAsMetadata::get(b.getInt32(4))
    };
    auto* loop_id = llvm::MDNode::getDistinct(ctx, {
        nullptr,
        llvm::MDNode::get(ctx, enable_ops),
        llvm::MDNode::get(ctx, width_ops)
    });
    loop_id->replaceOperandWith(0, loop_id);
    latch_br->setMetadata(llvm::LLVMContext::MD_loop, loop_id);

    b.SetInsertPoint(exit_bb);
    b.CreateRetVoid();
    return fn;
}

void test_scoped_noalias_unlocks_zero_memcheck_simd() {
    llvm::LLVMContext ctx;
    llvm::Module mod("mvs_saxpy_simd", ctx);
    build_saxpy_slice_kernel(mod, "saxpy_mvs_noalias", /*with_scoped_noalias=*/true);
    build_saxpy_slice_kernel(mod, "saxpy_conservative_c", /*with_scoped_noalias=*/false);
    verify_or_abort(mod);

    run_module_o2(mod);
    verify_or_abort(mod);

    auto* mvs_fn = mod.getFunction("saxpy_mvs_noalias");
    auto* c_fn = mod.getFunction("saxpy_conservative_c");
    assert(mvs_fn != nullptr && c_fn != nullptr);

    std::string mvs_ir;
    {
        llvm::raw_string_ostream os(mvs_ir);
        mvs_fn->print(os);
    }
    std::string c_ir;
    {
        llvm::raw_string_ostream os(c_ir);
        c_fn->print(os);
    }

    // MVS Scoped NoAlias MUST vectorize (`<4 x float>`) with ZERO runtime alias checks (`vector.memcheck`),
    // whereas conservative unannotated slices require `vector.memcheck`!
    assert(mvs_ir.find("<4 x float>") != std::string::npos);
    assert(mvs_ir.find("vector.memcheck") == std::string::npos);
    assert(c_ir.find("vector.memcheck") != std::string::npos);
}

void test_coro_suspend_truncation_and_ffi_exemption() {
    llvm::LLVMContext ctx;
    llvm::Module mod("mvs_coro_safety", ctx);
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* i32_ty = llvm::Type::getInt32Ty(ctx);

    auto* coro_fn_ty = llvm::FunctionType::get(llvm::Type::getVoidTy(ctx), {ptr_ty, ptr_ty}, false);
    auto* coro_fn = llvm::Function::Create(
        coro_fn_ty, llvm::Function::ExternalLinkage, "keel_coro_worker", mod);
    llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", coro_fn);
    llvm::IRBuilder<> b(entry);

    FunctionContractDesc contract{};
    contract.symbol = "keel_coro_worker";
    contract.may_suspend = true;
    // Param 0 crosses `coro.suspend` -> MUST downgrade to None (no `noalias`)!
    contract.params.push_back(derive_param_contract(
        true, false, false, false, 16, 8, false, false,
        /*may_suspend=*/true, /*crosses_coro_suspend=*/true));
    // Param 1 stays inside `@no_suspend` prefix -> keeps `noalias`!
    contract.params.push_back(derive_param_contract(
        true, false, false, false, 16, 8, false, false,
        /*may_suspend=*/true, /*crosses_coro_suspend=*/false));
    apply_function_ir_contracts(*coro_fn, contract);

    auto tracker = init_scoped_slice_tracker(*coro_fn, contract);
    auto slice_scope = register_slice_alias_scope(b, mod, tracker, "local_slice", true);
    auto* pre_suspend_ld = b.CreateLoad(i32_ty, coro_fn->getArg(1), "pre.ld");
    attach_slice_access_metadata(*pre_suspend_ld, tracker, slice_scope);

    // Simulate `llvm.coro.suspend` boundary -> must truncate subsequent scope metadata!
    tracker.truncate_at_coro_suspend();
    auto* post_suspend_ld = b.CreateLoad(i32_ty, coro_fn->getArg(0), "post.ld");
    attach_slice_access_metadata(*post_suspend_ld, tracker, slice_scope);
    b.CreateRetVoid();

    verify_or_abort(mod);
    assert(!coro_fn->getArg(0)->hasNoAliasAttr());
    assert(coro_fn->getArg(1)->hasNoAliasAttr());
    assert(pre_suspend_ld->getMetadata(llvm::LLVMContext::MD_alias_scope) != nullptr);
    assert(post_suspend_ld->getMetadata(llvm::LLVMContext::MD_alias_scope) == nullptr);
}

void test_dyn_vtable_invariant_load_eliminates_reload() {
    llvm::LLVMContext ctx;
    llvm::Module mod("mvs_dyn_vtable", ctx);
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* i64_ty = llvm::Type::getInt64Ty(ctx);

    auto* clobber_fn = llvm::Function::Create(
        llvm::FunctionType::get(llvm::Type::getVoidTy(ctx), {}, false),
        llvm::Function::ExternalLinkage, "opaque_clobber", mod);
    (void)clobber_fn;

    auto* dispatch_ty = llvm::FunctionType::get(i64_ty, {ptr_ty, ptr_ty}, false);
    auto* fn = llvm::Function::Create(
        dispatch_ty, llvm::Function::ExternalLinkage, "dispatch_twice", mod);
    llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", fn);
    llvm::IRBuilder<> b(entry);

    llvm::Value* data_ptr = fn->getArg(0);
    llvm::Value* vtable_ptr = fn->getArg(1);
    auto* method_ty = llvm::FunctionType::get(i64_ty, {ptr_ty}, false);

    auto* slot_fn_1 = emit_dyn_vtable_slot_load(b, vtable_ptr, 0, "m1");
    llvm::Value* r1 = b.CreateCall(method_ty, slot_fn_1, {data_ptr}, "r1");
    b.CreateCall(clobber_fn, {});
    auto* slot_fn_2 = emit_dyn_vtable_slot_load(b, vtable_ptr, 0, "m2");
    llvm::Value* r2 = b.CreateCall(method_ty, slot_fn_2, {data_ptr}, "r2");
    b.CreateRet(b.CreateAdd(r1, r2, "sum", false, true));

    verify_or_abort(mod);
    run_module_o2(mod);
    verify_or_abort(mod);

    // Count remaining `load` instructions in `dispatch_twice`: MUST be 1 (second vtable load 100% eliminated!)
    unsigned load_count = 0;
    for (const auto& bb : *fn) {
        for (const auto& inst : bb) {
            if (llvm::isa<llvm::LoadInst>(&inst)) {
                ++load_count;
            }
        }
    }
    assert(load_count == 1);
}

void test_raw_byte_provenance_and_kir_attr_parser() {
    llvm::LLVMContext ctx;
    llvm::Module mod("mvs_raw_bytes", ctx);
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* i64_ty = llvm::Type::getInt64Ty(ctx);

    assert(raw_byte_storage_type(ctx)->isIntegerTy(8));

    auto* copy_fn = llvm::Function::Create(
        llvm::FunctionType::get(llvm::Type::getVoidTy(ctx), {ptr_ty, ptr_ty, i64_ty}, false),
        llvm::Function::ExternalLinkage, "copy_wire_view", mod);
    llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", copy_fn);
    llvm::IRBuilder<> b(entry);
    emit_raw_byte_copy(b, copy_fn->getArg(0), 1, copy_fn->getArg(1), 1, copy_fn->getArg(2), false);
    b.CreateRetVoid();

    verify_or_abort(mod);
    const std::string ir = dump_ir(mod);
    assert(ir.find("@llvm.memcpy.p0.p0.i64") != std::string::npos);

    // Tier gate checks (`-O2` / `-O3` / `-Os` enabled; `-O0` / `-Oz` gated).
    assert(should_run_scalar_contract_passes(llvm::OptimizationLevel::O2));
    assert(should_run_scalar_contract_passes(llvm::OptimizationLevel::O3));
    assert(should_run_scalar_contract_passes(llvm::OptimizationLevel::Os));
    assert(!should_run_scalar_contract_passes(llvm::OptimizationLevel::O0));
    assert(!should_run_aggressive_loop_inline_budget(llvm::OptimizationLevel::Oz));

    // KIR v2.1 `ATTR fn` parser check.
    std::unordered_map<std::string, FunctionContractDesc> parsed;
    assert(parse_kir_mvs_attr_line("ATTR fn keel_fn_read borrow_ro 0 deref 24 align 8", parsed));
    assert(parse_kir_mvs_attr_line("ATTR fn keel_fn_read excl_mut 1 deref 8 align 8 packed", parsed));
    assert(parse_kir_mvs_attr_line("ATTR fn keel_fn_read ret_unique align 16 deref 32", parsed));
    assert(parse_kir_mvs_attr_line("ATTR fn keel_fn_read pure_ro", parsed));
    const auto& desc = parsed.at("keel_fn_read");
    assert(desc.is_pure);
    assert(desc.ret_contract == KirReturnContract::FreshUnique);
    assert(desc.params[0].ownership == KirParamOwnershipContract::SharedReadOnly);
    assert(desc.params[1].ownership == KirParamOwnershipContract::ExclMut);
    assert(desc.params[1].is_packed_place && desc.params[1].natural_align == 1);
}

} // namespace

int main() {
    test_param_and_scalar_signature_invariants();
    test_scoped_noalias_unlocks_zero_memcheck_simd();
    test_coro_suspend_truncation_and_ffi_exemption();
    test_dyn_vtable_invariant_load_eliminates_reload();
    test_raw_byte_provenance_and_kir_attr_parser();
    std::cout << "[RFC-0013] all LLVM 23 MVS/modal IR contract tests passed.\n";
    return 0;
}
