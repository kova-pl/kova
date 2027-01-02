// verify_cmd: KOVA_CGU_JOBS=2 cmake --build build-perf3 --target kova -j 2 && KOVA_BIN=build-perf3/kova python3 -B tests/verify/perf3_llvm_opt/test_perf3.py && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && python3 -B scripts/audit_stage1_boundaries.py
#include "llvm_bridge.h"
#include "pir_lower_internal.h"
#include <string_view>
#include <lld/Common/Driver.h>
#include <llvm/ADT/STLExtras.h>
#include <llvm/ADT/StringMap.h>
#include <llvm/ADT/SmallString.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/AsmParser/Parser.h>
#include <llvm/BinaryFormat/Magic.h>
#include <llvm/Bitcode/BitcodeReader.h>
#include <llvm/Bitcode/BitcodeWriter.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/DiagnosticInfo.h>
#include <llvm/IR/DiagnosticPrinter.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/MC/TargetRegistry.h>
#ifdef _WIN32
#include <llvm/Option/ArgList.h>
#include <llvm/Option/OptTable.h>
#endif
#include <llvm/Support/CommandLine.h>
#include <llvm/Support/CrashRecoveryContext.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/InitLLVM.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/Path.h>
#include <llvm/Support/Process.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Target/TargetMachine.h>
#include <llvm/TargetParser/Host.h>
#include <llvm/TargetParser/Triple.h>
#include <llvm/AsmParser/SlotMapping.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/Object/Archive.h>
#include <llvm/Object/ArchiveWriter.h>
#include <llvm/Object/Wasm.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/Compression.h>
#include <llvm/Support/JSON.h>
#include <llvm/Transforms/Instrumentation/AddressSanitizer.h>
#include <llvm/Transforms/Instrumentation/ThreadSanitizer.h>
#include <llvm/Transforms/IPO/GlobalDCE.h>
#include <llvm/Transforms/IPO/MergeFunctions.h>
#include <llvm/Transforms/IPO/ThinLTOBitcodeWriter.h>
#include <llvm/Transforms/Instrumentation/PGOInstrumentation.h>
#include <llvm/Transforms/Utils/AssignGUID.h>
#include <llvm/Transforms/Utils/CanonicalizeAliases.h>
#include <llvm/Transforms/Utils/Cloning.h>
#include <llvm/Transforms/Utils/NameAnonGlobals.h>
#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <initializer_list>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <system_error>
#include <utility>
#include <vector>
#include <llvm/Config/llvm-config.h>
#ifdef _WIN32
#include <llvm/Support/ConvertUTF.h>
#include <process.h>
#include <windows.h>
#else
#include <pthread.h>
#include <unistd.h>
#endif
LLD_HAS_DRIVER(wasm)
#if defined(__APPLE__)
LLD_HAS_DRIVER(macho)
extern "C" bool kova_macho_stack(const char*, const char* const*, size_t);
#elif defined(_WIN32)
LLD_HAS_DRIVER(coff)
// lldCOFF provides this table, but SDKs do not install COFF/Driver.h.
namespace lld::coff {
class COFFOptTable : public llvm::opt::GenericOptTable {
public:
    COFFOptTable();
};
}
#else
LLD_HAS_DRIVER(elf)
#endif
struct kova_llvm_bridge_cgu {
    enum class State { Created, Loaded, Optimized, Finished };
    State state = State::Created;
    bool thin_lto = false;
    std::string triple;
    std::string data_layout;
    std::string split_dwarf_name;
    std::string cpu_profile;
    std::string llvm_error;
    const CAbiPlanV1* c_abi_plan = nullptr;
    // Reverse member order releases the module, context, then target machine.
    std::unique_ptr<llvm::TargetMachine> machine;
    llvm::LLVMContext context;
    std::unique_ptr<llvm::Module> module;
};
namespace {
using Status = kova_llvm_bridge_status;
using Error = kova_llvm_bridge_error;
using State = kova_llvm_bridge_cgu::State;

constexpr int worker_status_base = 64;
#ifdef _WIN32
constexpr char worker_command[] = "__internal_llvm_worker";
#endif
constexpr lld::Flavor native_flavor =
#if defined(__APPLE__)
    lld::Darwin;
#elif defined(_WIN32)
    lld::WinLink;
#else
    lld::Gnu;
#endif

Status fail(Error* error, Status status, llvm::StringRef message) noexcept {
    if (error) {
        const auto prefix = message.take_front(sizeof(error->message) - 1);
        if (!prefix.empty())
            std::memcpy(error->message, prefix.data(), prefix.size());
        error->message[prefix.size()] = '\0';
    }
    return status;
}

template <typename Call>
Status call_bridge(Error* error, Call call) noexcept {
    if (error)
        error->message[0] = '\0';
    try {
        return call();
    } catch (const std::exception& exception) {
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, exception.what());
    } catch (...) {
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "unexpected LLVM bridge exception");
    }
}

template <typename Fn>
Status run_with_worker_stack(Fn fn) {
    constexpr size_t minimum_stack = 8 * 1024 * 1024;
#ifdef _WIN32
    struct Task {
        Fn& fn;
        Status status = KOVA_LLVM_BRIDGE_INTERNAL_ERROR;
        std::exception_ptr error;
    } task{fn, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, {}};
    const auto entry = [](void* ptr) -> unsigned {
        auto& work = *static_cast<Task*>(ptr);
        try {
            work.status = work.fn();
        } catch (...) {
            work.error = std::current_exception();
        }
        return 0;
    };
    const uintptr_t thread = _beginthreadex(nullptr, static_cast<unsigned>(minimum_stack), entry, &task, 0, nullptr);
    if (!thread)
        throw std::system_error(errno, std::system_category(), "create LLVM thread with an 8 MiB stack");
    if (::WaitForSingleObject(reinterpret_cast<HANDLE>(thread), INFINITE) != WAIT_OBJECT_0) {
        const auto code = ::GetLastError();
        ::CloseHandle(reinterpret_cast<HANDLE>(thread));
        throw std::system_error(static_cast<int>(code), std::system_category(), "wait for LLVM thread");
    }
    ::CloseHandle(reinterpret_cast<HANDLE>(thread));
    if (task.error)
        std::rethrow_exception(task.error);
    return task.status;
#else
#ifdef __APPLE__
    if (::pthread_get_stacksize_np(::pthread_self()) >= minimum_stack)
        return fn();
#elif defined(__linux__)
    pthread_attr_t current;
    if (::pthread_getattr_np(::pthread_self(), &current) == 0) {
        size_t size = 0;
        ::pthread_attr_getstacksize(&current, &size);
        ::pthread_attr_destroy(&current);
        if (size >= minimum_stack)
            return fn();
    }
#endif
    struct Task {
        Fn& fn;
        Status status = KOVA_LLVM_BRIDGE_INTERNAL_ERROR;
        std::exception_ptr error;
    } task{fn, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, {}};
    pthread_attr_t attr;
    int rc = ::pthread_attr_init(&attr);
    if (rc != 0)
        throw std::system_error(rc, std::generic_category(), "pthread_attr_init");
    rc = ::pthread_attr_setstacksize(&attr, minimum_stack);
    pthread_t thread;
    if (rc == 0) {
        rc = ::pthread_create(&thread, &attr, [](void* ptr) -> void* {
            auto& work = *static_cast<Task*>(ptr);
            try {
                work.status = work.fn();
            } catch (...) {
                work.error = std::current_exception();
            }
            return nullptr;
        }, &task);
    }
    ::pthread_attr_destroy(&attr);
    if (rc != 0)
        throw std::system_error(rc, std::generic_category(), "create LLVM thread with an 8 MiB stack");
    ::pthread_join(thread, nullptr);
    if (task.error)
        std::rethrow_exception(task.error);
    return task.status;
#endif
}

bool nonempty(const char* text) {
    return text && *text;
}

bool has_loaded_module(State state) {
    return state == State::Loaded || state == State::Optimized;
}

Status copy_output(llvm::StringRef value, char* buf, size_t cap, Error* error) {
    if (!buf || value.size() >= cap)
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "output buffer is missing or too small");
    std::memcpy(buf, value.data(), value.size());
    buf[value.size()] = '\0';
    return KOVA_LLVM_BRIDGE_OK;
}

bool matches_split_dwarf(const llvm::Module& module, llvm::StringRef published_name) {
    bool has_debug_unit = false;
    for (const auto* unit : module.debug_compile_units()) {
        if (unit->getEmissionKind() == llvm::DICompileUnit::NoDebug)
            continue;
        if (unit->getSplitDebugFilename() != published_name)
            return false;
        has_debug_unit = true;
    }
    return has_debug_unit;
}

Status verify_loaded_module(kova_llvm_bridge_cgu& cgu, llvm::Module& module, Error* error) {
    const auto& triple = cgu.machine->getTargetTriple();
    const auto& ir_triple = module.getTargetTriple();
    if (!ir_triple.str().empty() && llvm::Triple(llvm::Triple::normalize(ir_triple.str())) != triple)
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, "IR target triple differs from the CGU triple");
    if (module.getDataLayout() != cgu.machine->createDataLayout())
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, "IR data layout differs from the CGU data layout");
    module.setTargetTriple(triple);
    for (auto& fn : module) {
        if (fn.isDeclaration()) continue;
        if (!fn.hasFnAttribute("target-cpu"))
            fn.addFnAttr("target-cpu", cgu.machine->getTargetCPU());
        if (!fn.hasFnAttribute("target-features"))
            fn.addFnAttr("target-features", cgu.machine->getTargetFeatureString());
    }
    std::string message;
    llvm::raw_string_ostream diagnostics(message);
    if (llvm::verifyModule(module, &diagnostics))
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, message);
    if (!cgu.llvm_error.empty())
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, cgu.llvm_error);
    if (!cgu.split_dwarf_name.empty() && !matches_split_dwarf(module, cgu.split_dwarf_name))
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR,
                    "IR split DWARF metadata must specify the configured published name");
    return KOVA_LLVM_BRIDGE_OK;
}

