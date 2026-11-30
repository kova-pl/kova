#include <cstdint>
#include <algorithm>
#include <cassert>
#include <iostream>
#include <memory>
#include <string>

#include "keel/codegen/llvm_thinlto_unwind.hpp"
#include "../src/codegen/llvm_thinlto_unwind.inc"

#include <llvm/Bitcode/BitcodeReader.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Linker/Linker.h>
#include <llvm/MC/TargetRegistry.h>
#include <llvm/Passes/OptimizationLevel.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/CodeGen.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Target/TargetMachine.h>
#include <llvm/Target/TargetOptions.h>
#include <llvm/TargetParser/Host.h>
#include <llvm/TargetParser/Triple.h>

namespace {

using namespace keel::codegen::thinlto;

void test_runtime_layer_and_libcall_guards() {
    assert(classify_runtime_source("src/runtime/rt_mem_arena.c") == RuntimeLayerKind::HotFatLtoKernel);
    assert(classify_runtime_source("src/runtime/rt_collections.c") == RuntimeLayerKind::HotFatLtoKernel);
    assert(classify_runtime_source("src/runtime/rt_stackless.c") == RuntimeLayerKind::HotFatLtoKernel);
    assert(classify_runtime_source("src/runtime/rt_io.c") == RuntimeLayerKind::ColdSystemNative);
    assert(classify_runtime_source("src/runtime/rt_sql.c") == RuntimeLayerKind::ColdSystemNative);
    assert(classify_runtime_source("src/runtime/rt_wasm_core.c") == RuntimeLayerKind::FreestandingLibcallBarrier);

    assert(is_late_libcall_hazard_symbol("memcpy"));
    assert(is_late_libcall_hazard_symbol("_memcpy"));
    assert(is_late_libcall_hazard_symbol("__divti3"));
    assert(!is_late_libcall_hazard_symbol("keel_rt_arena_alloc_fast"));
}

void test_thinlto_summary_bitcode_and_cross_c_abi_inlining() {
    llvm::LLVMContext ctx;
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* i64_ty = llvm::Type::getInt64Ty(ctx);

    // 1. Build simulated `rt_mem_arena.c` hot-kernel module (`keel_rt_arena_alloc_fast`).
    auto rt_mod = std::make_unique<llvm::Module>("keel_rt_hot", ctx);
    auto* alloc_ty = llvm::FunctionType::get(ptr_ty, {ptr_ty, i64_ty}, false);
    auto* rt_alloc = llvm::Function::Create(
        alloc_ty, llvm::Function::ExternalLinkage, "keel_rt_arena_alloc_fast", *rt_mod);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", rt_alloc);
        llvm::IRBuilder<> b(entry);
        llvm::Value* cur = b.CreateLoad(i64_ty, rt_alloc->getArg(0), "bump.cur");
        llvm::Value* next = b.CreateAdd(cur, rt_alloc->getArg(1), "bump.next", true, true);
        b.CreateStore(next, rt_alloc->getArg(0));
        b.CreateRet(b.CreateIntToPtr(cur, ptr_ty));
    }

    std::string rt_bc;
    assert(emit_thinlto_bitcode_with_summary(*rt_mod, rt_bc));
    auto parsed_idx = llvm::getModuleSummaryIndex(llvm::MemoryBufferRef(rt_bc, "keel_rt_hot.bc"));
    assert(static_cast<bool>(parsed_idx));
    assert((*parsed_idx)->getValueInfo(llvm::GlobalValue::getGUID("keel_rt_arena_alloc_fast")));

    // 2. Build Keel caller module invoking `keel_rt_arena_alloc_fast` across C-ABI boundary.
    llvm::Module user_mod("keel_user_app", ctx);
    auto* decl_alloc = llvm::Function::Create(
        alloc_ty, llvm::Function::ExternalLinkage, "keel_rt_arena_alloc_fast", user_mod);
    auto* bench_fn = llvm::Function::Create(
        llvm::FunctionType::get(ptr_ty, {ptr_ty}, false),
        llvm::Function::ExternalLinkage, "keel_bench_b2_request", user_mod);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", bench_fn);
        llvm::IRBuilder<> b(entry);
        b.CreateCall(decl_alloc, {bench_fn->getArg(0), b.getInt64(32)});
        llvm::Value* p2 = b.CreateCall(decl_alloc, {bench_fn->getArg(0), b.getInt64(64)});
        b.CreateRet(p2);
    }

    // Link hot runtime module (as ThinLTO backend import + internalize) and run O3 pipeline.
    assert(!llvm::Linker::linkModules(user_mod, std::move(rt_mod)));
    if (auto* imported = user_mod.getFunction("keel_rt_arena_alloc_fast")) {
        imported->setLinkage(llvm::Function::InternalLinkage);
    }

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
    pb.buildPerModuleDefaultPipeline(llvm::OptimizationLevel::O3).run(user_mod, mam);

    assert(!llvm::verifyModule(user_mod, &llvm::errs()));
    auto* opt_bench = user_mod.getFunction("keel_bench_b2_request");
    assert(opt_bench != nullptr);

    // Verify 100% cross-C-ABI inlining + bump-pointer allocation coalescing (zero remaining call!).
    unsigned remaining_calls = 0;
    for (const auto& bb : *opt_bench) {
        for (const auto& inst : bb) {
            if (llvm::isa<llvm::CallBase>(&inst)) {
                ++remaining_calls;
            }
        }
    }
    assert(remaining_calls == 0);
}

