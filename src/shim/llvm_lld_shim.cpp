#include "llvm_compile.h"
#include "keel/codegen/kir_backend.h"
#include "keel/shim/link_timings.hpp"

#include <lld/Common/Driver.h>
#include <llvm/ADT/SmallString.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/AsmParser/Parser.h>
#include <llvm/IR/DiagnosticInfo.h>
#include <llvm/IR/DiagnosticPrinter.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/MC/TargetRegistry.h>
#include <llvm/Object/ArchiveWriter.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/FileUtilities.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/Path.h>
#include <llvm/Support/Program.h>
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
#include <optional>
#include <string>
#include <utility>
#include <vector>

LLD_HAS_DRIVER(elf)
LLD_HAS_DRIVER(macho)
LLD_HAS_DRIVER(coff)
LLD_HAS_DRIVER(wasm)

namespace {

thread_local bool require_kir_materialization = false;

// LLD has a process-global context. Serialize link calls made through this shim.
std::mutex linker_mutex;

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

constexpr llvm::CodeGenOptLevel codegen_levels[] = {
    llvm::CodeGenOptLevel::None, llvm::CodeGenOptLevel::Less,
    llvm::CodeGenOptLevel::Default, llvm::CodeGenOptLevel::Aggressive,
};

std::unique_ptr<llvm::TargetMachine> create_target_machine(const llvm::Triple& triple,
    const KeelLlvmCompileConfig& cfg, std::string& diagnostic) {
    static const bool initialized = [] {
        llvm::InitializeAllTargetInfos();
        llvm::InitializeAllTargets();
        llvm::InitializeAllTargetMCs();
        llvm::InitializeAllAsmPrinters();
        llvm::InitializeAllAsmParsers();
        return true;
    }();
    (void)initialized;

    const auto* target = llvm::TargetRegistry::lookupTarget(triple, diagnostic);
    if (!target) return nullptr;
    auto machine = std::unique_ptr<llvm::TargetMachine>(target->createTargetMachine(
        triple, cfg.cpu ? cfg.cpu : "", cfg.features ? cfg.features : "", llvm::TargetOptions{},
        cfg.pic ? llvm::Reloc::PIC_ : llvm::Reloc::Static, std::nullopt, codegen_levels[cfg.opt_level]));
    if (!machine) diagnostic = "LLVM could not create a target machine";
    return machine;
}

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

}  // namespace

extern "C" const char* keel_llvm_executable_path(void) {
    static const auto executable = llvm::sys::fs::getMainExecutable(
        "keelc", reinterpret_cast<void*>(&keel_llvm_executable_path));
    return executable.c_str();
}

extern "C" const char* keel_llvm_executable_dir(void) {
    static const auto directory = llvm::sys::path::convert_to_slash(
        llvm::sys::path::parent_path(keel_llvm_executable_path()));
    return directory.c_str();
}

extern "C" const char* keel_llvm_configured_source_root(void) { return KEEL_SOURCE_ROOT; }

extern "C" const char* keel_llvm_configured_runtime_dir(void) { return KEEL_RT_BUILD_DIR; }

extern "C" const char* keel_llvm_configured_macos_sdk(void) {
#ifdef KEEL_MACOS_SDK_PATH
    return KEEL_MACOS_SDK_PATH;
#else
    return "";
#endif
}

extern "C" int64_t keel_llvm_uses_debug_crt(void) {
#if defined(KEEL_WIN_CRT_DEBUG) && KEEL_WIN_CRT_DEBUG
    return 1;
#else
    return 0;
#endif
}