void initialize_targets() {
    static const bool initialized = [] {
        llvm::InitializeNativeTarget();
        llvm::InitializeNativeTargetAsmPrinter();
        llvm::InitializeNativeTargetAsmParser();
#define KOVA_ARCH_STR_(x) #x
#define KOVA_ARCH_STR(x) KOVA_ARCH_STR_(x)
        constexpr std::string_view native_arch = KOVA_ARCH_STR(LLVM_NATIVE_ARCH);
#define LLVM_TARGET(Name) if constexpr (std::string_view(#Name) != native_arch && \
            (std::string_view(#Name) == "AArch64" || std::string_view(#Name) == "X86")) { \
            LLVMInitialize##Name##TargetInfo(); LLVMInitialize##Name##Target(); \
            LLVMInitialize##Name##TargetMC(); LLVMInitialize##Name##AsmPrinter(); }
#include <llvm/Config/Targets.def>
#undef KOVA_ARCH_STR_
#undef KOVA_ARCH_STR
#ifdef KOVA_LLVM_BRIDGE_HAS_WASM
        LLVMInitializeWebAssemblyTargetInfo();
        LLVMInitializeWebAssemblyTarget();
        LLVMInitializeWebAssemblyTargetMC();
        LLVMInitializeWebAssemblyAsmPrinter();
        LLVMInitializeWebAssemblyAsmParser();
#endif
        return true;
    }();
    (void)initialized;
}

const std::string& host_cpu_features() {
    static const auto features = [] {
        std::vector<std::string> flags;
        for (const auto& feature : llvm::sys::getHostCPUFeatures())
            flags.push_back((feature.getValue() ? "+" : "-") + feature.getKey().str());
        std::sort(flags.begin(), flags.end());
        std::string result;
        for (const auto& flag : flags) {
            if (!result.empty()) result += ',';
            result += flag;
        }
        return result;
    }();
    return features;
}

llvm::Triple host_triple() {
    llvm::Triple triple(llvm::Triple::normalize(llvm::sys::getDefaultTargetTriple()));
#ifdef KOVA_MACOS_DEPLOYMENT_TARGET
    triple.setOSName("macosx" KOVA_MACOS_DEPLOYMENT_TARGET);
#endif
    return triple;
}

Status resolve_target(const kova_llvm_bridge_target& target, llvm::Triple& triple, Error* error) {
    switch (target.kind) {
    case KOVA_LLVM_BRIDGE_NATIVE:
        triple = nonempty(target.triple) ? llvm::Triple(llvm::Triple::normalize(target.triple))
                                        : host_triple();
        if (triple.getArch() != llvm::Triple::UnknownArch && !triple.isWasm() &&
            !triple.isOSBinFormatWasm())
            return KOVA_LLVM_BRIDGE_OK;
        return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "expected a native target triple");
    case KOVA_LLVM_BRIDGE_WASM32:
    case KOVA_LLVM_BRIDGE_WASM64: {
        if (!nonempty(target.triple))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "Wasm requires an explicit triple");
        triple = llvm::Triple(llvm::Triple::normalize(target.triple));
        const auto arch = target.kind == KOVA_LLVM_BRIDGE_WASM32 ? llvm::Triple::wasm32
                                                               : llvm::Triple::wasm64;
        if (triple.getArch() == arch && triple.isOSBinFormatWasm())
            return KOVA_LLVM_BRIDGE_OK;
        return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET,
                    "Wasm triple does not match the selected pointer width and object format");
    }
    default:
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "unknown target kind");
    }
}

llvm::CodeGenOptLevel machine_opt_level(uint32_t level) {
    if (level == 0) return llvm::CodeGenOptLevel::None;
    if (level == 3) return llvm::CodeGenOptLevel::Aggressive;
    return llvm::CodeGenOptLevel::Default;
}

void capture_llvm_error(const llvm::DiagnosticInfo* info, void* data) {
    auto& message = *static_cast<std::string*>(data);
    if (info->getSeverity() == llvm::DS_Error && message.empty()) {
        llvm::raw_string_ostream stream(message);
        llvm::DiagnosticPrinterRawOStream printer(stream);
        info->print(printer);
    }
}

class VectorizationRemarkHandler final : public llvm::DiagnosticHandler {
public:
    explicit VectorizationRemarkHandler(std::string& error) : error_(error) {}

    bool handleDiagnostics(const llvm::DiagnosticInfo& info) override {
        if (info.getSeverity() == llvm::DS_Error && error_.empty()) {
            llvm::raw_string_ostream stream(error_);
            llvm::DiagnosticPrinterRawOStream printer(stream);
            info.print(printer);
        }
        if (const auto* remark = llvm::dyn_cast<llvm::DiagnosticInfoOptimizationBase>(&info))
            handle_remark(*remark);
        return true;
    }

    using llvm::DiagnosticHandler::isAnyRemarkEnabled;
    bool isAnyRemarkEnabled() const override { return true; }
    bool isPassedOptRemarkEnabled(llvm::StringRef pass) const override { return is_vec_pass(pass); }
    bool isMissedOptRemarkEnabled(llvm::StringRef pass) const override { return is_vec_pass(pass); }
    bool isAnalysisRemarkEnabled(llvm::StringRef pass) const override { return pass == "loop-vectorize"; }

private:
    struct AnalysisScope {
        const llvm::Function* fn = nullptr;
        const llvm::BasicBlock* region = nullptr;
        std::string path;
        unsigned line = 0;

        bool matches(const AnalysisScope& other) const {
            if (!fn || fn != other.fn) return false;
            if (region && region == other.region) return true;
            return line != 0 && line == other.line && path == other.path;
        }
    };

    static AnalysisScope scope_of(const llvm::DiagnosticInfoOptimizationBase& remark) {
        AnalysisScope scope{&remark.getFunction(), nullptr, {}, 0};
        if (const auto* ir_remark = llvm::dyn_cast<llvm::DiagnosticInfoIROptimization>(&remark))
            scope.region = ir_remark->getCodeRegion();
        if (const auto loc = remark.getLocation(); loc.isValid()) {
            scope.path = loc.getAbsolutePath();
            scope.line = loc.getLine();
        }
        return scope;
    }

    static bool is_vec_pass(llvm::StringRef pass) { return pass == "loop-vectorize" || pass == "slp-vectorize"; }

    void handle_remark(const llvm::DiagnosticInfoOptimizationBase& remark) {
        const auto pass = remark.getPassName();
        if (!is_vec_pass(pass)) return;
        const auto kind = remark.getKind();
        const auto scope = scope_of(remark);
        if (kind == llvm::DK_OptimizationRemarkAnalysis || kind == llvm::DK_OptimizationRemarkAnalysisFPCommute ||
            kind == llvm::DK_OptimizationRemarkAnalysisAliasing) {
            if (pass == "loop-vectorize") {
                last_analysis_ = remark.getMsg();
                last_analysis_scope_ = scope;
            }
            return;
        }
        if (kind != llvm::DK_OptimizationRemark && kind != llvm::DK_OptimizationRemarkMissed) return;
        const auto loc = remark.getLocation();
        if (loc.isValid()) llvm::errs() << loc.getAbsolutePath() << ':' << loc.getLine();
        else llvm::errs() << remark.getFunction().getName();
        llvm::errs() << ": vec-remark: ";
        if (kind == llvm::DK_OptimizationRemark) {
            if (pass == "loop-vectorize") {
                last_analysis_.clear();
                last_analysis_scope_ = {};
            }
            llvm::errs() << "vectorized: " << remark.getMsg() << '\n';
            return;
        }
        std::string msg = remark.getMsg();
        if (pass == "loop-vectorize" && msg == "loop not vectorized" &&
            !last_analysis_.empty() && last_analysis_scope_.matches(scope))
            msg = last_analysis_;
        if (pass == "loop-vectorize") {
            last_analysis_.clear();
            last_analysis_scope_ = {};
        }
        llvm::errs() << "missed: " << missed_guidance(msg) << '\n';
    }

    static std::string missed_guidance(llvm::StringRef msg) {
        if (msg.contains_insensitive("keel_trap") || msg.contains_insensitive("overflow") ||
            msg.contains_insensitive("nsw") || msg.contains_insensitive("nuw") || msg.contains_insensitive("trap"))
            return "overflow check -> use wrapping_add or std.simd";
        if (msg.contains_insensitive("bounds") || msg.contains_insensitive("slice") ||
            msg.contains_insensitive("out of bounds"))
            return "bounds check -> prove bound <= slice.len()";
        std::string reason = msg.trim().str();
        if (const auto end = reason.find('\n'); end != std::string::npos) reason.resize(end);
        if (reason.size() > 240) { reason.resize(240); reason += "..."; }
        return reason;
    }

    std::string& error_;
    std::string last_analysis_;
    AnalysisScope last_analysis_scope_;
};

// raw_fd_ostream treats unhandled write failures as fatal in its destructor.
class ObjectOutput : public llvm::raw_fd_ostream {
public:
    explicit ObjectOutput(int fd) : raw_fd_ostream(fd, /*shouldClose=*/false), fd_(fd) {}

    ~ObjectOutput() override {
        if (fd_ >= 0)
            finish();
        clear_error();
    }

    std::error_code finish() {
        flush();
        const auto close_error = llvm::sys::Process::SafelyCloseFileDescriptor(std::exchange(fd_, -1));
        return has_error() ? error() : close_error;
    }

private:
    int fd_;
};

template <typename Write>
Status write_output_file(llvm::StringRef path, Write write, Error* error) {
    int fd;
    if (const auto ec = llvm::sys::fs::openFileForWrite(path, fd))
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot open " + path.str() + ": " + ec.message());
    ObjectOutput output(fd);
    write(output);
    if (const auto ec = output.finish())
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot write " + path.str() + ": " + ec.message());
    return KOVA_LLVM_BRIDGE_OK;
}

