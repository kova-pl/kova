#include <cstdint>
#include <algorithm>
#include <cassert>
#include <iostream>
#include <string>
#include <vector>

#include "keel/obs/profile_hygiene.hpp"
#include "keel/driver/bolt_tool.hpp"
#include "keel/codegen/llvm_remarks_bolt.hpp"
#include "../src/codegen/llvm_remarks_bolt.inc"

#include <llvm/BinaryFormat/Dwarf.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/DIBuilder.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Passes/OptimizationLevel.h>
#include <llvm/Passes/PassBuilder.h>

namespace {

using namespace keel::obs::hygiene;
using namespace keel::driver::bolt;
using namespace keel::codegen::remarks;

void run_o2(llvm::Module& mod) {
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
    pb.buildPerModuleDefaultPipeline(llvm::OptimizationLevel::O2).run(mod, mam);
}

void test_inspect_remarks_json_and_ratchet() {
    llvm::LLVMContext ctx;
    ScopedAgentRemarkCollector collector(ctx);

    llvm::Module mod("remarks_probe", ctx);
    mod.addModuleFlag(llvm::Module::Warning, "Dwarf Version", 5);
    mod.addModuleFlag(llvm::Module::Warning, "Debug Info Version", llvm::DEBUG_METADATA_VERSION);

    llvm::DIBuilder dib(mod);
    llvm::DIFile* file = dib.createFile("src/kernel.keel", ".");
    llvm::DICompileUnit* cu = dib.createCompileUnit(
        llvm::dwarf::DW_LANG_C99, file, "keelc-0.3", true, "", 0);
    llvm::DISubroutineType* sub_ty = dib.createSubroutineType(dib.getOrCreateTypeArray({}));

    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* f32_ty = llvm::Type::getFloatTy(ctx);
    llvm::Type* i64_ty = llvm::Type::getInt64Ty(ctx);

    // 1. Vectorizable `noalias` loop (`vec_ok`) with explicit vector width = 4.
    auto* vec_fn = llvm::Function::Create(
        llvm::FunctionType::get(llvm::Type::getVoidTy(ctx), {ptr_ty, ptr_ty}, false),
        llvm::Function::ExternalLinkage, "vec_ok", mod);
    vec_fn->getArg(0)->addAttr(llvm::Attribute::NoAlias);
    vec_fn->getArg(1)->addAttr(llvm::Attribute::NoAlias);
    llvm::DISubprogram* sp_ok = dib.createFunction(
        cu, "vec_ok", "vec_ok", file, 10, sub_ty, 10,
        llvm::DINode::FlagPrototyped, llvm::DISubprogram::SPFlagDefinition);
    vec_fn->setSubprogram(sp_ok);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", vec_fn);
        llvm::BasicBlock* loop = llvm::BasicBlock::Create(ctx, "loop", vec_fn);
        llvm::BasicBlock* exit = llvm::BasicBlock::Create(ctx, "exit", vec_fn);
        llvm::IRBuilder<> b(entry);
        b.SetCurrentDebugLocation(llvm::DILocation::get(ctx, 11, 4, sp_ok));
        b.CreateBr(loop);

        b.SetInsertPoint(loop);
        auto* iv = b.CreatePHI(i64_ty, 2, "i");
        iv->addIncoming(b.getInt64(0), entry);
        b.SetCurrentDebugLocation(llvm::DILocation::get(ctx, 14, 8, sp_ok));
        auto* s_gep = b.CreateInBoundsGEP(f32_ty, vec_fn->getArg(1), iv);
        auto* d_gep = b.CreateInBoundsGEP(f32_ty, vec_fn->getArg(0), iv);
        b.CreateStore(b.CreateFAdd(b.CreateLoad(f32_ty, s_gep), llvm::ConstantFP::get(f32_ty, 2.0)), d_gep);
        auto* next = b.CreateAdd(iv, b.getInt64(1), "next", true, true);
        iv->addIncoming(next, loop);
        auto* br = b.CreateCondBr(b.CreateICmpULT(next, b.getInt64(64)), loop, exit);

        llvm::Metadata* en[] = {llvm::MDString::get(ctx, "llvm.loop.vectorize.enable"),
                                llvm::ConstantAsMetadata::get(b.getTrue())};
        llvm::Metadata* wd[] = {llvm::MDString::get(ctx, "llvm.loop.vectorize.width"),
                                llvm::ConstantAsMetadata::get(b.getInt32(4))};
        auto* lid = llvm::MDNode::getDistinct(ctx, {nullptr, llvm::MDNode::get(ctx, en), llvm::MDNode::get(ctx, wd)});
        lid->replaceOperandWith(0, lid);
        br->setMetadata(llvm::LLVMContext::MD_loop, lid);

        b.SetInsertPoint(exit);
        b.CreateRetVoid();
    }

