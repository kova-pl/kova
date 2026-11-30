#include <cstdint>
#include <cstdlib>
#include <iostream>
#include <limits>
#include <string>

#include "keel/codegen/llvm_backend.hpp"
#include "keel/codegen/llvm_mvs_alias.hpp"
#include "../src/codegen/llvm_mvs_alias.inc"

#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/PassManager.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Passes/OptimizationLevel.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/raw_ostream.h>

namespace {

using namespace keel::codegen::mvs;

#define CHECK(condition) do { \
    if (!(condition)) { \
        std::cerr << __FILE__ << ':' << __LINE__ << ": " << #condition << '\n'; \
        std::abort(); \
    } \
} while (false)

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
        std::abort();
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

    // Plain scalar parameters keep their original ABI.
    auto* scalar_fn_ty = llvm::FunctionType::get(i32_ty, {i32_ty}, false);
    auto* scalar_fn = llvm::Function::Create(
        scalar_fn_ty, llvm::Function::ExternalLinkage, "keel_fn_sync_increment", mod);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", scalar_fn);
        llvm::IRBuilder<> b(entry);
        b.CreateRet(b.CreateAdd(scalar_fn->getArg(0), b.getInt32(1)));
    }
    FunctionContractDesc scalar_contract{};
    scalar_contract.symbol = "keel_fn_sync_increment";
    scalar_contract.params.push_back(ParamContractDesc{});
    apply_function_ir_contracts(*scalar_fn, scalar_contract);

    // A packed place may be byte-aligned.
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
    CHECK(ir.find("define i32 @keel_fn_sync_increment(i32") != std::string::npos);
    CHECK(borrow_fn->getArg(0)->hasNoAliasAttr());
    CHECK(!borrow_fn->getArg(0)->onlyReadsMemory());
    CHECK(borrow_fn->getArg(1)->onlyReadsMemory());
    CHECK(!borrow_fn->getArg(1)->hasNoAliasAttr());
    CHECK(borrow_fn->getArg(2)->hasNoAliasAttr());
    CHECK(borrow_fn->getArg(2)->getParamAlign() == std::nullopt);
    CHECK(!borrow_fn->getAttributes().hasRetAttr(llvm::Attribute::NoAlias));
    CHECK(ir.find("!invariant.load") != std::string::npos);

    auto* slice_fn = llvm::Function::Create(llvm::FunctionType::get(i32_ty, {ptr_ty}, false),
                                            llvm::Function::ExternalLinkage, "slice_accepts_empty", mod);
    FunctionContractDesc slice_contract{};
    slice_contract.params = {derive_param_contract(false, false, true, false, 0, 1)};
    apply_function_ir_contracts(*slice_fn, slice_contract);
    CHECK(slice_fn->getArg(0)->onlyReadsMemory());
    CHECK(!slice_fn->getArg(0)->hasAttribute(llvm::Attribute::NonNull));
}

void test_fresh_unique_return() {
    llvm::LLVMContext ctx;
    llvm::Module mod("mvs_unique_return", ctx);
    auto* ptr_ty = llvm::PointerType::get(ctx, 0);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx);
    const auto aligned_alloc = mod.getOrInsertFunction("aligned_alloc", ptr_ty, i64_ty, i64_ty);
    auto* fn = llvm::Function::Create(llvm::FunctionType::get(ptr_ty, false),
                                     llvm::Function::ExternalLinkage, "allocate_unique", mod);
    auto* entry = llvm::BasicBlock::Create(ctx, "entry", fn);
    auto* failure = llvm::BasicBlock::Create(ctx, "oom", fn);
    auto* success = llvm::BasicBlock::Create(ctx, "success", fn);
    llvm::IRBuilder<> builder(entry);
    auto* ptr = builder.CreateCall(aligned_alloc, {builder.getInt64(16), builder.getInt64(32)});
    builder.CreateCondBr(builder.CreateIsNull(ptr), failure, success);
    builder.SetInsertPoint(failure);
    builder.CreateCall(llvm::Intrinsic::getOrInsertDeclaration(&mod, llvm::Intrinsic::trap));
    builder.CreateUnreachable();
    builder.SetInsertPoint(success);
    builder.CreateRet(ptr);

    FunctionContractDesc contract{};
    contract.ret_contract = KirReturnContract::FreshUnique;
    contract.ret_align = 16;
    contract.ret_deref_bytes = 32;
    apply_function_ir_contracts(*fn, contract);

    verify_or_abort(mod);
    const auto attrs = fn->getAttributes().getRetAttrs();
    CHECK(attrs.hasAttribute(llvm::Attribute::NoAlias));
    CHECK(attrs.hasAttribute(llvm::Attribute::NonNull));
    CHECK(attrs.hasAttribute(llvm::Attribute::NoUndef));
    CHECK(attrs.getAlignment() == llvm::Align(16));
    CHECK(attrs.getDereferenceableBytes() == 32);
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
    CHECK(mvs_fn != nullptr && c_fn != nullptr);

    const auto inspect = [](const llvm::Function& fn) {
        bool vector_load = false;
        bool pointer_comparison = false;
        for (const auto& block : fn) {
            for (const auto& inst : block) {
                if (const auto* load = llvm::dyn_cast<llvm::LoadInst>(&inst)) {
                    const auto* type = llvm::dyn_cast<llvm::FixedVectorType>(load->getType());
                    vector_load |= type && type->getNumElements() == 4 && type->getElementType()->isFloatTy();
                }
                if (const auto* cmp = llvm::dyn_cast<llvm::ICmpInst>(&inst)) {
                    pointer_comparison |= cmp->getOperand(0)->getType()->isPointerTy();
                }
            }
        }
        return std::pair{vector_load, pointer_comparison};
    };
    // LLVM can fold the runtime check into the entry block during O2.
    const auto [mvs_vectorized, mvs_memcheck] = inspect(*mvs_fn);
    const auto [c_vectorized, c_memcheck] = inspect(*c_fn);
    CHECK(mvs_vectorized && !mvs_memcheck);
    CHECK(c_vectorized && c_memcheck);
}