auto native_link() {
#if defined(__APPLE__)
    return &lld::macho::link;
#elif defined(_WIN32)
    return &lld::coff::link;
#else
    return &lld::elf::link;
#endif
}

Status emit_object_direct(kova_llvm_bridge_cgu& cgu, const char* path, const char* dwo_path, Error* error) {
    int fd;
    const auto open_error = llvm::sys::fs::openFileForWrite(path, fd);
    if (open_error)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot open object output: " + open_error.message());
    ObjectOutput object(fd);
    std::optional<ObjectOutput> sidecar;
    if (dwo_path) {
        // A new object path may now also exist under a different spelling.
        if (llvm::sys::fs::equivalent(path, dwo_path))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "object and split DWARF outputs must be distinct");
        const auto dwo_open_error = llvm::sys::fs::openFileForWrite(dwo_path, fd);
        if (dwo_open_error)
            return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR,
                        "cannot open split DWARF output: " + dwo_open_error.message());
        sidecar.emplace(fd);
    }

    {
        llvm::legacy::PassManager passes;
        if (cgu.machine->addPassesToEmitFile(passes, object, sidecar ? &*sidecar : nullptr,
                                             llvm::CodeGenFileType::ObjectFile, /*DisableVerify=*/true))
            return fail(error, KOVA_LLVM_BRIDGE_EMIT_FAILED, "LLVM target cannot emit an object file");
        passes.run(*cgu.module);
    }
    const auto object_error = object.finish();
    const auto dwo_error = sidecar ? sidecar->finish() : std::error_code{};
    if (object_error)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot write object output: " + object_error.message());
    if (dwo_error)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot write split DWARF output: " + dwo_error.message());
    if (!cgu.llvm_error.empty())
        return fail(error, KOVA_LLVM_BRIDGE_EMIT_FAILED, cgu.llvm_error);
    return KOVA_LLVM_BRIDGE_OK;
}

bool one_of(llvm::StringRef arg, std::initializer_list<llvm::StringRef> options) {
    return llvm::is_contained(options, arg);
}

bool overrides_link_selection(llvm::StringRef arg, lld::Flavor flavor,
                              kova_llvm_bridge_link_kind kind) {
    // Missing response files remain unexpanded. Mach-O also accepts literal
    // dyld paths beginning with @ as linker option values.
    if (arg.starts_with('@')) {
        if (flavor != lld::Darwin ||
            !(arg.starts_with("@rpath/") || arg.starts_with("@loader_path/") ||
              arg.starts_with("@executable_path/")))
            return true;
        llvm::sys::fs::file_status status;
        return llvm::sys::fs::status(arg.drop_front(), status) != std::errc::no_such_file_or_directory;
    }
    if (flavor == lld::WinLink) {
        if (!arg.consume_front("/") && !arg.consume_front("-"))
            return false;
        const auto spelling = arg.split(':').first.lower();
        return one_of(spelling, {"machine", "out", "dll", "lib", "help", "?", "-version",
                                 "-help", "lldemit", "lldmingw", "thinlto-index-only"});
    }
    if (!arg.starts_with('-'))
        return false;

    const auto option = arg.split('=').first;
    if (one_of(option, {"-o", "--output", "-flavor", "--flavor", "--help", "-help",
                        "--help-hidden", "-help-hidden", "--version", "-version", "--lto-emit-llvm", "--"}))
        return true;
    if (flavor == lld::Darwin) {
        return option.ends_with("_version_min") ||
               one_of(option, {"-arch", "-platform_version", "-sdk_version", "-no_arch_warnings",
                               "-execute", "-dylib", "-dynamiclib", "-bundle", "-dylinker",
                               "-preload", "-object", "-r", "-kext", "-static", "-version_details"});
    }
    auto spelling = arg;
    spelling.consume_front("-");
    spelling.consume_front("-");
    // GNU-style drivers accept both single- and double-dash long options.
    const auto name = spelling.split('=').first;
    const auto plugin_mode = spelling.consume_front("plugin-opt=") ? spelling.split('=').first : "";
    // LLD's ELF parser recognizes this long option before trying the joined -o form.
    const bool joined_output = option.starts_with("-o") &&
                               !(flavor == lld::Gnu && name == "orphan-handling");
    return one_of(name, {"output", "oformat", "shared", "Bshareable", "r", "relocatable",
                            "m", "EB", "EL", "lto-emit-asm", "lto-emit-llvm", "thinlto-index-only", "V", "v"}) ||
           one_of(plugin_mode, {"emit-asm", "emit-llvm", "thinlto-index-only"}) ||
           (kind != KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE &&
            one_of(name, {"pic-executable", "pie", "no-pie"})) ||
           (option.starts_with("-m") && !option.starts_with("-mllvm")) || joined_output;
}

std::string linker_path(llvm::StringRef path) {
    // Keep output names literal through LLD response expansion and stream handling.
    return path.starts_with('@') || path == "-" ? "./" + path.str() : path.str();
}

llvm::cl::TokenizerCallback response_tokenizer(llvm::ArrayRef<const char*> args, lld::Flavor flavor) {
    if (flavor == lld::WinLink)
        return llvm::cl::TokenizeWindowsCommandLine;
    if (flavor != lld::Darwin) {
        for (const char* arg : llvm::reverse(args)) {
            const llvm::StringRef spelling(arg);
            if (one_of(spelling, {"--rsp-quoting=windows", "-rsp-quoting=windows"}))
                return llvm::cl::TokenizeWindowsCommandLine;
            if (one_of(spelling, {"--rsp-quoting=posix", "-rsp-quoting=posix"}))
                return llvm::cl::TokenizeGNUCommandLine;
        }
#if defined(_WIN32)
        return llvm::cl::TokenizeWindowsCommandLine;
#endif
    }
    return llvm::cl::TokenizeGNUCommandLine;
}

Status run_linker(const kova_llvm_bridge_link_options& options, lld::Flavor flavor,
                  const std::vector<std::string>& selection, Error* error) {
    llvm::SmallVector<const char*, 32> inputs(options.arguments, options.arguments + options.argument_count);
    if (llvm::any_of(inputs, [](const char* arg) { return !nonempty(arg); }))
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "link arguments must be nonempty");
    static const bool profile_link = [] {
        const char* v = std::getenv("KOVA_LINK_PROFILE");
        return v && v[0] == '1' && v[1] == '\0';
    }();
    const auto t0 = profile_link ? std::chrono::steady_clock::now() : std::chrono::steady_clock::time_point{};
    // Validate the flattened arguments and pass that same sequence to LLD.
    llvm::BumpPtrAllocator response_storage;
    const bool has_response = llvm::any_of(inputs, [](const char* arg) { return arg[0] == '@'; });
    if (has_response) {
        llvm::cl::ExpansionContext response(response_storage, response_tokenizer(inputs, flavor));
        if (auto expansion_error = response.expandResponseFiles(inputs))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, llvm::toString(std::move(expansion_error)));
    }
    if (inputs.empty())
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "link requires linker inputs");

    std::vector<std::string> owned_static_args;
    llvm::SmallVector<const char*, 32> argv;
    for (const auto& arg : selection)
        argv.push_back(arg.c_str());
    for (const auto* arg : inputs) {
        if (!nonempty(arg))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "link arguments must be nonempty");
        if (overrides_link_selection(arg, flavor, options.kind))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT,
                        "link argument overrides bridge selections: " + std::string(arg));
        argv.push_back(arg);
    }
    // Translate the glibc link plan emitted by the checked-in bootstrap seed.
    if (const char* static_sysroot = std::getenv("KOVA_BOOTSTRAP_LEGACY_SYSROOT");
        flavor == lld::Gnu && options.kind == KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE && nonempty(static_sysroot) &&
        !llvm::is_contained(inputs, llvm::StringRef("-Bstatic")) &&
        !llvm::is_contained(inputs, llvm::StringRef("-static"))) {
        const std::string sysroot(static_sysroot);
        owned_static_args = {sysroot + "/crt1.o", sysroot + "/crti.o", "-L" + sysroot, sysroot + "/crtn.o"};
        argv.resize(selection.size());
        argv.append({"-Bstatic", "--no-dynamic-linker", "-z", "stack-size=33554432",
                     owned_static_args[0].c_str(), owned_static_args[1].c_str(),
                     owned_static_args[2].c_str()});
        for (size_t i = 0; i < inputs.size(); ++i) {
            const llvm::StringRef a(inputs[i]);
            if (a == "-pie" || a == "-lgcc" || a == "-ldl") continue;
            if (a == "-dynamic-linker" || a == "--dynamic-linker") { ++i; continue; }
            if (a.starts_with("-L/usr/lib") || a.starts_with("-L/lib")) continue;
            const auto base = llvm::sys::path::filename(a);
            if (base == "Scrt1.o" || base == "crt1.o" || base == "crti.o" || base == "crtn.o")
                continue;
            argv.push_back(inputs[i]);
        }
        argv.append({"-lc", owned_static_args[3].c_str()});
    }

    // Run LLD directly in-process; Stage-1 owns subprocess isolation via posix_spawn/CreateProcess.
    llvm::sys::fs::file_status before, after;
    const bool coff = flavor == lld::WinLink;
    const bool had_output = coff && !llvm::sys::fs::status(options.output_path, before);
    llvm::SmallString<256> coff_implib_path;
    bool had_implib = false;
    if (coff) {
        coff_implib_path = options.output_path;
        llvm::sys::path::replace_extension(coff_implib_path, ".lib");
        llvm::sys::fs::file_status implib_status;
        had_implib = !llvm::sys::fs::status(coff_implib_path, implib_status);
    }
    const auto t_lld_start = profile_link ? std::chrono::steady_clock::now() : std::chrono::steady_clock::time_point{};
    const auto driver = flavor == lld::Wasm ? &lld::wasm::link : native_link();
    bool ok = false;
    std::string lld_diag;
    {
        static std::mutex lld_mutex;
        static bool lld_can_run_again = true;
        std::lock_guard<std::mutex> lock(lld_mutex);
        if (!lld_can_run_again)
            return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR,
                        "lld_poisoned: in-process LLD state cannot be reused after a prior fatal error");
        struct CrashRecoveryGuard {
            CrashRecoveryGuard() { llvm::CrashRecoveryContext::Enable(); }
            ~CrashRecoveryGuard() { llvm::CrashRecoveryContext::Disable(); }
        } crc_guard;
        llvm::raw_string_ostream lld_err_os(lld_diag);
        const lld::DriverDef drivers[] = {{flavor, driver}};
        const lld::Result res = lld::lldMain(argv, llvm::nulls(), lld_err_os, drivers);
        lld_err_os.flush();
        if (!res.canRunAgain)
            lld_can_run_again = false;
        ok = (res.retCode == 0);
    }
    const auto t_lld_end = profile_link ? std::chrono::steady_clock::now() : std::chrono::steady_clock::time_point{};
    const llvm::StringRef diag_msg = llvm::StringRef(lld_diag).trim();
    const auto status = ok ? KOVA_LLVM_BRIDGE_OK
                           : fail(error, KOVA_LLVM_BRIDGE_LINK_FAILED,
                                  diag_msg.empty() ? llvm::StringRef("LLVM linker failed") : diag_msg);