    // 2. Non-vectorizable loop (`scalar_only`, loop-carried opaque call) to test `@expect_vectorized` ratchet!
    auto* ext_call = llvm::Function::Create(
        llvm::FunctionType::get(llvm::Type::getVoidTy(ctx), {}, false),
        llvm::Function::ExternalLinkage, "side_effect_io", mod);
    auto* bad_fn = llvm::Function::Create(
        llvm::FunctionType::get(llvm::Type::getVoidTy(ctx), {}, false),
        llvm::Function::ExternalLinkage, "scalar_only", mod);
    llvm::DISubprogram* sp_bad = dib.createFunction(
        cu, "scalar_only", "scalar_only", file, 30, sub_ty, 30,
        llvm::DINode::FlagPrototyped, llvm::DISubprogram::SPFlagDefinition);
    bad_fn->setSubprogram(sp_bad);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", bad_fn);
        llvm::BasicBlock* loop = llvm::BasicBlock::Create(ctx, "loop", bad_fn);
        llvm::BasicBlock* exit = llvm::BasicBlock::Create(ctx, "exit", bad_fn);
        llvm::IRBuilder<> b(entry);
        b.SetCurrentDebugLocation(llvm::DILocation::get(ctx, 31, 4, sp_bad));
        b.CreateBr(loop);
        b.SetInsertPoint(loop);
        auto* iv = b.CreatePHI(i64_ty, 2, "i");
        iv->addIncoming(b.getInt64(0), entry);
        b.SetCurrentDebugLocation(llvm::DILocation::get(ctx, 33, 8, sp_bad));
        b.CreateCall(ext_call, {});
        auto* next = b.CreateAdd(iv, b.getInt64(1), "next", true, true);
        iv->addIncoming(next, loop);
        b.CreateCondBr(b.CreateICmpULT(next, b.getInt64(16)), loop, exit);
        b.SetInsertPoint(exit);
        b.CreateRetVoid();
    }

    dib.finalize();
    assert(!llvm::verifyModule(mod));
    run_o2(mod);

    assert(!collector.captured_remarks().empty());
    const auto ok_sum = collector.summarize_function("vec_ok", 128);
    assert(ok_sum.loop_vectorized);
    assert(ok_sum.coro_frame_bytes == 128);

    std::vector<PerfRatchetContract> ratchets = {
        {"vec_ok", "x86_64 | aarch64", true, 0},
        {"scalar_only", "x86_64 | aarch64", true, 0}
    };
    const std::string x86_json = collector.render_agent_remarks_json("x86_64-unknown-linux-gnu", ratchets);
    assert(x86_json.size() <= 4096);
    assert(x86_json.find("E_PERF_RATCHET_VECTORIZE:scalar_only") != std::string::npos);
    assert(x86_json.find("E_PERF_RATCHET_VECTORIZE:vec_ok") == std::string::npos);

    // On `wasm32`, `arch = "x86_64 | aarch64"` predicate skips the SIMD ratchet without false positives!
    const std::string wasm_json = collector.render_agent_remarks_json("wasm32-unknown-unknown", ratchets);
    assert(wasm_json.find("E_PERF_RATCHET_VECTORIZE:scalar_only") == std::string::npos);
}

