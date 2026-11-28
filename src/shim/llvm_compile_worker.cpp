#include "keel/shim/llvm_lld_shim.h"

#include <llvm/ADT/SmallVector.h>
#include <llvm/AsmParser/Parser.h>
#include <llvm/IR/DiagnosticInfo.h>
#include <llvm/IR/DiagnosticPrinter.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/MC/TargetRegistry.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/ErrorHandling.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/InitLLVM.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Target/TargetMachine.h>
#include <llvm/TargetParser/Host.h>
#include <llvm/TargetParser/Triple.h>

#include <cstdio>
#include <cstdlib>
#include <memory>
#include <optional>
#include <string>

namespace {

int fail(const llvm::Twine& message) {
    llvm::errs() << message << '\n';
    return 1;
}

constexpr llvm::CodeGenOptLevel codegen_levels[] = {
    llvm::CodeGenOptLevel::None, llvm::CodeGenOptLevel::Less,
    llvm::CodeGenOptLevel::Default, llvm::CodeGenOptLevel::Aggressive,
};

void run_passes(llvm::Module& module, llvm::TargetMachine& machine, int32_t opt_level) {
    const llvm::OptimizationLevel levels[] = {
        llvm::OptimizationLevel::O0, llvm::OptimizationLevel::O1,
        llvm::OptimizationLevel::O2, llvm::OptimizationLevel::O3,
    };
    llvm::LoopAnalysisManager lam;
    llvm::FunctionAnalysisManager fam;
    llvm::CGSCCAnalysisManager cgam;
    llvm::ModuleAnalysisManager mam;
    llvm::PassBuilder builder(&machine);
    builder.registerLoopAnalyses(lam);
    builder.registerFunctionAnalyses(fam);
    builder.registerCGSCCAnalyses(cgam);
    builder.registerModuleAnalyses(mam);
    builder.crossRegisterProxies(lam, fam, cgam, mam);

    // Both LLVM 23 pipelines include CoroEarly, CoroSplit and CoroCleanup.
    auto pipeline = opt_level == 0 ? builder.buildO0DefaultPipeline(levels[0])
                                   : builder.buildPerModuleDefaultPipeline(levels[opt_level]);
    pipeline.run(module, mam);
}

int compile(llvm::MemoryBufferRef input, const KeelLlvmCompileConfig& cfg, const char* out_obj_path) {
    llvm::InitializeAllTargetInfos();
    llvm::InitializeAllTargets();
    llvm::InitializeAllTargetMCs();
    llvm::InitializeAllAsmPrinters();
    llvm::InitializeAllAsmParsers();

    std::string diagnostic;
    llvm::raw_string_ostream errors(diagnostic);
    llvm::LLVMContext context;
    context.setDiagnosticHandlerCallBack([](const llvm::DiagnosticInfo* info, void* opaque) {
        if (info->getSeverity() != llvm::DS_Error) return;
        auto& stream = *static_cast<llvm::raw_string_ostream*>(opaque);
        llvm::DiagnosticPrinterRawOStream printer(stream);
        info->print(printer);
        stream << '\n';
    }, &errors);

    llvm::SMDiagnostic parse_error;
    auto module = llvm::parseAssembly(input, parse_error, context);
    if (!module) {
        parse_error.print("keel", errors);
        return fail(diagnostic);
    }

    const llvm::Triple triple(cfg.target_triple && *cfg.target_triple
                                  ? llvm::Triple::normalize(cfg.target_triple)
                                  : llvm::sys::getDefaultTargetTriple());
    const auto* target = llvm::TargetRegistry::lookupTarget(triple, diagnostic);
    if (!target) return fail(diagnostic);

    std::unique_ptr<llvm::TargetMachine> machine(target->createTargetMachine(
        triple, cfg.cpu ? cfg.cpu : "", cfg.features ? cfg.features : "", llvm::TargetOptions{},
        cfg.pic ? llvm::Reloc::PIC_ : llvm::Reloc::Static, std::nullopt, codegen_levels[cfg.opt_level]));
    if (!machine) return fail("LLVM could not create a target machine");
    module->setTargetTriple(machine->getTargetTriple());
    if (cfg.portable_seed_override || module->getDataLayoutStr().empty())
        module->setDataLayout(machine->createDataLayout());

    if (llvm::verifyModule(*module, &errors)) return fail(diagnostic);
    run_passes(*module, *machine, cfg.opt_level);
    if (!diagnostic.empty()) return fail(diagnostic);

    llvm::SmallVector<char, 0> object;
    llvm::raw_svector_ostream object_stream(object);
    llvm::legacy::PassManager emitter;
    if (machine->addPassesToEmitFile(emitter, object_stream, nullptr, llvm::CodeGenFileType::ObjectFile))
        return fail("LLVM target cannot emit an object file");
    emitter.run(*module);
    if (!diagnostic.empty()) return fail(diagnostic);

    int fd;
    if (auto ec = llvm::sys::fs::openFileForWrite(out_obj_path, fd))
        return fail("cannot open object output: " + ec.message());
    llvm::raw_fd_ostream out(fd, /*shouldClose=*/true);
    out.write(object.data(), object.size());
    out.close();
    if (out.has_error()) {
        const auto error = out.error();
        out.clear_error();
        return fail("cannot write object output: " + error.message());
    }
    return 0;
}

}  // namespace

int main(int argc, const char** argv) {
    llvm::InitLLVM init(argc, argv);
    if (argc != 6) return fail("invalid LLVM compile worker arguments");
    const llvm::StringRef flags(argv[1]);
    if (flags.size() != 3 || flags[0] < '0' || flags[0] > '3' ||
        flags.find_first_not_of("01", 1) != llvm::StringRef::npos)
        return fail("invalid LLVM compile worker flags");
    const KeelLlvmCompileConfig cfg = {
        KEEL_LLVM_COMPILE_CONFIG_VERSION, argv[2], argv[3], argv[4],
        flags[0] - '0', flags[1] - '0', flags[2] - '0',
    };

    // LLVM's fatal handler cannot resume the compiler. Exit only this worker
    // after sending the reason through its redirected stderr.
    llvm::ScopedFatalErrorHandler fatal_error_handler([](void*, const char* reason, bool) {
        std::fprintf(stderr, "LLVM ERROR: %s\n", reason);
        std::fflush(stderr);
        std::_Exit(1);
    });

    const auto input = llvm::MemoryBuffer::getSTDIN();
    if (!input) return fail("cannot read LLVM worker input: " + input.getError().message());
    return compile(llvm::MemoryBufferRef((*input)->getBuffer(), "seed.ll"), cfg, argv[5]);
}