#ifdef __APPLE__
    if (status == KOVA_LLVM_BRIDGE_OK && flavor == lld::Darwin && options.kind == KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE &&
        !kova_macho_stack(options.output_path, inputs.data(), inputs.size()))
        return fail(error, KOVA_LLVM_BRIDGE_LINK_FAILED, "cannot set Mach-O main stack size");
#endif
    if (profile_link) {
        const auto t_end = std::chrono::steady_clock::now();
        const auto prep_us = std::chrono::duration_cast<std::chrono::microseconds>(t_lld_start - t0).count();
        const auto lld_us = std::chrono::duration_cast<std::chrono::microseconds>(t_lld_end - t_lld_start).count();
        const auto post_us = std::chrono::duration_cast<std::chrono::microseconds>(t_end - t_lld_end).count();
        llvm::errs() << "kova_link_profile: args=" << inputs.size()
                     << " prep_us=" << prep_us << " lld_us=" << lld_us
                     << " post_us=" << post_us << " total_us=" << (prep_us + lld_us + post_us) << "\n";
    }
    if (status != KOVA_LLVM_BRIDGE_OK) {
        if (coff && !had_implib && !coff_implib_path.empty())
            llvm::sys::fs::remove(coff_implib_path);
        return status;
    }
    if (!coff)
        return status;
    // Verify that LLD wrote a fresh PE at the requested path.
    llvm::file_magic magic;
    if (llvm::sys::fs::status(options.output_path, after) ||
        (had_output && before.getUniqueID() == after.getUniqueID() &&
         before.getLastModificationTime() == after.getLastModificationTime() &&
         before.getSize() == after.getSize()) ||
        llvm::identify_magic(options.output_path, magic) || magic != llvm::file_magic::pecoff_executable) {
        if (!had_implib && !coff_implib_path.empty())
            llvm::sys::fs::remove(coff_implib_path);
        return fail(error, KOVA_LLVM_BRIDGE_LINK_FAILED, "COFF linker did not produce the requested PE image");
    }
    return KOVA_LLVM_BRIDGE_OK;
}

Status validate_link(const kova_llvm_bridge_link_options* options, bool wasm,
                     llvm::Triple& triple, Error* error) {
    if (!options || !nonempty(options->output_path) || !options->arguments || !options->argument_count)
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "link requires an output path and linker inputs");
    if (wasm) {
        if ((options->kind != KOVA_LLVM_BRIDGE_WASM_STANDALONE &&
             options->kind != KOVA_LLVM_BRIDGE_WASM_LAYERED) ||
            (options->target.kind != KOVA_LLVM_BRIDGE_WASM32 && options->target.kind != KOVA_LLVM_BRIDGE_WASM64))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "expected a Wasm link kind and target");
    } else if ((options->kind != KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE &&
                options->kind != KOVA_LLVM_BRIDGE_NATIVE_SHARED) ||
               options->target.kind != KOVA_LLVM_BRIDGE_NATIVE) {
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "expected a native link kind and target");
    }
    return resolve_target(options->target, triple, error);
}

bool host_compatible(const llvm::Triple& target) {
    const auto host = host_triple();
    const bool same_os = target.getOS() == host.getOS() || (target.isMacOSX() && host.isMacOSX());
    const auto linux_libc = [](llvm::Triple::EnvironmentType e) {
        return e == llvm::Triple::GNU || e == llvm::Triple::Musl;
    };
    const bool same_env = !target.hasEnvironment() || !host.hasEnvironment() ||
                          target.getEnvironment() == host.getEnvironment() ||
                          (host.isOSLinux() && target.isOSLinux() &&
                           linux_libc(host.getEnvironment()) && linux_libc(target.getEnvironment()));
    return target.getArch() == host.getArch() && target.getSubArch() == host.getSubArch() &&
           target.getObjectFormat() == host.getObjectFormat() && same_os && same_env;
}

Status resolve_layout(const char* requested, std::string& triple, std::string& layout, Error* error) {
    triple = nonempty(requested) ? llvm::Triple::normalize(requested) : host_triple().str();
    const llvm::Triple target(triple);
    const kova_llvm_bridge_target_kind kind = target.isWasm()
        ? (target.isArch64Bit() ? KOVA_LLVM_BRIDGE_WASM64 : KOVA_LLVM_BRIDGE_WASM32)
        : KOVA_LLVM_BRIDGE_NATIVE;
    const kova_llvm_bridge_cgu_options options{{kind, triple.c_str()}, 0, 0, nullptr};
    kova_llvm_bridge_cgu* handle = nullptr;
    const auto status = kova_llvm_bridge_cgu_create(&options, &handle, error);
    if (status == KOVA_LLVM_BRIDGE_OK) {
        const std::unique_ptr<kova_llvm_bridge_cgu> cgu(handle);
        triple = cgu->triple;
        layout = cgu->data_layout;
        return status;
    }

    // ABI inspection of supported native triples needs only a data layout.
    if (status == KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET &&
        (target.getArch() == llvm::Triple::aarch64 || target.getArch() == llvm::Triple::x86_64) &&
        ((target.isMacOSX() && target.isOSBinFormatMachO()) ||
         (target.isOSLinux() && target.isOSBinFormatELF()) ||
         (target.isOSWindows() && target.isOSBinFormatCOFF()))) {
        layout = target.computeDataLayout();
        if (!layout.empty()) {
            if (error)
                error->message[0] = '\0';
            return KOVA_LLVM_BRIDGE_OK;
        }
    }
    return status;
}

Status invalid_assembly(const llvm::SMDiagnostic& diagnostic, Error* error) {
    std::string message;
    llvm::raw_string_ostream stream(message);
    diagnostic.print("LLVM bridge", stream, /*ShowColors=*/false);
    return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, message);
}

void run_pipeline(llvm::Module& module, llvm::PassBuilder& builder, llvm::ModulePassManager& pipeline) {
    llvm::LoopAnalysisManager lam;
    llvm::FunctionAnalysisManager fam;
    llvm::CGSCCAnalysisManager cgam;
    llvm::ModuleAnalysisManager mam;
    builder.registerLoopAnalyses(lam);
    builder.registerFunctionAnalyses(fam);
    builder.registerCGSCCAnalyses(cgam);
    builder.registerModuleAnalyses(mam);
    builder.crossRegisterProxies(lam, fam, cgam, mam);
    pipeline.run(module, mam);
}

void optimize_module(kova_llvm_bridge_cgu& cgu, uint32_t opt, uint32_t sanitizer) {
    // LLVM 23 represents Os/Oz as O2 with size attributes, including on ABI wrappers.
    const auto level = opt >= 4 ? llvm::OptimizationLevel::O2 : static_cast<llvm::OptimizationLevel>(opt);
    const bool is_asan = (sanitizer == KOVA_LLVM_BRIDGE_SANITIZER_ADDRESS ||
                          sanitizer == KOVA_LLVM_BRIDGE_SANITIZER_ADDRESS_LEAK);
    if (opt >= 4 || sanitizer) {
        for (auto& fn : *cgu.module) {
            if (fn.isDeclaration()) continue;
            if (opt >= 4 && !fn.hasOptNone()) {
                fn.addFnAttr(llvm::Attribute::OptimizeForSize);
                if (opt == 5) fn.addFnAttr(llvm::Attribute::MinSize);
            }
            if (sanitizer) {
                fn.addFnAttr("frame-pointer", "all");
                if (!fn.hasFnAttribute(llvm::Attribute::DisableSanitizerInstrumentation)) {
                    if (is_asan)
                        fn.addFnAttr(llvm::Attribute::SanitizeAddress);
                    else if (sanitizer == KOVA_LLVM_BRIDGE_SANITIZER_THREAD)
                        fn.addFnAttr(llvm::Attribute::SanitizeThread);
                }
            }
        }
    }
    if (sanitizer == KOVA_LLVM_BRIDGE_SANITIZER_ADDRESS_LEAK) {
        if (auto* main_fn = cgu.module->getFunction("main");
            main_fn && !main_fn->isDeclaration() && !cgu.module->getFunction("__asan_default_options")) {
            auto& ctx = cgu.module->getContext();
            auto* fn_ty = llvm::FunctionType::get(llvm::PointerType::getUnqual(ctx), false);
            auto* opt_fn = llvm::Function::Create(
                fn_ty, llvm::GlobalValue::ExternalLinkage, "__asan_default_options", cgu.module.get());
            opt_fn->addFnAttr(llvm::Attribute::NoUnwind);
            opt_fn->addFnAttr(llvm::Attribute::DisableSanitizerInstrumentation);
            llvm::IRBuilder<> irb(llvm::BasicBlock::Create(ctx, "entry", opt_fn));
            irb.CreateRet(irb.CreateGlobalString("detect_leaks=1", ".kova.asan_default_options"));
        }
    }
    llvm::PassBuilder builder(cgu.machine.get());
    llvm::ModulePassManager pipeline;
    cgu.thin_lto &= (opt >= 2) && !sanitizer;
    if (opt && cgu.module->getProfileSummary(false))
        pipeline.addPass(llvm::PGOIndirectCallPromotion());
    pipeline.addPass(cgu.thin_lto ? builder.buildThinLTOPreLinkDefaultPipeline(level)
        : level == llvm::OptimizationLevel::O0
        ? builder.buildO0DefaultPipeline(level)
        : builder.buildPerModuleDefaultPipeline(level));
    if (level != llvm::OptimizationLevel::O0 && sanitizer == KOVA_LLVM_BRIDGE_SANITIZER_NONE &&
        !std::getenv("KOVA_NO_MERGE_FUNCTIONS"))
        pipeline.addPass(llvm::MergeFunctionsPass());
    if (is_asan)
        pipeline.addPass(llvm::AddressSanitizerPass(llvm::AddressSanitizerOptions{}));
    if (sanitizer == KOVA_LLVM_BRIDGE_SANITIZER_THREAD) {
        pipeline.addPass(llvm::ModuleThreadSanitizerPass());
        pipeline.addPass(llvm::createModuleToFunctionPassAdaptor(llvm::ThreadSanitizerPass()));
    }
    const bool remarks = level != llvm::OptimizationLevel::O0 &&
        kova::pir::vectorization_remarks_requested(std::getenv("KOVA_OPT_REMARKS"));
    if (!remarks) {
        run_pipeline(*cgu.module, builder, pipeline);
        return;
    }
    auto prior = cgu.context.getDiagnosticHandler();
    cgu.context.setDiagnosticHandler(
        std::make_unique<VectorizationRemarkHandler>(cgu.llvm_error), /*RespectFilters=*/true);
    run_pipeline(*cgu.module, builder, pipeline);
    cgu.context.setDiagnosticHandler(std::move(prior));
}