void test_coro_suspend_truncation_and_ffi_exemption() {
    llvm::LLVMContext ctx;
    llvm::Module mod("mvs_coro_safety", ctx);
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* i32_ty = llvm::Type::getInt32Ty(ctx);

    auto* i64_ty = llvm::Type::getInt64Ty(ctx);
    auto* coro_fn_ty = llvm::FunctionType::get(
        llvm::Type::getVoidTy(ctx), {ptr_ty, i64_ty, ptr_ty, ptr_ty, ptr_ty}, false);
    auto* coro_fn = llvm::Function::Create(
        coro_fn_ty, llvm::Function::InternalLinkage, "keel_coro_worker", mod);
    llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", coro_fn);
    llvm::IRBuilder<> b(entry);

    FunctionContractDesc contract{};
    contract.symbol = "keel_coro_worker";
    contract.may_suspend = true;
    // A lowered slice pointer crosses suspension. Its length takes its own ABI slot.
    auto crossing_slice = derive_param_contract(false, false, true, true, 16, 8);
    crossing_slice.crosses_coro_suspend = true;
    auto crossing_readonly = derive_param_contract(true, true, false, false, 16, 8);
    crossing_readonly.crosses_coro_suspend = true;
    CHECK(derive_param_contract(true, true, false, false, 16, 8, false, false, true, true).ownership ==
          KirParamOwnershipContract::None);
    auto prefix = derive_param_contract(true, false, false, false, 16, 8);
    auto ffi = prefix;
    ffi.is_extern_c_ffi = true;
    contract.params = {crossing_slice, {}, prefix, crossing_readonly, ffi};
    apply_function_ir_contracts(*coro_fn, contract);

    auto tracker = init_scoped_slice_tracker(*coro_fn, contract);
    auto slice_scope = register_slice_alias_scope(b, mod, tracker, "local_slice", true);
    auto* pre_suspend_ld = b.CreateLoad(i32_ty, coro_fn->getArg(2), "pre.ld");
    attach_slice_access_metadata(*pre_suspend_ld, tracker, slice_scope);

    // Simulate `llvm.coro.suspend` boundary -> must truncate subsequent scope metadata!
    tracker.truncate_at_coro_suspend();
    auto* post_suspend_ld = b.CreateLoad(i32_ty, coro_fn->getArg(0), "post.ld");
    attach_slice_access_metadata(*post_suspend_ld, tracker, slice_scope);
    b.CreateRetVoid();

    verify_or_abort(mod);
    const auto attrs = coro_fn->getAttributes();
    CHECK(!attrs.getParamAttrs(0).hasAttributes());
    CHECK(!attrs.getParamAttrs(1).hasAttributes());
    CHECK(coro_fn->getArg(2)->hasNoAliasAttr());
    CHECK(!attrs.getParamAttrs(3).hasAttributes());
    CHECK(!attrs.getParamAttrs(4).hasAttributes());
    CHECK(pre_suspend_ld->getMetadata(llvm::LLVMContext::MD_alias_scope) != nullptr);
    CHECK(post_suspend_ld->getMetadata(llvm::LLVMContext::MD_alias_scope) == nullptr);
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
    b.CreateRet(b.CreateAdd(r1, r2, "sum"));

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
    CHECK(load_count == 1);
}

