#include "keel/shim/llvm_lld_shim.h"

#include <lld/Common/Driver.h>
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
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Target/TargetMachine.h>
#include <llvm/TargetParser/Host.h>
#include <llvm/TargetParser/Triple.h>

#include <algorithm>
#include <array>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

LLD_HAS_DRIVER(elf)
LLD_HAS_DRIVER(macho)
LLD_HAS_DRIVER(coff)
LLD_HAS_DRIVER(wasm)

namespace {

// LLD has a process-global context and can also initialize the LLVM target
// registry for LTO. Serialize calls made through this shim.
std::mutex toolchain_mutex;

void copy_diagnostic(char* buf, size_t cap, llvm::StringRef message = {}) {
    if (!buf || cap == 0) return;
    const size_t count = std::min(cap - 1, message.size());
    if (count != 0) std::memcpy(buf, message.data(), count);
    buf[count] = '\0';
}

int64_t fail(char* buf, size_t cap, llvm::StringRef message) {
    copy_diagnostic(buf, cap, message);
    return 1;
}

void initialize_targets() {
    static const bool initialized = [] {
        llvm::InitializeAllTargetInfos();
        llvm::InitializeAllTargets();
        llvm::InitializeAllTargetMCs();
        llvm::InitializeAllAsmPrinters();
        llvm::InitializeAllAsmParsers();
        return true;
    }();
    (void)initialized;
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

enum Flavor { host, elf, macho, coff, wasm };

struct LinkDriver {
    const char* name;
    lld::DriverDef implementation;
};

constexpr std::array<LinkDriver, 4> drivers{{
    {"ld.lld", {lld::Gnu, &lld::elf::link}},
    {"ld64.lld", {lld::Darwin, &lld::macho::link}},
    {"lld-link", {lld::WinLink, &lld::coff::link}},
    {"wasm-ld", {lld::Wasm, &lld::wasm::link}},
}};

Flavor host_flavor() {
    const llvm::Triple triple(llvm::sys::getDefaultTargetTriple());
    if (triple.isOSBinFormatMachO()) return macho;
    if (triple.isOSBinFormatCOFF()) return coff;
    if (triple.isOSBinFormatWasm()) return wasm;
    return elf;
}

}  // namespace

int64_t keel_llvm_compile_ll_to_obj(const char* ll_ptr, size_t ll_len,
                                  const KeelLlvmCompileConfig* cfg, const char* out_obj_path,
                                  char* err_buf, size_t err_cap) {
    copy_diagnostic(err_buf, err_cap);
    if (!ll_ptr || !cfg || !out_obj_path || !*out_obj_path)
        return fail(err_buf, err_cap, "LLVM IR, compile config and object output path are required");
    if (cfg->version != KEEL_LLVM_COMPILE_CONFIG_VERSION)
        return fail(err_buf, err_cap, "unsupported LLVM compile config version");
    if (cfg->opt_level < 0 || cfg->opt_level > 3)
        return fail(err_buf, err_cap, "LLVM optimization level must be 0 through 3");
    if ((cfg->pic != 0 && cfg->pic != 1) ||
        (cfg->portable_seed_override != 0 && cfg->portable_seed_override != 1))
        return fail(err_buf, err_cap, "LLVM compile flags must be 0 or 1");

    std::lock_guard lock(toolchain_mutex);
    initialize_targets();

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

    auto input = llvm::MemoryBuffer::getMemBufferCopy(llvm::StringRef(ll_ptr, ll_len), "seed.ll");
    llvm::SMDiagnostic parse_error;
    auto module = llvm::parseAssembly(input->getMemBufferRef(), parse_error, context);
    if (!module) {
        parse_error.print("keel", errors);
        return fail(err_buf, err_cap, diagnostic);
    }

    const llvm::Triple triple(cfg->target_triple && *cfg->target_triple
                                  ? llvm::Triple::normalize(cfg->target_triple)
                                  : llvm::sys::getDefaultTargetTriple());
    const auto* target = llvm::TargetRegistry::lookupTarget(triple, diagnostic);
    if (!target) return fail(err_buf, err_cap, diagnostic);

    std::unique_ptr<llvm::TargetMachine> machine(target->createTargetMachine(
        triple, cfg->cpu ? cfg->cpu : "", cfg->features ? cfg->features : "", llvm::TargetOptions{},
        cfg->pic ? llvm::Reloc::PIC_ : llvm::Reloc::Static, std::nullopt, codegen_levels[cfg->opt_level]));
    if (!machine) return fail(err_buf, err_cap, "LLVM could not create a target machine");
    module->setTargetTriple(machine->getTargetTriple());
    if (cfg->portable_seed_override || module->getDataLayoutStr().empty())
        module->setDataLayout(machine->createDataLayout());

    if (llvm::verifyModule(*module, &errors)) return fail(err_buf, err_cap, diagnostic);
    run_passes(*module, *machine, cfg->opt_level);
    if (!diagnostic.empty()) return fail(err_buf, err_cap, diagnostic);

    llvm::SmallVector<char, 0> object;
    llvm::raw_svector_ostream object_stream(object);
    llvm::legacy::PassManager emitter;
    if (machine->addPassesToEmitFile(emitter, object_stream, nullptr, llvm::CodeGenFileType::ObjectFile))
        return fail(err_buf, err_cap, "LLVM target cannot emit an object file");
    emitter.run(*module);
    if (!diagnostic.empty()) return fail(err_buf, err_cap, diagnostic);

    int fd;
    if (auto ec = llvm::sys::fs::openFileForWrite(out_obj_path, fd))
        return fail(err_buf, err_cap, "cannot open object output: " + ec.message());
    llvm::raw_fd_ostream out(fd, /*shouldClose=*/true);
    out.write(object.data(), object.size());
    out.close();
    if (out.has_error()) {
        const auto error = out.error();
        out.clear_error();
        return fail(err_buf, err_cap, "cannot write object output: " + error.message());
    }
    return 0;
}

int64_t keel_lld_link(int32_t flavor, int32_t argc, const char* const* argv,
                      char* err_buf, size_t err_cap) {
    copy_diagnostic(err_buf, err_cap);
    if (flavor < host || flavor > wasm) return fail(err_buf, err_cap, "unknown LLD flavor");
    if (argc < 2 || !argv) return fail(err_buf, err_cap, "LLD requires a program name and arguments");
    if (std::find(argv, argv + argc, nullptr) != argv + argc)
        return fail(err_buf, err_cap, "LLD argument is NULL");

    const auto& driver = drivers[(flavor == host ? host_flavor() : flavor) - elf];
    std::vector<const char*> args(argv, argv + argc);
    args[0] = driver.name;

    std::lock_guard lock(toolchain_mutex);
    static bool can_run_again = true;
    if (!can_run_again) return fail(err_buf, err_cap, "LLD cannot run again after an internal failure");

    std::string stdout_text, stderr_text;
    llvm::raw_string_ostream out(stdout_text), errors(stderr_text);
    const auto result = lld::lldMain(args, out, errors, {driver.implementation});
    can_run_again = result.canRunAgain;
    if (result.retCode != 0 || !can_run_again) {
        // Some LLD drivers write errors to stdout.
        if (!stdout_text.empty() && !stderr_text.empty()) stderr_text += '\n';
        stderr_text += stdout_text;
        if (stderr_text.empty()) stderr_text = "embedded LLD failed";
        return fail(err_buf, err_cap, stderr_text);
    }
    return 0;
}