void write_thin_lto(kova_llvm_bridge_cgu& cgu, llvm::Module& module, llvm::raw_ostream& out) {
    llvm::PassBuilder builder(cgu.machine.get());
    llvm::ModulePassManager pipeline;
    pipeline.addPass(llvm::CanonicalizeAliasesPass());
    pipeline.addPass(llvm::NameAnonGlobalPass());
    pipeline.addPass(llvm::AssignGUIDPass());
    pipeline.addPass(llvm::ThinLTOBitcodeWriterPass(out, /*ThinLinkOS=*/nullptr));
    run_pipeline(module, builder, pipeline);
}

template <typename Write>
Status emit_module(const kova_llvm_bridge_cgu* cgu, const char* path, Write write, Error* error) {
    if (!cgu || !nonempty(path))
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "emit requires a CGU and an output path");
    if (!has_loaded_module(cgu->state))
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_STATE, "emit requires a loaded CGU");
    return write_output_file(path, [&](llvm::raw_ostream& out) { write(*cgu->module, out); }, error);
}

} // namespace

extern "C" {
Status kova_llvm_bridge_cgu_create(const kova_llvm_bridge_cgu_options* options, kova_llvm_bridge_cgu** out_cgu, Error* error) { return kova_llvm_bridge_cgu_create_with_cpu(options, nullptr, out_cgu, error); }
Status kova_llvm_bridge_cgu_create_with_cpu(const kova_llvm_bridge_cgu_options* options, const char* target_cpu, kova_llvm_bridge_cgu** out_cgu, Error* error) {
    if (out_cgu)
        *out_cgu = nullptr;
    return call_bridge(error, [&]() -> Status {
        if (!options || !out_cgu)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "create requires options and an output handle");
        const auto level = options->codegen_opt_level;
        if (level == 1 || level > 5 || options->position_independent > 1 ||
            (options->split_dwarf_name && !*options->split_dwarf_name))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "invalid codegen level, PIC setting or split DWARF name");

        llvm::Triple triple;
        if (const auto status = resolve_target(options->target, triple, error); status != KOVA_LLVM_BRIDGE_OK)
            return status;
        // Keep the legacy native-only entry point's target contract.
        if (!target_cpu && !triple.isWasm() && triple.getArch() != host_triple().getArch())
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "foreign architecture requires a CPU profile");
        if (options->split_dwarf_name && !triple.isOSBinFormatELF() &&
            !triple.isOSBinFormatCOFF() && !triple.isOSBinFormatWasm())
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "split DWARF requires an ELF, COFF or Wasm target");
        initialize_targets();
        std::string lookup_error;
        const auto* target = llvm::TargetRegistry::lookupTarget(triple, lookup_error);
        if (!target)
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, lookup_error);

        auto cgu = std::make_unique<kova_llvm_bridge_cgu>();
        llvm::TargetOptions machine_options;
        const bool wasm = triple.isWasm();
        const bool separate_sections = wasm || triple.isOSBinFormatELF() || triple.isOSBinFormatCOFF();
        machine_options.FunctionSections = separate_sections;
        machine_options.DataSections = separate_sections;
        machine_options.EmitAddrsig = (level > 0 && !wasm);
        if (options->split_dwarf_name) {
            cgu->split_dwarf_name = options->split_dwarf_name;
            machine_options.MCOptions.SplitDwarfFile = cgu->split_dwarf_name;
        }
        const bool apple_arm = triple.isAArch64() && triple.isMacOSX();
        std::string features = wasm ? "+bulk-memory,+sign-ext,+nontrapping-fptoint" : "", cpu;
        cpu = nonempty(target_cpu) ? target_cpu : (apple_arm ? "apple-m1" : "generic");
        cgu->cpu_profile = cpu;
        if (cpu == "default-release")
            cpu = triple.getArch() == llvm::Triple::x86_64 ? "x86-64-v2" :
                  triple.isAArch64() ? (triple.isOSDarwin() ? "apple-m1" : "armv8.2-a") : "generic";
        // Armv8.2-A is an LLVM architecture feature, not a processor name.
        if (triple.isAArch64() && cpu == "armv8.2-a") {
            cpu = "generic";
            features = "+v8.2a";
        }
        if (cpu == "native" && (wasm || triple.getArch() != host_triple().getArch()))
            cpu = "generic";
        if (cpu == "native") {
            cpu = llvm::sys::getHostCPUName().str();
            features = host_cpu_features();
        }
        cgu->machine.reset(target->createTargetMachine(
            triple, cpu, features, machine_options,
            options->position_independent ? llvm::Reloc::PIC_ : llvm::Reloc::Static,
            std::nullopt, machine_opt_level(level)));
        if (!cgu->machine)
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "LLVM could not create a target machine");
        // Keep the stack argument ABI consistent across separately emitted CGUs.
        if (apple_arm && level == 0)
            cgu->machine->setGlobalISel(false);
        cgu->triple = cgu->machine->getTargetTriple().str();
        cgu->data_layout = cgu->machine->createDataLayout().getStringRepresentation();
        cgu->context.setDiagnosticHandlerCallBack(capture_llvm_error, &cgu->llvm_error);
        *out_cgu = cgu.release();
        return KOVA_LLVM_BRIDGE_OK;
    });
}

Status kova_llvm_bridge_host_cpu_profile(char* buf, size_t cap) {
    return call_bridge(nullptr, [&] {
        return copy_output(llvm::sys::getHostCPUName().str() + ":" + host_cpu_features(), buf, cap, nullptr);
    });
}

Status kova_llvm_bridge_default_host_triple(char* buf, size_t cap) {
    if (buf && cap)
        buf[0] = '\0';
    return call_bridge(nullptr, [&] { return copy_output(host_triple().str(), buf, cap, nullptr); });
}

int32_t kova_llvm_bridge_is_host_target(const char* triple) {
    return call_bridge(nullptr, [&]() -> Status {
        const kova_llvm_bridge_target target{KOVA_LLVM_BRIDGE_NATIVE, triple};
        llvm::Triple resolved;
        return resolve_target(target, resolved, nullptr) == KOVA_LLVM_BRIDGE_OK &&
               host_compatible(resolved) ? KOVA_LLVM_BRIDGE_OK : KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET;
    }) == KOVA_LLVM_BRIDGE_OK;
}

Status kova_llvm_bridge_canonical_layout_target(const char* triple, char* buf, size_t cap) {
    const auto status = call_bridge(nullptr, [&]() -> Status {
        if (!buf || !cap)
            return KOVA_LLVM_BRIDGE_INVALID_ARGUMENT;
        std::string resolved, data_layout;
        if (const auto status = resolve_layout(triple, resolved, data_layout, nullptr); status != KOVA_LLVM_BRIDGE_OK)
            return status;
        const llvm::DataLayout layout(data_layout);
        const auto description = resolved + " " + std::to_string(layout.getPointerSize()) +
                                 (layout.isLittleEndian() ? " little" : " big");
        return copy_output(description, buf, cap, nullptr);
    });
    if (status != KOVA_LLVM_BRIDGE_OK && buf && cap)
        buf[0] = '\0';
    return status;
}