void test_keel_inst_rewriter_zero_dropped_debugloc() {
    llvm::LLVMContext ctx;
    llvm::Module mod("debugloc_audit", ctx);
    mod.addModuleFlag(llvm::Module::Warning, "Dwarf Version", 5);
    mod.addModuleFlag(llvm::Module::Warning, "Debug Info Version", llvm::DEBUG_METADATA_VERSION);

    llvm::DIBuilder dib(mod);
    llvm::DIFile* file = dib.createFile("src/pass_demo.keel", ".");
    llvm::DICompileUnit* cu = dib.createCompileUnit(
        llvm::dwarf::DW_LANG_C99, file, "keelc-0.3", false, "", 0);
    llvm::DISubroutineType* sub_ty = dib.createSubroutineType(dib.getOrCreateTypeArray({}));
    llvm::DISubprogram* sp = dib.createFunction(
        cu, "custom_pass_fn", "custom_pass_fn", file, 50, sub_ty, 50,
        llvm::DINode::FlagPrototyped, llvm::DISubprogram::SPFlagDefinition);

    auto* i32_ty = llvm::Type::getInt32Ty(ctx);
    auto* fn = llvm::Function::Create(
        llvm::FunctionType::get(i32_ty, {i32_ty}, false),
        llvm::Function::ExternalLinkage, "custom_pass_fn", mod);
    fn->setSubprogram(sp);

    llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", fn);
    llvm::IRBuilder<> b(entry);
    const llvm::DebugLoc loc52(llvm::DILocation::get(ctx, 52, 6, sp));
    const llvm::DebugLoc loc55(llvm::DILocation::get(ctx, 55, 6, sp));

    b.SetCurrentDebugLocation(loc52);
    auto* orig_add = llvm::cast<llvm::Instruction>(b.CreateAdd(fn->getArg(0), b.getInt32(1), "orig"));

    // Clear builder location to simulate a custom pass inserting without CurrentDebugLocation set:
    b.SetCurrentDebugLocation(llvm::DebugLoc());
    auto* repl_mul = llvm::BinaryOperator::CreateNSWMul(fn->getArg(0), b.getInt32(2), "repl", orig_add->getIterator());
    KeelInstRewriter::replace_preserving_debugloc(*orig_add, *repl_mul);

    auto* hoisted = llvm::BinaryOperator::CreateNSWAdd(repl_mul, b.getInt32(4), "hoist", entry);
    KeelInstRewriter::assign_hoisted_preheader_debugloc(*hoisted, loc55);
    assert(hoisted->getDebugLoc().getLine() == 55 && hoisted->getDebugLoc().getCol() == 0);

    auto* ret_inst = b.CreateRet(hoisted);
    KeelInstRewriter::assign_merged_branch_debugloc(*ret_inst, loc52, loc52);

    dib.finalize();
    assert(!llvm::verifyModule(mod));

    const auto clean_audit = audit_function_debugloc_preservation(*fn);
    assert(clean_audit.total_checked_instructions == 3);
    assert(clean_audit.dropped_debugloc_count == 0);

    // Inject one unguarded instruction without DebugLoc -> auditor MUST flag `dropped_debugloc_count == 1`!
    (void)llvm::BinaryOperator::CreateAdd(fn->getArg(0), b.getInt32(9), "unguarded_drop", ret_inst->getIterator());
    const auto dirty_audit = audit_function_debugloc_preservation(*fn);
    assert(dirty_audit.dropped_debugloc_count == 1);
}