void test_raw_byte_provenance_and_kir_attr_parser() {
    llvm::LLVMContext ctx;
    llvm::Module mod("mvs_raw_bytes", ctx);
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* i64_ty = llvm::Type::getInt64Ty(ctx);

    CHECK(raw_byte_storage_type(ctx)->isIntegerTy(8));

    auto* copy_fn = llvm::Function::Create(
        llvm::FunctionType::get(llvm::Type::getVoidTy(ctx), {ptr_ty, ptr_ty, i64_ty}, false),
        llvm::Function::ExternalLinkage, "copy_wire_view", mod);
    llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", copy_fn);
    llvm::IRBuilder<> b(entry);
    (void)emit_raw_byte_copy(b, copy_fn->getArg(0), 1, copy_fn->getArg(1), 1, copy_fn->getArg(2), false);
    b.CreateRetVoid();

    verify_or_abort(mod);
    const std::string ir = dump_ir(mod);
    CHECK(ir.find("@llvm.memcpy.p0.p0.i64") != std::string::npos);

    // LLVM 23 represents size optimization with attributes on its O2 pipeline.
    CHECK(should_run_scalar_contract_passes(llvm::OptimizationLevel::O2));
    CHECK(should_run_scalar_contract_passes(llvm::OptimizationLevel::O3));
    CHECK(!should_run_scalar_contract_passes(llvm::OptimizationLevel::O0));
    CHECK(!should_run_aggressive_loop_inline_budget(llvm::OptimizationLevel::O0));

    // KIR v2.1 `ATTR fn` parser check.
    std::unordered_map<std::string, FunctionContractDesc> parsed;
    parsed["keel_fn_read"].params.resize(3);
    const std::string max_index = std::to_string(std::numeric_limits<size_t>::max());
    CHECK(!parse_kir_mvs_attr_line("ATTR fn keel_fn_read borrow_ro " + max_index, parsed));
    CHECK(!parse_kir_mvs_attr_line("ATTR fn keel_fn_read borrow_ro 3", parsed));
    CHECK(!parse_kir_mvs_attr_line("ATTR fn keel_fn_read borrow_ro -" + max_index, parsed));
    CHECK(!parse_kir_mvs_attr_line("ATTR fn missing borrow_ro 0", parsed));
    CHECK(parsed.size() == 1 && parsed.at("keel_fn_read").params.size() == 3);
    CHECK(parse_kir_mvs_attr_line("ATTR fn keel_fn_read borrow_ro 0 deref 24 align 8", parsed));
    CHECK(parse_kir_mvs_attr_line("ATTR fn keel_fn_read excl_mut 1 deref 8 align 8 packed", parsed));
    CHECK(parse_kir_mvs_attr_line("ATTR fn keel_fn_read ret_unique align 16 deref 32", parsed));
    CHECK(parse_kir_mvs_attr_line("ATTR fn keel_fn_read pure_ro", parsed));
    const auto& desc = parsed.at("keel_fn_read");
    CHECK(desc.is_pure);
    CHECK(desc.ret_contract == KirReturnContract::FreshUnique);
    CHECK(desc.params[0].ownership == KirParamOwnershipContract::SharedReadOnly);
    CHECK(desc.params[1].ownership == KirParamOwnershipContract::ExclMut);
    CHECK(desc.params[1].is_packed_place && desc.params[1].natural_align == 1);
    CHECK(parse_kir_mvs_attr_line("ATTR fn keel_fn_read borrow_ro 2 cross_suspend", parsed));
    CHECK(desc.may_suspend && desc.params[2].crosses_coro_suspend);
}

void test_backend_vtable_provenance() {
    constexpr std::string_view kir = R"KIR(KIR 2
STRUCT Counter n:i64
TRAIT Read get()->i64
VTABLE read_counter Read Counter get
FN get i64 self:Counter
RET (field (var self) n 0)
ENDFN
FN known_receiver i64
RET (dyn_call Read 0 i64 (make_dyn Read Counter (struct Counter n=(int 4))))
ENDFN
FN opaque_receiver i64 value:dyn:Read
RET (dyn_call Read 0 i64 (var value))
ENDFN
)KIR";
    keel::sema::TypePool types;
    keel::ir::IrModule module;
    std::string error;
    std::string ir;
    const keel::codegen::CodegenOptions options{.opt_level = 0, .verify_llvm = true};
    if (!keel::codegen::deserialize_kir_module(kir, types, module, error) ||
        !keel::codegen::LlvmBackend().emit_llvm_ir(module, ir, error, options)) {
        std::cerr << error << '\n';
        std::abort();
    }
    CHECK(ir.find("@read_counter = internal unnamed_addr constant") != std::string::npos);
    const auto body = [&](std::string_view signature) {
        const auto start = ir.find(signature);
        CHECK(start != std::string::npos);
        const auto end = ir.find("\n}", start);
        CHECK(end != std::string::npos);
        return std::string_view(ir).substr(start, end - start);
    };
    const auto known = body("define i64 @keel_fn_known_receiver(");
    const auto opaque = body("define i64 @keel_fn_opaque_receiver(");
    CHECK(known.find("!invariant.load") != std::string_view::npos);
    CHECK(known.find("!nonnull") != std::string_view::npos);
    CHECK(known.find("!noundef") != std::string_view::npos);
    CHECK(opaque.find("!invariant.load") != std::string_view::npos);
    CHECK(opaque.find("!nonnull") == std::string_view::npos);
    CHECK(opaque.find("!noundef") == std::string_view::npos);
}

} // namespace

int main() {
    test_param_and_scalar_signature_invariants();
    test_fresh_unique_return();
    test_scoped_noalias_unlocks_zero_memcheck_simd();
    test_coro_suspend_truncation_and_ffi_exemption();
    test_dyn_vtable_invariant_load_eliminates_reload();
    test_raw_byte_provenance_and_kir_attr_parser();
    test_backend_vtable_provenance();
    std::cout << "[RFC-0013] all LLVM 23 MVS/modal IR contract tests passed.\n";
    return 0;
}