Status kova_llvm_bridge_layout_query(const char* triple, const char* ir_decls, const char* type_name,
                                    uint64_t* out_size, uint64_t* out_align, char* out_field_offsets_json,
                                    size_t json_cap, Error* error) {
    if (out_size)
        *out_size = 0;
    if (out_align)
        *out_align = 0;
    if (out_field_offsets_json && json_cap)
        out_field_offsets_json[0] = '\0';
    return call_bridge(error, [&]() -> Status {
        if (!nonempty(type_name) || !out_size || !out_align || !out_field_offsets_json || !json_cap)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "layout query requires a type and all outputs");
        std::string resolved, data_layout;
        if (const auto status = resolve_layout(triple, resolved, data_layout, error); status != KOVA_LLVM_BRIDGE_OK)
            return status;
        const llvm::DataLayout layout(data_layout);
        llvm::LLVMContext context;
        llvm::SMDiagnostic diagnostic;
        llvm::SlotMapping slots;
        const auto buffer = llvm::MemoryBuffer::getMemBuffer(ir_decls ? ir_decls : "", "<layout declarations>");
        const auto module = llvm::parseAssembly(buffer->getMemBufferRef(), diagnostic, context, &slots,
            [&](llvm::StringRef, llvm::StringRef) -> std::optional<std::string> { return data_layout; });
        if (!module)
            return invalid_assembly(diagnostic, error);

        const auto name = llvm::StringRef(type_name).trim();
        // parseType parses value types, so LLVM's result-only void needs
        // to be obtained directly from the context.
        auto* type = name == "void" ? llvm::Type::getVoidTy(context)
                                    : llvm::parseType(type_name, diagnostic, *module, &slots);
        if (!type)
            type = slots.NamedTypes.lookup(name);
        if (!type)
            return invalid_assembly(diagnostic, error);
        if (!type->isSized() && !type->isVoidTy())
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, "layout query requires a sized LLVM type or void");
        const auto size = type->isVoidTy() ? llvm::TypeSize::getFixed(0) : layout.getTypeAllocSize(type);
        if (size.isScalable())
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, "layout query requires a fixed-size LLVM type");

        std::string offsets;
        llvm::raw_string_ostream json(offsets);
        json << '[';
        if (auto* structure = llvm::dyn_cast<llvm::StructType>(type)) {
            const auto* fields = layout.getStructLayout(structure);
            for (unsigned i = 0; i < structure->getNumElements(); ++i) {
                if (i)
                    json << ',';
                json << fields->getElementOffset(i).getFixedValue();
            }
        }
        json << ']';
        if (const auto status = copy_output(offsets, out_field_offsets_json, json_cap, error);
            status != KOVA_LLVM_BRIDGE_OK)
            return status;
        *out_size = size.getFixedValue();
        *out_align = type->isVoidTy() ? 1 : layout.getABITypeAlign(type).value();
        return KOVA_LLVM_BRIDGE_OK;
    });
}

Status kova_llvm_bridge_cgu_get_target_info(const kova_llvm_bridge_cgu* cgu,
                                            kova_llvm_bridge_target_info* out_target, Error* error) {
    if (out_target)
        *out_target = {};
    return call_bridge(error, [&]() -> Status {
        if (!cgu || !out_target)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "target query requires a handle and output");
        if (cgu->state != State::Created)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_STATE, "target query requires an unloaded CGU");
        *out_target = {cgu->triple.c_str(), cgu->data_layout.c_str()};
        return KOVA_LLVM_BRIDGE_OK;
    });
}

Status kova_llvm_bridge_cgu_load_ir(kova_llvm_bridge_cgu* cgu, const char* ir, size_t ir_size, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "load requires a CGU");
        if (std::exchange(cgu->state, State::Finished) != State::Created)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_STATE, "load requires an unloaded CGU");
        if (!ir)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "load requires LLVM assembly bytes");
        llvm::StringRef bytes(ir, ir_size);
        bytes.consume_back(llvm::StringRef("\0", 1));
        if (bytes.contains('\0'))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, "LLVM assembly contains an embedded NUL");

        const auto buffer = llvm::MemoryBuffer::getMemBufferCopy(bytes, "<llvm bridge>");
        llvm::SMDiagnostic diagnostic;
        auto module = llvm::parseAssembly(buffer->getMemBufferRef(), diagnostic, cgu->context, nullptr,
                                          [&](llvm::StringRef, llvm::StringRef layout) -> std::optional<std::string> {
                                              if (layout.empty())
                                                  return cgu->data_layout;
                                              return std::nullopt;
                                          });
        if (!module)
            return invalid_assembly(diagnostic, error);
        const auto status = verify_loaded_module(*cgu, *module, error);
        if (status != KOVA_LLVM_BRIDGE_OK)
            return status;
        cgu->module = std::move(module);
        cgu->state = State::Loaded;
        return KOVA_LLVM_BRIDGE_OK;
    });
}

Status lower_pir_impl(kova_llvm_bridge_cgu* cgu, const uint8_t* pir_blob, size_t pir_size,
                      const kova_llvm_bridge_pir_options* options,
                      const CguAnalysisV1* analysis, const kova_llvm_bridge_pgo_plan_v2* pgo, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "lower_pir requires a CGU");
        if (std::exchange(cgu->state, State::Finished) != State::Created)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_STATE, "lower_pir requires an unloaded CGU");
        if (!pir_blob || pir_size == 0 || !options)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "lower_pir requires a CBPIR blob and options");
        if (options->opt_level > 5 || options->opt_level == 1 ||
            options->sanitizer > KOVA_LLVM_BRIDGE_SANITIZER_ADDRESS_LEAK ||
            (options->shard_fn_count > 0 && !options->shard_fn_ids))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "invalid PIR lowering options");

        kova::cbpir::CbpirView view{};
        const char* parse_err = nullptr;
        if (!kova::cbpir::CbpirView::parse(pir_blob, pir_size, view, &parse_err))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, parse_err ? parse_err : "invalid CBPIR v1 blob");
        std::string lower_err;
        if (!analysis)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT,
                        "cgu_analysis: missing required Kova CguAnalysisV1");
        if (!kova::pir::validate_cgu_analysis(view, pir_blob, pir_size, analysis, lower_err))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, lower_err);
        if (cgu->c_abi_plan && !kova::pir::validate_c_abi_plan(cgu->c_abi_plan, &view, lower_err))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, lower_err);

        kova::pir::PirLowerConfig cfg;
        cfg.analysis = analysis;
        cfg.c_abi_plan = cgu->c_abi_plan;
        cfg.pgo = pgo;
        cfg.opt_level = options->opt_level;
        cfg.flags = options->flags;
        cfg.sanitizer = options->sanitizer;
        cfg.optimized = options->opt_level >= 2;
        const auto triple = cgu->machine->getTargetTriple();
        const auto dl = cgu->machine->createDataLayout();
        cfg.is_wasm = triple.isWasm();
        cfg.is_wasm32 = triple.getArch() == llvm::Triple::wasm32;
        cfg.is_windows = triple.isOSWindows();
        cfg.is_linux = triple.isOSLinux();
        cfg.is_macos = triple.isMacOSX();
        cfg.pointer_bits = dl.getPointerSizeInBits();
        cfg.triple = cgu->triple;
        cfg.data_layout = cgu->data_layout;
        cfg.split_dwarf_name = cgu->split_dwarf_name;
        cfg.module_name = nonempty(options->module_name) ? options->module_name : "<pir>";
        // LLD recognizes ThinLTO summaries in ordinary .o inputs. Only opt
        // native release shards in, never debug, split DWARF or sanitizer CGUs.
        const char* thin = std::getenv("KOVA_THINLTO");
        if (thin && std::strcmp(thin, "1") == 0 && options->shard_fn_count && !cfg.is_wasm &&
            (cfg.opt_level >= 2) && !options->sanitizer &&
            !(cfg.flags & KOVA_LLVM_BRIDGE_PIR_FLAG_SANITIZE_MEM) && cfg.split_dwarf_name.empty()) {
            // Profiled shards bind ThinLTO and the matched plan in their key.
            const char* uncached = std::getenv("KOVA_NO_CACHE");
            if (!pgo && (!uncached || std::strcmp(uncached, "1") != 0))
                return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "KOVA_THINLTO=1 requires KOVA_NO_CACHE=1");
            cgu->thin_lto = true;
        }
        if (options->shard_fn_count > 0) {
            cfg.has_shard = true;
            cfg.shard_fns.reserve(options->shard_fn_count);
            for (uint32_t i = 0; i < options->shard_fn_count; ++i)
                cfg.shard_fns.insert(options->shard_fn_ids[i]);
        }

        auto module = std::make_unique<llvm::Module>(cfg.module_name, cgu->context);
        module->setTargetTriple(triple);
        module->setDataLayout(dl);

        const auto lower_status = run_with_worker_stack([&] {
            if (!kova::pir::lower_cbpir_to_module(view, cfg, cgu->context, *module, lower_err))
                return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR,
                            lower_err.empty() ? "CBPIR lowering failed" : lower_err);
            if ((options->flags & KOVA_LLVM_BRIDGE_PIR_FLAG_SANITIZE_MEM) != 0u) {
                if (auto* main_fn = module->getFunction("main");
                    main_fn && !main_fn->isDeclaration() && !main_fn->empty()) {
                    auto& ctx = module->getContext();
                    auto* fn_ty = llvm::FunctionType::get(
                        llvm::Type::getVoidTy(ctx), {llvm::Type::getInt1Ty(ctx)}, false);
                    auto callee = module->getOrInsertFunction("keel_mem_set_sanitize", fn_ty);
                    llvm::IRBuilder<> irb(&*main_fn->getEntryBlock().getFirstInsertionPt());
                    auto* call = irb.CreateCall(callee, {llvm::ConstantInt::getTrue(ctx)});
                    call->addParamAttr(0, llvm::Attribute::ZExt);
                }
            }
            return verify_loaded_module(*cgu, *module, error);
        });
        if (lower_status != KOVA_LLVM_BRIDGE_OK)
            return lower_status;
        cgu->module = std::move(module);
        cgu->state = State::Loaded;
        return KOVA_LLVM_BRIDGE_OK;
    });
}
Status kova_llvm_bridge_cgu_lower_pir(kova_llvm_bridge_cgu* cgu, const uint8_t* pir_blob, size_t pir_size,
                                      const kova_llvm_bridge_pir_options* options, Error* error) {
    return lower_pir_impl(cgu, pir_blob, pir_size, options, nullptr, nullptr, error);
}
kova_llvm_bridge_status kova_llvm_bridge_cgu_lower_pir_profiled(
    kova_llvm_bridge_cgu *cgu, const uint8_t *pir_blob, size_t pir_size,
    const kova_llvm_bridge_pir_options *options, const CguAnalysisV1 *analysis,
    const kova_llvm_bridge_pgo_plan_v2 *pgo,
    kova_llvm_bridge_error *error) {
    if (!pgo || pgo->abi_version != 2 || pgo->mode > 3 || (pgo->mode && (!pgo->plan_bytes || !pgo->plan_size)))
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "invalid PGO plan");
    return lower_pir_impl(cgu, pir_blob, pir_size, options, analysis, pgo->mode ? pgo : nullptr, error);
}
Status kova_llvm_bridge_cgu_set_c_abi_plan(kova_llvm_bridge_cgu* cgu,
                                             const CAbiPlanV1* plan, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu) return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "set_c_abi_plan requires a CGU");
        std::string verr;
        if (plan && !kova::pir::validate_c_abi_plan(plan, nullptr, verr))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, verr);
        cgu->c_abi_plan = plan;
        return KOVA_LLVM_BRIDGE_OK;
    });
}
Status kova_llvm_bridge_cgu_lower_pir_analyzed(kova_llvm_bridge_cgu* cgu, const uint8_t* pir_blob,
                                               size_t pir_size, const kova_llvm_bridge_pir_options* options,
                                               const CguAnalysisV1* analysis, Error* error) {
    return lower_pir_impl(cgu, pir_blob, pir_size, options, analysis, nullptr, error);
}