void test_profile_hygiene_gate_chaos() {
    const std::string v1_cfg = compute_structural_cfg_hash({2, 1, 1, 0}, {"Handler::serve(Req)->Resp"});
    const std::string v2_cfg = compute_structural_cfg_hash({2, 2, 1, 1, 0}, {"Handler::serve(Req)->Resp"});
    assert(v1_cfg != v2_cfg);

    FunctionTelemetryProfile prof{};
    prof.function_symbol = "http::dispatch";
    prof.recorded_cfg_hash = v1_cfg;
    prof.total_entry_samples = 1000;
    prof.icall_sites = {{
        "src/http.keel:88:12",
        "Handler::serve(Req)->Resp",
        {{"FastJsonHandler::serve", 450}, {"XmlHandler::serve", 420}, {"Fallback::serve", 130}}
    }};

    // 1. Exact CFG match + N=1000 >= 256, p1=45%, p1+p2=87% >= 85% -> Dual ICP guard + Hot/Cold allowed!
    const auto exact_dec = evaluate_function_profile_hygiene(prof, v1_cfg, {"Handler::serve(Req)->Resp"});
    assert(exact_dec.verdict == ProfileGateVerdict::ExactMatchApplyFull);
    assert(exact_dec.allow_hot_cold_splitting);
    assert(exact_dec.warning_code.empty());
    assert(exact_dec.approved_icp_guards.size() == 1);
    assert(exact_dec.approved_icp_guards[0].kind == IcpGuardPlanKind::DualTargetGuard);

    // 2. Mutated CFG (`v2_cfg`) fed stale `v1_cfg` profile -> MUST forbid Hot/Cold split & emit `W_STALE_PROFILE`!
    const auto stale_dec = evaluate_function_profile_hygiene(prof, v2_cfg, {"Handler::serve(Req)->Resp"});
    assert(!stale_dec.allow_hot_cold_splitting);
    assert(stale_dec.warning_code == "W_STALE_PROFILE");
    assert(stale_dec.verdict == ProfileGateVerdict::FuzzyAnchorNoColdSplit);

    // 3. Sparse samples (N = 120 < 256) -> ICP guard strictly suppressed!
    prof.icall_sites[0].targets = {{"FastJsonHandler::serve", 110}, {"XmlHandler::serve", 10}};
    const auto sparse_dec = evaluate_function_profile_hygiene(prof, v1_cfg, {"Handler::serve(Req)->Resp"});
    assert(sparse_dec.approved_icp_guards.empty());
}

void test_bolt_ready_flags_and_sidecar_remap() {
    std::vector<std::string> elf_flags, darwin_flags;
    assert(append_bolt_ready_lld_flags("aarch64-unknown-linux-gnu", true, elf_flags));
    assert(elf_flags.size() == 1 && elf_flags[0] == "--emit-relocs");
    assert(!append_bolt_ready_lld_flags("aarch64-apple-macosx14.0", true, darwin_flags));
    assert(darwin_flags.empty());

    BoltOptimizeOptions bopts{};
    bopts.input_exe_path = "keel-out/bin/gateway";
    bopts.output_exe_path = "keel-out/bin/gateway.bolt";
    bopts.fdata_profile_path = "perf.fdata";
    bopts.arm_spe_prefetch_injection = true;
    const auto cmd = build_llvm_bolt_23_command(bopts);
    assert(std::find(cmd.begin(), cmd.end(), "-reorder-blocks=ext-tsp") != cmd.end());
    assert(std::find(cmd.begin(), cmd.end(), "-inject-prefetch") != cmd.end());

    const auto remapped = remap_obs_manifest_after_bolt(
        "orig_build_id_1234",
        {{"http::handle_keepalive", 0x402000, 0x402180, false}},
        {{"http::handle_keepalive", 0x402000, 0x401000, 0x4010c0, 0x480000, 0x480060}});
    assert(remapped.updated_build_id != "orig_build_id_1234");
    assert(remapped.updated_spans.size() == 2);
    assert(!remapped.updated_spans[0].is_cold_split_fragment && remapped.updated_spans[0].start_pc == 0x401000);
    assert(remapped.updated_spans[1].is_cold_split_fragment && remapped.updated_spans[1].start_pc == 0x480000);
}

} // namespace

int main() {
    test_inspect_remarks_json_and_ratchet();
    test_keel_inst_rewriter_zero_dropped_debugloc();
    test_profile_hygiene_gate_chaos();
    test_bolt_ready_flags_and_sidecar_remap();
    std::cout << "[RFC-0016] all Agent remarks, DebugLoc guard, profile hygiene gate, and BOLT tests passed.\n";
    return 0;
}