void test_lld_flags_and_compact_object_zero_eh_frame() {
    const auto elf_compact = build_embedded_lld_thinlto_and_unwind_flags(
        LinkObjectFormat::ELF, 3, RuntimeLinkTier::CompactRelease, "/tmp/keel-lto", true);
    assert(std::find(elf_compact.begin(), elf_compact.end(), "--eh-frame-hdr") == elf_compact.end());
    assert(std::find(elf_compact.begin(), elf_compact.end(), "--thinlto-cache-dir=/tmp/keel-lto") != elf_compact.end());
    assert(std::find(elf_compact.begin(), elf_compact.end(), "--compress-debug-sections=zstd") != elf_compact.end());

    const auto macho_debug = build_embedded_lld_thinlto_and_unwind_flags(
        LinkObjectFormat::MachO, 0, RuntimeLinkTier::StandardObservability, "/tmp/keel-lto", false);
    assert(std::find(macho_debug.begin(), macho_debug.end(), "-no_deduplicate") != macho_debug.end());
    assert(std::find(macho_debug.begin(), macho_debug.end(), "--thinlto-jobs=auto") == macho_debug.end());

    // Emit native machine-code object under CompactRelease policy and verify `.eh_frame == 0 B`!
    llvm::InitializeNativeTarget();
    llvm::InitializeNativeTargetAsmPrinter();

    const std::string triple_str = llvm::sys::getDefaultTargetTriple();
    const llvm::Triple tt(triple_str);
    std::string err;
    const llvm::Target* target = llvm::TargetRegistry::lookupTarget(tt, err);
    assert(target != nullptr);

    llvm::TargetOptions topts;
    std::unique_ptr<llvm::TargetMachine> tm(
        target->createTargetMachine(tt, "generic", "", topts, llvm::Reloc::PIC_));
    assert(tm != nullptr);

    llvm::LLVMContext ctx;
    llvm::Module mod("compact_b6_probe", ctx);
    mod.setTargetTriple(tt);
    mod.setDataLayout(tm->createDataLayout());

    auto* i32_ty = llvm::Type::getInt32Ty(ctx);
    auto* fn = llvm::Function::Create(
        llvm::FunctionType::get(i32_ty, {i32_ty}, false),
        llvm::Function::ExternalLinkage, "keel_b6_entry", mod);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", fn);
        llvm::IRBuilder<> b(entry);
        b.CreateRet(b.CreateAdd(fn->getArg(0), b.getInt32(7), "res", false, true));
    }

    apply_compact_unwind_ir_policy(mod, RuntimeLinkTier::CompactRelease, triple_str);
    assert(fn->hasFnAttribute(llvm::Attribute::NoUnwind));
    assert(!fn->hasFnAttribute(llvm::Attribute::UWTable));
    assert(fn->getFnAttribute("frame-pointer").getValueAsString() == "non-leaf");

    llvm::SmallVector<char, 4096> obj_bytes;
    llvm::raw_svector_ostream obj_os(obj_bytes);
    llvm::legacy::PassManager codegen_pm;
    const bool fail = tm->addPassesToEmitFile(
        codegen_pm, obj_os, nullptr, llvm::CodeGenFileType::ObjectFile);
    assert(!fail);
    codegen_pm.run(mod);

    const auto audit = audit_compact_binary_section_budget(
        llvm::MemoryBufferRef(llvm::StringRef(obj_bytes.data(), obj_bytes.size()), "b6.o"));
    if (!audit.within_budget) {
        std::cerr << "Compact budget audit failed: " << audit.diagnostic << "\n";
    }
    assert(audit.within_budget);
    assert(audit.eh_frame_bytes == 0);
    assert(audit.bss_bytes <= 16 * 1024);
}

} // namespace

int main() {
    test_runtime_layer_and_libcall_guards();
    test_thinlto_summary_bitcode_and_cross_c_abi_inlining();
    test_lld_flags_and_compact_object_zero_eh_frame();
    std::cout << "[RFC-0014] all hermetic FatLTO, ThinLTO inlining, and compact unwind tests passed.\n";
    return 0;
}