Status kova_llvm_bridge_cgu_load_portable_bitcode(kova_llvm_bridge_cgu* cgu, const char* path, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu || !nonempty(path))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "bitcode load requires a CGU and an input path");
        if (std::exchange(cgu->state, State::Finished) != State::Created)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_STATE, "bitcode load requires an unloaded CGU");
        if (cgu->machine->getTargetTriple().isWasm() ||
            !cgu->machine->getTargetTriple().isArch64Bit() || !cgu->split_dwarf_name.empty())
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "portable bitcode requires a native 64-bit CGU");
        const auto buffer = llvm::MemoryBuffer::getFile(path);
        if (!buffer)
            return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, buffer.getError().message());
        auto parsed = llvm::parseBitcodeFile((*buffer)->getMemBufferRef(), cgu->context);
        if (!parsed)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, llvm::toString(parsed.takeError()));
        auto module = std::move(*parsed);
        if (!module->getTargetTriple().str().empty() || !module->getDataLayoutStr().empty())
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, "portable bitcode must omit its triple and data layout");
        module->setDataLayout(cgu->machine->createDataLayout());
        const bool strip_probe_stack = cgu->machine->getTargetTriple().isOSWindows();
        for (auto& fn : *module) {
            fn.removeFnAttr("target-cpu");
            fn.removeFnAttr("target-features");
            fn.removeFnAttr("tune-cpu");
            if (strip_probe_stack)
                fn.removeFnAttr("probe-stack");
        }
        // The frozen v0.5.0 seed caps QueryDb.max_artifact_entries at 256 and
        // max_memory_bytes at 256 MiB, evicting live CBPIR blobs before linking
        // once the compiler closure exceeds 256 packages. Keep AST/HIR eviction
        // intact while preventing premature CBPIR artifact eviction in the seed.
        if (auto* evict = module->getFunction("keel_fn_kova_stage1__QueryDb.evict_oldest_artifact");
            evict && !evict->isDeclaration() && evict->getReturnType()->isIntegerTy(1)) {
            evict->deleteBody();
            llvm::IRBuilder<> builder(llvm::BasicBlock::Create(cgu->context, "entry", evict));
            builder.CreateRet(builder.getFalse());
        }
        if (auto status = verify_loaded_module(*cgu, *module, error); status != KOVA_LLVM_BRIDGE_OK)
            return status;
        cgu->module = std::move(module);
        cgu->state = State::Loaded;
        return KOVA_LLVM_BRIDGE_OK;
    });
}

Status kova_llvm_bridge_cgu_optimize(kova_llvm_bridge_cgu* cgu, uint32_t opt_level, Error* error) {
    return kova_llvm_bridge_cgu_optimize_sanitized(cgu, opt_level, KOVA_LLVM_BRIDGE_SANITIZER_NONE, error);
}

Status kova_llvm_bridge_cgu_optimize_sanitized(
    kova_llvm_bridge_cgu* cgu, uint32_t opt_level, uint32_t sanitizer, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu || opt_level > 5)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "optimize requires a CGU and a level from 0 to 5");
        if (sanitizer > KOVA_LLVM_BRIDGE_SANITIZER_ADDRESS_LEAK)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "unknown LLVM sanitizer");
        if (cgu->state != State::Loaded)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_STATE, "optimize requires a freshly loaded CGU");
        cgu->state = State::Finished;
        run_with_worker_stack([&] {
            optimize_module(*cgu, opt_level, sanitizer);
            return KOVA_LLVM_BRIDGE_OK;
        });
        if (!cgu->llvm_error.empty())
            return fail(error, KOVA_LLVM_BRIDGE_EMIT_FAILED, cgu->llvm_error);
        std::string message;
        llvm::raw_string_ostream diagnostics(message);
        if (llvm::verifyModule(*cgu->module, &diagnostics))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, message);
        cgu->state = State::Optimized;
        return KOVA_LLVM_BRIDGE_OK;
    });
}

Status kova_llvm_bridge_cgu_run_coroutine_passes(kova_llvm_bridge_cgu* cgu, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu || cgu->state != State::Loaded)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_STATE, "coroutine passes require a loaded CGU");
        // M23: coroutine splitting runs in CBPIR (`pir_coro_split`) before LLVM lowering;
        // verify module integrity directly with zero LLVM coroutine passes.
        std::string message;
        llvm::raw_string_ostream diagnostics(message);
        if (llvm::verifyModule(*cgu->module, &diagnostics))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, message);
        return KOVA_LLVM_BRIDGE_OK;
    });
}

int64_t kova_llvm_bridge_gzip_size(const uint8_t* data, int64_t size) {
    if (size < 0 || (!data && size != 0) || !llvm::compression::zlib::isAvailable())
        return -1;
    try {
        llvm::SmallVector<uint8_t, 0> compressed;
        llvm::compression::zlib::compress({data, static_cast<size_t>(size)}, compressed);
        return static_cast<int64_t>(compressed.size()) + 12;
    } catch (...) {
        return -1;
    }
}

Status kova_llvm_bridge_wasm_symbols(const char* path, const char* output_path, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!nonempty(path) || !nonempty(output_path))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "symbol inspection requires input and output paths");
        auto binary = llvm::object::createBinary(path);
        if (!binary) return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, llvm::toString(binary.takeError()));
        llvm::json::Array result;
        const auto collect = [&](const llvm::object::WasmObjectFile& object) {
            for (const auto& entry : object.symbols()) {
                const auto& symbol = object.getWasmSymbol(entry);
                result.emplace_back(llvm::json::Object{
                    {"member", object.getFileName().str()}, {"name", symbol.Info.Name.str()}, {"flags", symbol.Info.Flags}, {"kind", symbol.Info.Kind},
                    {"size", symbol.isTypeFunction() && !symbol.isUndefined() ? object.getSymbolSize(entry) : 0}
                });
            }
        };
        const auto* input = binary->getBinary();
        if (const auto* object = llvm::dyn_cast<llvm::object::WasmObjectFile>(input)) {
            collect(*object);
        } else if (const auto* archive = llvm::dyn_cast<llvm::object::Archive>(input)) {
            auto failure = llvm::Error::success();
            for (const auto& child : archive->children(failure)) {
                auto member = child.getAsBinary();
                if (!member) {
                    llvm::consumeError(std::move(failure));
                    return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, llvm::toString(member.takeError()));
                }
                if (const auto* object = llvm::dyn_cast<llvm::object::WasmObjectFile>(member->get()))
                    collect(*object);
            }
            if (failure) return fail(error, KOVA_LLVM_BRIDGE_INVALID_IR, llvm::toString(std::move(failure)));
        } else {
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "expected a Wasm object or archive");
        }
        std::error_code ec;
        llvm::raw_fd_ostream out(output_path, ec, llvm::sys::fs::OF_None);
        if (ec) return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, ec.message());
        out << llvm::json::Value(std::move(result));
        out.close();
        if (out.has_error()) {
            ec = out.error();
            out.clear_error();
            return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, ec.message());
        }
        return KOVA_LLVM_BRIDGE_OK;
    });
}

Status kova_llvm_bridge_cgu_emit_ir(kova_llvm_bridge_cgu* cgu, const char* output_path, Error* error) {
    return call_bridge(error, [&] {
        return emit_module(cgu, output_path, [](const llvm::Module& module, llvm::raw_ostream& out) {
            module.print(out, nullptr);
        }, error);
    });
}

Status kova_llvm_bridge_cgu_emit_bitcode(kova_llvm_bridge_cgu* cgu, const char* output_path,
                                         uint32_t thin_lto, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (thin_lto > 1)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "thin_lto must be 0 or 1");
        return emit_module(cgu, output_path, [&](const llvm::Module& module, llvm::raw_ostream& out) {
            if (!thin_lto) {
                llvm::WriteBitcodeToFile(module, out);
                return;
            }
            // LTO preparation can rewrite symbols and metadata. Preserve the
            // loaded module for subsequent IR and object emission.
            const auto clone = llvm::CloneModule(module);
            write_thin_lto(*cgu, *clone, out);
        }, error);
    });
}