int keel::shim::compile_llvm_ir(llvm::MemoryBufferRef input, const KeelLlvmCompileConfig& cfg,
                               const char* out_obj_path, llvm::raw_ostream& diagnostic_out) {
    auto fail = [&](const llvm::Twine& message) {
        diagnostic_out << message;
        return 1;
    };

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
    auto machine = create_target_machine(triple, cfg, diagnostic);
    if (!machine) return fail(diagnostic);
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

namespace {

#ifndef KEEL_LLVM_COMPILE_WORKER
#if defined(_WIN32)
#define KEEL_LLVM_COMPILE_WORKER "keel-llvm-compile-worker.exe"
#else
#define KEEL_LLVM_COMPILE_WORKER "keel-llvm-compile-worker"
#endif
#endif

std::string compile_worker_path() {
    const auto* directory = keel_llvm_executable_dir();
    if (*directory) {
        llvm::SmallString<256> sibling(directory);
        llvm::sys::path::append(sibling, llvm::sys::path::filename(KEEL_LLVM_COMPILE_WORKER));
        if (llvm::sys::fs::can_execute(sibling)) return std::string(sibling);
    }
    return KEEL_LLVM_COMPILE_WORKER;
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

int64_t validate_config(const char* ll_ptr, const KeelLlvmCompileConfig* cfg, const char* out_obj_path,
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
    return 0;
}

llvm::Triple describe_triple(const char* triple) {
    const bool use_host = !triple || !*triple;
    const auto name = use_host ? llvm::sys::getDefaultTargetTriple() :
        std::strcmp(triple, "wasm32-wasip2") == 0 ? "wasm32-unknown-wasip2" : triple;
    llvm::Triple target(llvm::Triple::normalize(name));
#ifdef KEEL_MACOS_PROGRAM_MIN_VERSION
    if (use_host) target.setOSName("macosx" KEEL_MACOS_PROGRAM_MIN_VERSION);
#endif
    return target;
}

}  // namespace

keel::shim::KirLinkTimings& keel::shim::last_link_timings() {
    static thread_local KirLinkTimings timings;
    return timings;
}

void keel_backend_require_kir_materialization() {
    require_kir_materialization = true;
}

bool keel::shim::take_kir_materialization_request() {
    return std::exchange(require_kir_materialization, false);
}

int64_t keel_llvm_write_archive(const char* output, int64_t count, const char* const* objects,
                                char* error, size_t capacity) {
    copy_diagnostic(error, capacity);
    if (!output || !*output || !objects || count <= 0)
        return fail(error, capacity, "a static library requires an output and at least one object");
    try {
        std::vector<llvm::NewArchiveMember> members;
        for (int64_t i = 0; i < count; ++i) {
            if (!objects[i]) return fail(error, capacity, "missing archive member path");
            auto member = llvm::NewArchiveMember::getFile(objects[i], true);
            if (!member) return fail(error, capacity, llvm::toString(member.takeError()));
            members.push_back(std::move(*member));
        }
        if (auto failure = llvm::writeArchive(output, members, llvm::SymtabWritingMode::NormalSymtab,
                                               members.front().detectKindFromObject(), true, false))
            return fail(error, capacity, llvm::toString(std::move(failure)));
        return 0;
    } catch (const std::exception& failure) {
        return fail(error, capacity, failure.what());
    }
}

int64_t keel_backend_last_timing_us(int64_t which) {
    const auto& timings = keel::shim::last_link_timings();
    switch (which) {
        case 0: return timings.kir_deserialize_us;
        case 1: return timings.llvm_lower_us;
        case 2: return timings.llvm_codegen_us;
        case 3: return timings.lld_link_us;
        case 4: return timings.cgu_total;
        case 5: return timings.cgu_hits;
        case 6: return timings.cgu_misses;
        case 7: return timings.kir_materialization_skipped;
        default: return 0;
    }
}

const char* keel_llvm_describe_target(const char* triple) {
    const auto target = describe_triple(triple);
    thread_local std::string description;
    std::string diagnostic;
    const KeelLlvmCompileConfig cfg{.version = KEEL_LLVM_COMPILE_CONFIG_VERSION, .pic = 1};
    if (const auto machine = create_target_machine(target, cfg, diagnostic)) {
        const auto layout = machine->createDataLayout();
        description = machine->getTargetTriple().str() + " " +
            std::to_string(layout.getPointerSizeInBits()) + " " + layout.getStringRepresentation();
    } else {
        description.clear();
    }
    return description.c_str();
}

int64_t keel_llvm_is_host_target(const char* triple) {
    const auto requested = describe_triple(triple);
    const auto host = describe_triple(nullptr);
    const auto desktop_darwin = [](const llvm::Triple& target) {
        return target.getOS() == llvm::Triple::Darwin || target.getOS() == llvm::Triple::MacOSX;
    };
    return requested.getArch() == host.getArch() &&
        (requested.getOS() == host.getOS() || (desktop_darwin(requested) && desktop_darwin(host))) &&
        (requested.getEnvironment() == llvm::Triple::UnknownEnvironment ||
         requested.getEnvironment() == host.getEnvironment()) &&
        (requested.getObjectFormat() == llvm::Triple::UnknownObjectFormat ||
         requested.getObjectFormat() == host.getObjectFormat());
}

int64_t keel_llvm_compile_ll_to_obj_in_process(const char* ll_ptr, size_t ll_len,
                                             const KeelLlvmCompileConfig* cfg, const char* out_obj_path,
                                             char* err_buf, size_t err_cap) {
    if (const auto status = validate_config(ll_ptr, cfg, out_obj_path, err_buf, err_cap)) return status;
    auto input = llvm::MemoryBuffer::getMemBufferCopy(llvm::StringRef(ll_ptr, ll_len), "seed.ll");
    std::string diagnostic;
    llvm::raw_string_ostream errors(diagnostic);
    const auto status = keel::shim::compile_llvm_ir(input->getMemBufferRef(), *cfg, out_obj_path, errors);
    copy_diagnostic(err_buf, err_cap, diagnostic);
    return status;
}

int64_t keel_llvm_compile_ll_to_obj(const char* ll_ptr, size_t ll_len,
                                  const KeelLlvmCompileConfig* cfg, const char* out_obj_path,
                                  char* err_buf, size_t err_cap) {
    if (const auto status = validate_config(ll_ptr, cfg, out_obj_path, err_buf, err_cap)) return status;

    llvm::SmallString<256> input_path, diagnostic_path;
    int fd;
    if (auto ec = llvm::sys::fs::createTemporaryFile("keel-llvm-input", "ll", fd, input_path))
        return fail(err_buf, err_cap, "cannot create LLVM worker input: " + ec.message());
    llvm::FileRemover input_file(input_path);
    llvm::raw_fd_ostream input(fd, /*shouldClose=*/true);
    input.write(ll_ptr, ll_len);
    input.close();
    if (input.has_error()) {
        const auto error = input.error();
        input.clear_error();
        return fail(err_buf, err_cap, "cannot write LLVM worker input: " + error.message());
    }
    if (auto ec = llvm::sys::fs::createTemporaryFile("keel-llvm-diagnostic", "txt", diagnostic_path))
        return fail(err_buf, err_cap, "cannot create LLVM worker diagnostic: " + ec.message());
    llvm::FileRemover diagnostic_file(diagnostic_path);

    const auto worker = compile_worker_path();
    const char flags[] = {
        static_cast<char>('0' + cfg->opt_level), static_cast<char>('0' + cfg->pic),
        static_cast<char>('0' + cfg->portable_seed_override), '\0',
    };
    const llvm::StringRef args[] = {
        worker, flags, cfg->target_triple ? cfg->target_triple : "", cfg->cpu ? cfg->cpu : "",
        cfg->features ? cfg->features : "", out_obj_path,
    };
    const std::optional<llvm::StringRef> redirects[] = {input_path.str(), "", diagnostic_path.str()};
    std::string error;
    const int rc = llvm::sys::ExecuteAndWait(worker, args, std::nullopt, redirects, 0, 0, &error);
    if (rc == 0) return 0;

    const auto diagnostic = llvm::MemoryBuffer::getFile(diagnostic_path);
    if (diagnostic && (*diagnostic)->getBufferSize() != 0)
        return fail(err_buf, err_cap, (*diagnostic)->getBuffer());
    if (!error.empty()) return fail(err_buf, err_cap, "LLVM compile worker: " + error);
    return fail(err_buf, err_cap, "LLVM compile worker exited with status " + std::to_string(rc));
}

int64_t kovar_llvm_compile_native_ll(const char* ll, const char* triple, const char* object,
                                     char* error, size_t capacity) {
    return keel_llvm_compile_native_ll(ll, triple, object, 0, error, capacity);
}

static KeelLlvmCompileConfig native_compile_config(const char* triple, int32_t opt_level) {
    return {
        .version = KEEL_LLVM_COMPILE_CONFIG_VERSION, .target_triple = triple,
        .cpu = nullptr, .features = nullptr, .opt_level = opt_level, .pic = 1, .portable_seed_override = 0,
    };
}

int64_t keel_llvm_compile_native_ll(const char* ll, const char* triple, const char* object,
                                    int32_t opt_level, char* error, size_t capacity) {
    const auto config = native_compile_config(triple, opt_level);
    return keel_llvm_compile_ll_to_obj(ll, ll ? std::strlen(ll) : 0, &config, object, error, capacity);
}

int64_t keel_llvm_compile_native_ll_in_process(const char* ll, const char* triple, const char* object,
                                               int32_t opt_level, char* error, size_t capacity) {
    const auto config = native_compile_config(triple, opt_level);
    return keel_llvm_compile_ll_to_obj_in_process(ll, ll ? std::strlen(ll) : 0, &config, object, error, capacity);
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

    std::lock_guard lock(linker_mutex);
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