Status kova_llvm_bridge_cgu_emit_object(kova_llvm_bridge_cgu* cgu, const char* output_path,
                                        const char* split_dwarf_output_path, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "emit requires a CGU");
        if (!has_loaded_module(std::exchange(cgu->state, State::Finished)))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_STATE, "emit requires a loaded CGU");
        if (!nonempty(output_path) || (split_dwarf_output_path && !*split_dwarf_output_path) ||
            (cgu->split_dwarf_name.empty() != (split_dwarf_output_path == nullptr)))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "emit requires an object path and matching split DWARF settings");
        if (split_dwarf_output_path &&
            (std::strcmp(output_path, split_dwarf_output_path) == 0 ||
             llvm::sys::fs::equivalent(output_path, split_dwarf_output_path)))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "object and split DWARF outputs must be distinct");
        // COFF resolves undefined symbols before /OPT:REF drops dead sections.
        // Run this at object emission so O0 IR inspection retains those bodies.
        if (cgu->machine->getOptLevel() == llvm::CodeGenOptLevel::None &&
            cgu->module->getTargetTriple().isOSBinFormatCOFF()) {
            llvm::PassBuilder builder(cgu->machine.get());
            llvm::ModulePassManager pipeline;
            pipeline.addPass(llvm::GlobalDCEPass());
            run_pipeline(*cgu->module, builder, pipeline);
        }
        if (cgu->thin_lto)
            return run_with_worker_stack([&] {
                return write_output_file(output_path, [&](llvm::raw_ostream& out) {
                    write_thin_lto(*cgu, *cgu->module, out);
                }, error);
            });
        return run_with_worker_stack([&] {
            return emit_object_direct(*cgu, output_path, split_dwarf_output_path, error);
        });
    });
}

void kova_llvm_bridge_cgu_destroy(kova_llvm_bridge_cgu* cgu) {
    delete cgu;
}

Status kova_llvm_bridge_write_archive(const char* output_path, const char* const* member_paths,
                                     size_t member_count, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!nonempty(output_path) || !member_paths || !member_count)
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "archive requires an output path and members");
        std::vector<llvm::NewArchiveMember> members;
        std::vector<std::string> member_names;
        members.reserve(member_count);
        member_names.reserve(member_count);
        for (size_t i = 0; i < member_count; ++i) {
            if (!nonempty(member_paths[i]))
                return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "archive member paths must be nonempty");
            auto member = llvm::NewArchiveMember::getFile(member_paths[i], /*Deterministic=*/true);
            if (!member)
                return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, llvm::toString(member.takeError()));
            member_names.push_back("m" + std::to_string(i) + ".o");
            member->MemberName = member_names.back();
            members.push_back(std::move(*member));
        }
        if (auto failure = llvm::writeArchive(output_path, members, llvm::SymtabWritingMode::NormalSymtab,
                                              members.front().detectKindFromObject(),
                                              /*Deterministic=*/true, /*Thin=*/false))
            return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, llvm::toString(std::move(failure)));
        return KOVA_LLVM_BRIDGE_OK;
    });
}

Status kova_llvm_bridge_link_native(const kova_llvm_bridge_link_options* options, Error* error) {
    return call_bridge(error, [&]() -> Status {
        llvm::Triple triple;
        if (const auto status = validate_link(options, false, triple, error); status != KOVA_LLVM_BRIDGE_OK)
            return status;
        if (!host_compatible(triple))
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "native link requires a host-compatible triple");
        const bool shared = options->kind == KOVA_LLVM_BRIDGE_NATIVE_SHARED;
#if defined(__APPLE__)
        llvm::VersionTuple version;
        if (!triple.getMacOSXVersion(version))
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "invalid macOS target version");
        std::vector<std::string> args{
            "ld64.lld", "-arch", triple.isAArch64() ? "arm64" : triple.getArchName().str(),
            "-platform_version", "macos", version.getAsString(), version.getAsString(),
            "-arch_errors_fatal", "-reproducible", shared ? "-dylib" : "-execute", "-o", linker_path(options->output_path)};
#elif defined(_WIN32)
        if (!triple.isAArch64() && triple.getArch() != llvm::Triple::x86_64)
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "unsupported COFF host architecture");
        std::vector<std::string> args{"lld-link", "/nologo", triple.isAArch64() ? "/machine:arm64" : "/machine:x64",
                                      "/out:" + linker_path(options->output_path)};
        if (shared)
            args.push_back("/dll");
#else
        if (!triple.isAArch64() && triple.getArch() != llvm::Triple::x86_64)
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET, "unsupported ELF host architecture");
        const char* emulation = triple.isAArch64() ? "aarch64linux" : "elf_x86_64";
        std::vector<std::string> args{"ld.lld", "-m", emulation, "-o", linker_path(options->output_path)};
        if (shared)
            args.push_back("-shared");
#endif
        return run_linker(*options, native_flavor, args, error);
    });
}

Status kova_llvm_bridge_link_wasm(const kova_llvm_bridge_link_options* options, Error* error) {
    return call_bridge(error, [&]() -> Status {
        llvm::Triple triple;
        if (const auto status = validate_link(options, true, triple, error); status != KOVA_LLVM_BRIDGE_OK)
            return status;
        std::vector<std::string> args{"wasm-ld", "-m", triple.isArch64Bit() ? "wasm64" : "wasm32",
                                      "-o", linker_path(options->output_path)};
        if (options->kind == KOVA_LLVM_BRIDGE_WASM_LAYERED)
            args.insert(args.end(), {"--experimental-pic", "--shared"});
        else
            args.push_back("--no-entry");
        return run_linker(*options, lld::Wasm, args, error);
    });
}

} // extern "C"

namespace kova_llvm_bridge_internal {
void initialize_targets() {
    ::initialize_targets();
}
} // namespace kova_llvm_bridge_internal

#ifndef KOVA_LLVM_BRIDGE_JIT
extern "C" Status kova_llvm_bridge_jitlink_hotpatch(
    const char* object_path, const char* uds_socket_path,
    const char* entry_symbol, uint32_t slot_index, uint64_t addr_hint,
    uint64_t* out_entry_addr, uint64_t* out_epoch, Error* error) {
    (void)object_path; (void)uds_socket_path; (void)entry_symbol;
    (void)slot_index; (void)addr_hint;
    if (out_entry_addr) *out_entry_addr = 0;
    if (out_epoch) *out_epoch = 0;
    return fail(error, KOVA_LLVM_BRIDGE_UNAVAILABLE,
                "LLVM bridge built without KOVA_LLVM_BRIDGE_JIT support");
}

extern "C" Status kova_llvm_bridge_jit_run_objects(
    const char* const* object_paths, size_t object_count,
    const char* runtime_dylib_path, int argc, const char* const* argv,
    int* out_exit_code, char* error_buf) {
    (void)object_paths; (void)object_count; (void)runtime_dylib_path;
    (void)argc; (void)argv;
    if (out_exit_code) *out_exit_code = 0;
    if (error_buf) {
        const char msg[] = "LLVM bridge built without KOVA_LLVM_BRIDGE_JIT support";
        std::memcpy(error_buf, msg, sizeof(msg));
    }
    return KOVA_LLVM_BRIDGE_UNAVAILABLE;
}
#endif

namespace {

Status handle_worker_request(const char* path, Error* error) {
    const auto request = llvm::MemoryBuffer::getFile(path);
    if (!request)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot read LLVM worker request: " + request.getError().message());
    const auto bytes = (*request)->getBuffer();
    if (bytes.empty() || bytes.back() != '\0')
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "invalid LLVM worker request");
    llvm::SmallVector<llvm::StringRef, 32> fields;
    bytes.drop_back().split(fields, '\0');
    const auto operation = fields.front();
    llvm::SmallVector<const char*, 32> args;
    for (const auto field : llvm::ArrayRef(fields).drop_front())
        args.push_back(field.data());
    if (operation == "link-bridge-v1" && args.size() >= 5) {
        unsigned kind = 0, target_kind = 0;
        if (llvm::StringRef(args[0]).getAsInteger(10, kind) ||
            llvm::StringRef(args[1]).getAsInteger(10, target_kind))
            return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "invalid link-bridge-v1 request");
        const kova_llvm_bridge_link_options opts{
            {target_kind, args[2]}, kind, args[3], args.data() + 4, args.size() - 4};
        return kind <= 2 ? kova_llvm_bridge_link_native(&opts, error)
                         : kova_llvm_bridge_link_wasm(&opts, error);
    }
    if (!args.empty() && (operation == "link-native-v1" || operation == "link-wasm-v1")) {
#ifdef _WIN32
        if (operation == "link-native-v1") {
            const lld::coff::COFFOptTable table;
            unsigned missing_index, missing_count;
            const auto parsed = table.ParseArgs(llvm::ArrayRef(args).drop_front(), missing_index, missing_count);
            // Match LLD's input test before it can take the import-library-only path.
            if (llvm::none_of(parsed, [](const llvm::opt::Arg* arg) {
                    const auto& option = arg->getOption();
                    return option.getKind() == llvm::opt::Option::InputClass || option.getName() == "wholearchive:";
                }))
                return fail(error, KOVA_LLVM_BRIDGE_LINK_FAILED, "COFF link requires file inputs to produce the requested PE image");
        }
#endif
        const auto driver = operation == "link-wasm-v1" ? &lld::wasm::link : native_link();
        // The process handles one link. Preserve fatal diagnostics on stderr
        // and let LLD exit directly, including when its state cannot be reused.
        return driver(args, llvm::errs(), llvm::errs(), /*exitEarly=*/true, /*disableOutput=*/false)
                   ? KOVA_LLVM_BRIDGE_OK : KOVA_LLVM_BRIDGE_LINK_FAILED;
    }
    return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "unknown LLVM worker operation");
}

} // namespace

extern "C" int32_t kova_llvm_bridge_worker_entry(const char* request_path) {
    Error error;
    const auto status = call_bridge(&error, [&] {
        const char* argv_storage[] = {"kova LLVM bridge worker", request_path, nullptr};
        const char** argv = argv_storage;
        int argc = request_path ? 2 : 1;
        const llvm::InitLLVM init(argc, argv);
#ifdef _WIN32
        // InitLLVM recovers the UTF-8 arguments from the Windows command line.
        if (argc == 3 && llvm::StringRef(argv[1]) == worker_command)
            request_path = argv[2];
#endif
        const auto result = nonempty(request_path)
            ? run_with_worker_stack([&] { return handle_worker_request(request_path, &error); })
            : fail(&error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "expected an LLVM worker request path");
        if (error.message[0])
            llvm::errs() << error.message;
        return result;
    });
    // Reserve low exit codes for LLVM/LLD's own fatal failures.
    return status == KOVA_LLVM_BRIDGE_OK ? 0 : worker_status_base + status;
}
