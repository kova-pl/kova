// verify_cmd: KOVA_CGU_JOBS=2 cmake --build build-perf3 --target kova -j 2 && KOVA_BIN=build-perf3/kova python3 -B tests/verify/perf3_llvm_opt/test_perf3.py && python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466 && python3 -B scripts/audit_stage1_boundaries.py
#include "llvm_bridge.h"
#include "pir_lower_internal.h"
#include <hotpatch_reloc_core.h>
#include <string_view>
#include <lld/Common/Driver.h>
#include <llvm/ADT/STLExtras.h>
#include <llvm/ADT/StringMap.h>
#include <llvm/ADT/SmallString.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/Analysis/ValueTracking.h>
#include <llvm/AsmParser/Parser.h>
#include <llvm/BinaryFormat/Magic.h>
#include <llvm/Bitcode/BitcodeReader.h>
#include <llvm/Bitcode/BitcodeWriter.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/InstIterator.h>
#include <llvm/IR/IntrinsicInst.h>
#include <llvm/IR/DiagnosticInfo.h>
#include <llvm/IR/DiagnosticPrinter.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/ValueHandle.h>
#include <llvm/IR/Verifier.h>
#include <llvm/MC/TargetRegistry.h>
#ifdef _WIN32
#include <llvm/Option/ArgList.h>
#include <llvm/Option/OptTable.h>
#endif
#include <llvm/Support/CommandLine.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/InitLLVM.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/Path.h>
#include <llvm/Support/Process.h>
#include <llvm/Support/Program.h>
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
#if defined(KOVA_LLVM_BRIDGE_HAS_JITLINK)
#include <llvm/ExecutionEngine/JITLink/EHFrameSupport.h>
#include <llvm/ExecutionEngine/JITLink/JITLink.h>
#include <llvm/ExecutionEngine/JITLink/JITLinkMemoryManager.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unordered_map>
#if (defined(__APPLE__) && defined(LLVM_BUILD_LLVM_DYLIB)) || defined(KOVA_LLVM_BRIDGE_HAS_ORCJIT)
#define KOVA_LLVM_BRIDGE_HAS_ORC_JIT_RUN 1
#include <llvm/BinaryFormat/ELF.h>
#include <llvm/BinaryFormat/MachO.h>
#include <llvm/ExecutionEngine/Orc/ExecutionUtils.h>
#include <llvm/ExecutionEngine/Orc/LLJIT.h>
#include <llvm/Object/ELFObjectFile.h>
#include <llvm/Object/MachO.h>
#include <llvm/Object/ObjectFile.h>
#include <climits>
#include <cstdio>
#include <dlfcn.h>
#include <sys/wait.h>
#if defined(__APPLE__)
#include <mach-o/dyld.h>
#include <mach-o/nlist.h>
#endif
#endif
#endif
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
constexpr char worker_command[] = "__internal_llvm_worker";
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

Status fail_diagnostic(Error* error, Status status, llvm::StringRef diagnostics) noexcept {
    const auto error_marker = diagnostics.find("error:");
    if (error_marker != llvm::StringRef::npos) {
        size_t start = error_marker;
        while (start > 0 && diagnostics[start - 1] != '\n')
            --start;
        size_t end = diagnostics.find('\n', error_marker);
        if (end == llvm::StringRef::npos)
            end = diagnostics.size();
        return fail(error, status, diagnostics.slice(start, end));
    }
    return fail(error, status, diagnostics);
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

// Each invocation owns its files in private directories. The child inherits
// the caller's working directory for relative linker inputs and output paths.
class WorkerFiles {
public:
    std::error_code create() {
        llvm::SmallString<128> path;
        llvm::sys::path::system_temp_directory(/*erasedOnReboot=*/true, path);
#ifdef _WIN32
        // Expand the random suffix before joining the literal temp path.
        for (int attempt = 0; attempt < 128; ++attempt) {
            llvm::SmallString<128> name;
            llvm::sys::fs::createUniquePath("keel-llvm-bridge-%%%%%%%%%%%%", name, false);
            auto full_path = path;
            llvm::sys::path::append(full_path, name);
            auto candidate = full_path.str().str();
            const auto ec = llvm::sys::fs::create_directory(candidate, /*IgnoreExisting=*/false);
            if (!ec) {
                directory_ = std::move(candidate);
                return {};
            }
            if (ec != std::errc::file_exists)
                return ec;
        }
        return std::make_error_code(std::errc::file_exists);
#else
        llvm::sys::path::append(path, "keel-llvm-bridge-XXXXXX");
        directory_ = path.str();
        // mkdtemp creates the directory with owner-only permissions atomically.
        if (!::mkdtemp(directory_.data())) {
            const std::error_code ec(errno, std::generic_category());
            directory_.clear();
            return ec;
        }
        return {};
#endif
    }

    ~WorkerFiles() {
        if (!directory_.empty())
            (void)llvm::sys::fs::remove_directories(directory_);
    }

    std::string path(llvm::StringRef filename) const {
        llvm::SmallString<128> path(directory_);
        llvm::sys::path::append(path, filename);
        return path.str().str();
    }

private:
    std::string directory_;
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

std::string worker_executable() {
    if (const auto path = llvm::sys::Process::GetEnv("KOVA_LLVM_BRIDGE_WORKER_EXE"); path && !path->empty())
        return *path;
#ifdef _WIN32
    // LLVM's getMainExecutable uses a fixed MAX_PATH buffer on Windows.
    llvm::SmallVector<wchar_t, MAX_PATH> wide(MAX_PATH);
    for (;;) {
        const DWORD size = ::GetModuleFileNameW(nullptr, wide.data(), static_cast<DWORD>(wide.size()));
        if (!size)
            return {};
        if (size < wide.size()) {
            llvm::SmallString<MAX_PATH> utf8;
            if (llvm::sys::windows::UTF16ToUTF8(wide.data(), size, utf8))
                return {};
            return utf8.str().str();
        }
        wide.resize(wide.size() * 2);
    }
#else
    return llvm::sys::fs::getMainExecutable("", reinterpret_cast<void*>(&worker_executable));
#endif
}

Status run_worker(const WorkerFiles& files, llvm::StringRef operation,
                  llvm::ArrayRef<const char*> arguments, Status fallback, Error* error) {
    const auto request = files.path("arguments");
    // Preserve literal arguments and avoid imposing OS command-line size limits.
    const auto status = write_output_file(request, [&](llvm::raw_ostream& out) {
        out << operation << '\0';
        for (const char* arg : arguments)
            out << arg << '\0';
    }, error);
    if (status != KOVA_LLVM_BRIDGE_OK)
        return status;

    const auto diagnostic = files.path("diagnostic");
    const std::optional<llvm::StringRef> redirects[] = {std::nullopt, "", diagnostic};
    std::string launch_error;
    bool launch_failed = false;
    const auto program = worker_executable();
    if (program.empty())
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "cannot resolve LLVM bridge worker executable");
    const int result = llvm::sys::ExecuteAndWait(program, {program, worker_command, request},
                                               std::nullopt, redirects, 0, 0, &launch_error, &launch_failed);
    if (launch_failed)
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "cannot start LLVM bridge worker: " + launch_error);
    if (result == 0)
        return KOVA_LLVM_BRIDGE_OK;

    const Status reported = result > worker_status_base && result <= worker_status_base + KOVA_LLVM_BRIDGE_INTERNAL_ERROR
                                ? result - worker_status_base : fallback;
    const auto message = llvm::MemoryBuffer::getFile(diagnostic);
    if (message && (*message)->getBufferSize())
        return fail_diagnostic(error, reported, (*message)->getBuffer());
    return fail(error, reported, "LLVM bridge worker failed (exit " + std::to_string(result) + ")" +
                                 (launch_error.empty() ? "" : ": " + launch_error));
}

Status emit_in_worker(kova_llvm_bridge_cgu& cgu, const char* path, const char* dwo_path, Error* error) {
    WorkerFiles files;
    if (const auto ec = files.create())
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot create LLVM worker directory: " + ec.message());
    const auto bitcode = files.path("module.bc");
    const auto status = run_with_worker_stack([&] {
        return write_output_file(bitcode, [&](llvm::raw_ostream& out) {
            llvm::WriteBitcodeToFile(*cgu.module, out);
        }, error);
    });
    if (status != KOVA_LLVM_BRIDGE_OK)
        return status;
    const auto level = std::to_string(static_cast<unsigned>(cgu.machine->getOptLevel()));
    const char* pic = cgu.machine->getRelocationModel() == llvm::Reloc::PIC_ ? "1" : "0";
    return run_worker(files, "emit-v2", {bitcode.c_str(), cgu.triple.c_str(), level.c_str(), pic,
                       cgu.split_dwarf_name.c_str(), path, dwo_path ? dwo_path : "", cgu.cpu_profile.c_str()},
                      KOVA_LLVM_BRIDGE_EMIT_FAILED, error);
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
    // Validate the flattened arguments and pass that same sequence to LLD.
    llvm::BumpPtrAllocator response_storage;
    llvm::cl::ExpansionContext response(response_storage, response_tokenizer(inputs, flavor));
    if (auto expansion_error = response.expandResponseFiles(inputs))
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, llvm::toString(std::move(expansion_error)));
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

    // Isolate LLD exits and process-global state from the caller.
    WorkerFiles files;
    if (const auto ec = files.create())
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot create LLVM worker directory: " + ec.message());
    llvm::sys::fs::file_status before, after;
    const bool coff = flavor == lld::WinLink;
    const bool had_output = coff && !llvm::sys::fs::status(options.output_path, before);
    const auto status = run_worker(files, flavor == lld::Wasm ? "link-wasm-v1" : "link-native-v1", argv,
                                   KOVA_LLVM_BRIDGE_LINK_FAILED, error);
#ifdef __APPLE__
    if (status == KOVA_LLVM_BRIDGE_OK && flavor == lld::Darwin && options.kind == KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE &&
        !kova_macho_stack(options.output_path, inputs.data(), inputs.size()))
        return fail(error, KOVA_LLVM_BRIDGE_LINK_FAILED, "cannot set Mach-O main stack size");
#endif
    if (status != KOVA_LLVM_BRIDGE_OK || !coff)
        return status;
    // Verify that LLD wrote a fresh PE at the requested path.
    llvm::file_magic magic;
    if (llvm::sys::fs::status(options.output_path, after) ||
        (had_output && before.getUniqueID() == after.getUniqueID() &&
         before.getLastModificationTime() == after.getLastModificationTime() &&
         before.getSize() == after.getSize()) ||
        llvm::identify_magic(options.output_path, magic) || magic != llvm::file_magic::pecoff_executable)
        return fail(error, KOVA_LLVM_BRIDGE_LINK_FAILED, "COFF linker did not produce the requested PE image");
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

static bool serialize_llvm_constant(
    const llvm::DataLayout& dl,
    const llvm::Constant* c,
    uint64_t offset,
    std::vector<uint8_t>& image,
    std::vector<uint8_t>& written) {
    if (!c) return false;
    llvm::Type* ty = c->getType();
    if (!ty->isSized()) return false;
    const uint64_t sz = dl.getTypeStoreSize(ty).getFixedValue();
    if (offset > image.size() || sz > image.size() - offset) return false;
    if (llvm::isa<llvm::ConstantAggregateZero>(c)) {
        std::memset(image.data() + offset, 0, sz);
        std::memset(written.data() + offset, 1, sz);
        return true;
    }
    if (llvm::isa<llvm::UndefValue>(c)) {
        std::memset(image.data() + offset, 0, sz);
        std::memset(written.data() + offset, 1, sz);
        return true;
    }
    if (auto* ci = llvm::dyn_cast<llvm::ConstantInt>(c)) {
        const llvm::APInt& ap = ci->getValue();
        const unsigned bytes = static_cast<unsigned>(sz);
        for (unsigned i = 0; i < bytes; ++i) {
            const unsigned bit_idx = dl.isLittleEndian() ? (i * 8u) : ((bytes - 1u - i) * 8u);
            uint8_t b = 0;
            if (bit_idx < ap.getBitWidth()) {
                b = static_cast<uint8_t>(ap.extractBitsAsZExtValue(std::min(8u, ap.getBitWidth() - bit_idx), bit_idx));
            }
            image[offset + i] = b;
            written[offset + i] = 1;
        }
        return true;
    }
    if (auto* cfp = llvm::dyn_cast<llvm::ConstantFP>(c)) {
        const llvm::APInt ap = cfp->getValueAPF().bitcastToAPInt();
        const unsigned bytes = static_cast<unsigned>(sz);
        for (unsigned i = 0; i < bytes; ++i) {
            const unsigned bit_idx = dl.isLittleEndian() ? (i * 8u) : ((bytes - 1u - i) * 8u);
            uint8_t b = 0;
            if (bit_idx < ap.getBitWidth()) {
                b = static_cast<uint8_t>(ap.extractBitsAsZExtValue(std::min(8u, ap.getBitWidth() - bit_idx), bit_idx));
            }
            image[offset + i] = b;
            written[offset + i] = 1;
        }
        return true;
    }
    if (auto* cds = llvm::dyn_cast<llvm::ConstantDataSequential>(c)) {
        const uint64_t elem_sz = dl.getTypeAllocSize(cds->getElementType()).getFixedValue();
        for (unsigned i = 0; i < cds->getNumElements(); ++i) {
            if (!serialize_llvm_constant(dl, cds->getElementAsConstant(i), offset + i * elem_sz, image, written)) {
                return false;
            }
        }
        return true;
    }
    if (auto* ca = llvm::dyn_cast<llvm::ConstantArray>(c)) {
        const uint64_t elem_sz = dl.getTypeAllocSize(ca->getType()->getElementType()).getFixedValue();
        for (unsigned i = 0; i < ca->getNumOperands(); ++i) {
            if (!serialize_llvm_constant(dl, ca->getOperand(i), offset + i * elem_sz, image, written)) {
                return false;
            }
        }
        return true;
    }
    if (auto* cv = llvm::dyn_cast<llvm::ConstantVector>(c)) {
        const uint64_t elem_sz = dl.getTypeAllocSize(cv->getType()->getElementType()).getFixedValue();
        for (unsigned i = 0; i < cv->getNumOperands(); ++i) {
            if (!serialize_llvm_constant(dl, cv->getOperand(i), offset + i * elem_sz, image, written)) {
                return false;
            }
        }
        return true;
    }
    if (auto* cs = llvm::dyn_cast<llvm::ConstantStruct>(c)) {
        const auto* sl = dl.getStructLayout(cs->getType());
        for (unsigned i = 0; i < cs->getNumOperands(); ++i) {
            if (!serialize_llvm_constant(dl, cs->getOperand(i), offset + sl->getElementOffset(i), image, written)) {
                return false;
            }
        }
        return true;
    }
    return false;
}

static bool is_const_sret_getter(const llvm::Function& fn) {
    if (fn.isDeclaration() || fn.arg_size() != 1 || !fn.getReturnType()->isVoidTy()) return false;
    if (!fn.getArg(0)->hasStructRetAttr()) return false;
    return fn.getName().contains("____kova_const_");
}

static bool is_readonly_alloca_for_init(
    llvm::AllocaInst* alloca,
    llvm::Instruction* init_inst,
    llvm::SmallVectorImpl<llvm::Instruction*>& lifetimes) {
    llvm::SmallVector<llvm::Value*, 16> worklist;
    llvm::SmallPtrSet<llvm::Value*, 16> visited;
    worklist.push_back(alloca);
    visited.insert(alloca);
    while (!worklist.empty()) {
        llvm::Value* v = worklist.pop_back_val();
        for (llvm::Use& u : v->uses()) {
            llvm::User* usr = u.getUser();
            if (usr == init_inst) continue;
            if (auto* ld = llvm::dyn_cast<llvm::LoadInst>(usr)) {
                if (ld->isVolatile() || ld->isAtomic()) return false;
                continue;
            }
            if (auto* mc = llvm::dyn_cast<llvm::MemCpyInst>(usr)) {
                if (mc->isVolatile() || u.getOperandNo() != 1) return false;
                continue;
            }
            if (auto* ii = llvm::dyn_cast<llvm::IntrinsicInst>(usr)) {
                if (ii->getIntrinsicID() == llvm::Intrinsic::lifetime_start ||
                    ii->getIntrinsicID() == llvm::Intrinsic::lifetime_end) {
                    lifetimes.push_back(ii);
                    continue;
                }
                return false;
            }
            if (llvm::isa<llvm::GetElementPtrInst>(usr) ||
                llvm::isa<llvm::BitCastInst>(usr) ||
                llvm::isa<llvm::AddrSpaceCastInst>(usr)) {
                if (visited.insert(usr).second) worklist.push_back(usr);
                continue;
            }
            return false;
        }
    }
    return true;
}

static bool promote_const_sret_getters(llvm::Module& mod) {
    const auto& dl = mod.getDataLayout();
    bool promoted_any = false;
    for (llvm::Function& fn : mod) {
        if (!is_const_sret_getter(fn) || fn.size() != 1) continue;
        llvm::Type* sret_ty = fn.getParamStructRetType(0);
        if (!sret_ty || !sret_ty->isSized()) continue;
        const uint64_t sret_size = dl.getTypeAllocSize(sret_ty).getFixedValue();
        if (sret_size == 0 || sret_size > 65536) continue;

        std::vector<uint8_t> image(sret_size, 0);
        std::vector<uint8_t> written(sret_size, 0);
        llvm::Argument* sret_arg = fn.getArg(0);
        bool ok = true;

        for (llvm::Instruction& inst : fn.getEntryBlock()) {
            if (llvm::isa<llvm::ReturnInst>(inst) ||
                llvm::isa<llvm::GetElementPtrInst>(inst) ||
                llvm::isa<llvm::BitCastInst>(inst) ||
                llvm::isa<llvm::DbgInfoIntrinsic>(inst)) {
                continue;
            }
            if (auto* ii = llvm::dyn_cast<llvm::IntrinsicInst>(&inst)) {
                if (ii->getIntrinsicID() == llvm::Intrinsic::lifetime_start ||
                    ii->getIntrinsicID() == llvm::Intrinsic::lifetime_end) {
                    continue;
                }
            }
            if (auto* st = llvm::dyn_cast<llvm::StoreInst>(&inst)) {
                if (st->isVolatile() || st->isAtomic()) { ok = false; break; }
                auto* cv = llvm::dyn_cast<llvm::Constant>(st->getValueOperand());
                if (!cv) { ok = false; break; }
                llvm::APInt off(dl.getIndexSizeInBits(st->getPointerAddressSpace()), 0);
                llvm::Value* base = st->getPointerOperand()->stripAndAccumulateConstantOffsets(dl, off, true);
                if (base != sret_arg || off.isNegative()) { ok = false; break; }
                if (!serialize_llvm_constant(dl, cv, off.getZExtValue(), image, written)) { ok = false; break; }
                continue;
            }
            if (auto* ms = llvm::dyn_cast<llvm::MemSetInst>(&inst)) {
                if (ms->isVolatile()) { ok = false; break; }
                auto* len_ci = llvm::dyn_cast<llvm::ConstantInt>(ms->getLength());
                auto* val_ci = llvm::dyn_cast<llvm::ConstantInt>(ms->getValue());
                if (!len_ci || !val_ci) { ok = false; break; }
                llvm::APInt off(dl.getIndexSizeInBits(ms->getDestAddressSpace()), 0);
                llvm::Value* base = ms->getRawDest()->stripAndAccumulateConstantOffsets(dl, off, true);
                if (base != sret_arg || off.isNegative()) { ok = false; break; }
                const uint64_t o = off.getZExtValue();
                const uint64_t n = len_ci->getZExtValue();
                if (o > sret_size || n > sret_size - o) { ok = false; break; }
                std::memset(image.data() + o, static_cast<uint8_t>(val_ci->getZExtValue()), n);
                std::memset(written.data() + o, 1, n);
                continue;
            }
            if (auto* mc = llvm::dyn_cast<llvm::MemCpyInst>(&inst)) {
                if (mc->isVolatile()) { ok = false; break; }
                auto* len_ci = llvm::dyn_cast<llvm::ConstantInt>(mc->getLength());
                if (!len_ci) { ok = false; break; }
                llvm::APInt dst_off(dl.getIndexSizeInBits(mc->getDestAddressSpace()), 0);
                llvm::Value* dst_base = mc->getRawDest()->stripAndAccumulateConstantOffsets(dl, dst_off, true);
                llvm::APInt src_off(dl.getIndexSizeInBits(mc->getSourceAddressSpace()), 0);
                llvm::Value* src_base = mc->getRawSource()->stripAndAccumulateConstantOffsets(dl, src_off, true);
                auto* src_gv = llvm::dyn_cast<llvm::GlobalVariable>(src_base);
                if (dst_base != sret_arg || dst_off.isNegative() || !src_gv || !src_gv->isConstant() ||
                    !src_gv->hasDefinitiveInitializer() || src_off.isNegative()) {
                    ok = false; break;
                }
                const uint64_t src_total = dl.getTypeAllocSize(src_gv->getValueType()).getFixedValue();
                std::vector<uint8_t> tmp_img(src_total, 0), tmp_wr(src_total, 0);
                if (!serialize_llvm_constant(dl, src_gv->getInitializer(), 0, tmp_img, tmp_wr)) { ok = false; break; }
                const uint64_t so = src_off.getZExtValue();
                const uint64_t doff = dst_off.getZExtValue();
                const uint64_t n = len_ci->getZExtValue();
                if (so > src_total || n > src_total - so || doff > sret_size || n > sret_size - doff) { ok = false; break; }
                std::memcpy(image.data() + doff, tmp_img.data() + so, n);
                std::memset(written.data() + doff, 1, n);
                continue;
            }
            ok = false;
            break;
        }
        if (!ok) continue;
        bool all_written = true;
        for (uint8_t w : written) {
            if (!w) { all_written = false; break; }
        }
        if (!all_written) continue;

        auto* init = llvm::ConstantDataArray::get(mod.getContext(), llvm::ArrayRef<uint8_t>(image));
        auto* gv = new llvm::GlobalVariable(
            mod, init->getType(), /*isConstant=*/true,
            llvm::GlobalValue::PrivateLinkage, init,
            (".kova.rodata." + fn.getName()).str());
        gv->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
        const llvm::Align align = std::max(dl.getABITypeAlign(sret_ty), fn.getParamAlign(0).valueOrOne());
        gv->setAlignment(align);

        // Rewrite getter body to a single memcpy from .rodata for any mutable callers.
        fn.deleteBody();
        auto* bb = llvm::BasicBlock::Create(mod.getContext(), "entry", &fn);
        llvm::IRBuilder<> irb(bb);
        irb.CreateMemCpy(fn.getArg(0), align, gv, align, sret_size);
        irb.CreateRetVoid();

        // Replace read-only alloca call sites directly with the .rodata global.
        llvm::SmallVector<llvm::CallInst*, 8> calls;
        for (llvm::User* usr : fn.users()) {
            if (auto* ci = llvm::dyn_cast<llvm::CallInst>(usr)) {
                if (ci->getCalledFunction() == &fn && ci->arg_size() == 1) {
                    calls.push_back(ci);
                }
            }
        }
        for (llvm::CallInst* cb : calls) {
            auto* alloca = llvm::dyn_cast<llvm::AllocaInst>(cb->getArgOperand(0));
            if (!alloca || alloca->isArrayAllocation() || alloca->getAddressSpace() != gv->getAddressSpace()) continue;
            const auto alloca_sz = alloca->getAllocationSize(dl);
            if (!alloca_sz || !alloca_sz->isFixed() || alloca_sz->getFixedValue() != sret_size) continue;
            llvm::SmallVector<llvm::Instruction*, 4> lifetimes;
            if (!is_readonly_alloca_for_init(alloca, cb, lifetimes)) continue;
            for (llvm::Instruction* lt : lifetimes) lt->eraseFromParent();
            cb->eraseFromParent();
            alloca->replaceAllUsesWith(gv);
            alloca->eraseFromParent();
            promoted_any = true;
        }
        // Also fold any read-only stack copies `memcpy(dst_alloca, gv, sret_size)` into direct `.rodata` reads.
        llvm::SmallVector<llvm::MemCpyInst*, 8> copies;
        for (llvm::User* usr : gv->users()) {
            if (auto* mc = llvm::dyn_cast<llvm::MemCpyInst>(usr)) {
                if (!mc->isVolatile() && mc->getRawSource() == gv) {
                    if (auto* len_ci = llvm::dyn_cast<llvm::ConstantInt>(mc->getLength())) {
                        if (len_ci->getZExtValue() == sret_size) copies.push_back(mc);
                    }
                }
            }
        }
        for (llvm::MemCpyInst* mc : copies) {
            auto* dst_alloca = llvm::dyn_cast<llvm::AllocaInst>(mc->getRawDest());
            if (!dst_alloca || dst_alloca->isArrayAllocation() || dst_alloca->getAddressSpace() != gv->getAddressSpace()) continue;
            const auto dst_sz = dst_alloca->getAllocationSize(dl);
            if (!dst_sz || !dst_sz->isFixed() || dst_sz->getFixedValue() != sret_size) continue;
            llvm::SmallVector<llvm::Instruction*, 4> lifetimes;
            if (!is_readonly_alloca_for_init(dst_alloca, mc, lifetimes)) continue;
            for (llvm::Instruction* lt : lifetimes) lt->eraseFromParent();
            mc->eraseFromParent();
            dst_alloca->replaceAllUsesWith(gv);
            dst_alloca->eraseFromParent();
            promoted_any = true;
        }
    }
    return promoted_any;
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
    llvm::SmallVector<llvm::WeakVH, 8> const_sret_fns;
    if (level != llvm::OptimizationLevel::O0 && sanitizer == KOVA_LLVM_BRIDGE_SANITIZER_NONE) {
        for (auto& fn : *cgu.module) {
            if (is_const_sret_getter(fn) && !fn.hasFnAttribute(llvm::Attribute::NoInline)) {
                fn.addFnAttr(llvm::Attribute::NoInline);
                const_sret_fns.emplace_back(&fn);
            }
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
    auto run_with_const_promotion = [&]() {
        run_pipeline(*cgu.module, builder, pipeline);
        if (!const_sret_fns.empty()) {
            for (llvm::WeakVH& vh : const_sret_fns) {
                if (auto* fn = llvm::dyn_cast_or_null<llvm::Function>(static_cast<llvm::Value*>(vh))) {
                    fn->removeFnAttr(llvm::Attribute::NoInline);
                }
            }
            if (promote_const_sret_getters(*cgu.module)) {
                llvm::ModulePassManager cleanup;
                cleanup.addPass(llvm::createModuleToFunctionPassAdaptor(
                    builder.buildFunctionSimplificationPipeline(level, llvm::ThinOrFullLTOPhase::None)));
                run_pipeline(*cgu.module, builder, cleanup);
            }
        }
    };
    if (!remarks) {
        run_with_const_promotion();
        return;
    }
    auto prior = cgu.context.getDiagnosticHandler();
    cgu.context.setDiagnosticHandler(
        std::make_unique<VectorizationRemarkHandler>(cgu.llvm_error), /*RespectFilters=*/true);
    run_with_const_promotion();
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
        if (analysis && !kova::pir::validate_cgu_analysis(view, pir_blob, pir_size, analysis, lower_err))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, lower_err);

        kova::pir::PirLowerConfig cfg;
        cfg.analysis = analysis;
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
        return emit_in_worker(*cgu, output_path, split_dwarf_output_path, error);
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

#if defined(KOVA_LLVM_BRIDGE_HAS_JITLINK) && !defined(_WIN32)
namespace {

struct BridgeHotpatchMeta {
    uint32_t slot_index = 0;
    uint64_t addr_hint = 0;
    std::string entry_symbol;
    uint64_t resolved_entry_addr = 0;
    uint64_t eh_frame_addr = 0;
    uint64_t eh_frame_size = 0;
    uint64_t active_epoch = 0;
};

class BridgeUdsMemoryManager final : public llvm::jitlink::JITLinkMemoryManager {
public:
    BridgeUdsMemoryManager(int uds_fd, BridgeHotpatchMeta& meta)
        : UdsFd(uds_fd), Meta(meta) {}

    void allocate(const llvm::jitlink::JITLinkDylib*, llvm::jitlink::LinkGraph& G,
                  OnAllocatedFunction OnAllocated) override {
        constexpr uint64_t PageSize = 4096;
        llvm::jitlink::BasicLayout BL(G);
        auto SizesOrErr = BL.getContiguousPageBasedLayoutSizes(PageSize);
        if (!SizesOrErr) {
            OnAllocated(SizesOrErr.takeError());
            return;
        }
        uint64_t TotalBytes = SizesOrErr->total();
        if (TotalBytes == 0) TotalBytes = PageSize;

        struct { uint64_t total_bytes; uint64_t page_size; uint64_t addr_hint; } Req{
            TotalBytes, PageSize, Meta.addr_hint};
        keel_hp_wire_hdr_t Hdr{KEEL_HP_MAGIC, KEEL_HP_OP_RESERVE_SLAB, 0, sizeof(Req)};
        if (keel_hp_send_all(UdsFd, &Hdr, sizeof(Hdr)) != 0 ||
            keel_hp_send_all(UdsFd, &Req, sizeof(Req)) != 0) {
            OnAllocated(llvm::make_error<llvm::StringError>(
                "UDS RESERVE_SLAB send failed", llvm::inconvertibleErrorCode()));
            return;
        }
        struct { uint32_t status; uint32_t slab_id; uint64_t remote_base; } Resp{};
        if (keel_hp_recv_all(UdsFd, &Resp, sizeof(Resp)) != 0 || Resp.status != 0) {
            OnAllocated(llvm::make_error<llvm::StringError>(
                "UDS RESERVE_SLAB rejected", llvm::inconvertibleErrorCode()));
            return;
        }
        void* LocalSlab = ::mmap(nullptr, static_cast<size_t>(TotalBytes),
                                 PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (LocalSlab == MAP_FAILED) {
            OnAllocated(llvm::make_error<llvm::StringError>(
                "Local WorkingMem mmap failed", llvm::inconvertibleErrorCode()));
            return;
        }
        std::memset(LocalSlab, 0, static_cast<size_t>(TotalBytes));
        std::vector<keel_hp_wire_seg_t> SegDescs;
        uint64_t Offset = 0;
        for (auto& KV : BL.segments()) {
            const auto& AG = KV.first;
            auto& Seg = KV.second;
            uint64_t SegBytes = llvm::alignTo(Seg.ContentSize + Seg.ZeroFillSize, PageSize);
            if (SegBytes == 0) continue;
            Seg.WorkingMem = static_cast<char*>(LocalSlab) + Offset;
            Seg.Addr = llvm::orc::ExecutorAddr(Resp.remote_base + Offset);
            uint32_t ProtKind = KEEL_HP_PROT_RO;
            auto Prot = AG.getMemProt();
            using MemProt = decltype(Prot);
            using llvm::operator&;
            if ((Prot & MemProt::Exec) != MemProt::None) {
                ProtKind = KEEL_HP_PROT_RX;
            } else if ((Prot & MemProt::Write) != MemProt::None) {
                ProtKind = KEEL_HP_PROT_RW;
            }
            SegDescs.push_back(keel_hp_wire_seg_t{Offset, SegBytes, ProtKind, 0});
            Offset += SegBytes;
        }
        if (auto Err = BL.apply()) {
            ::munmap(LocalSlab, static_cast<size_t>(TotalBytes));
            OnAllocated(std::move(Err));
            return;
        }
        OnAllocated(std::make_unique<UdsAlloc>(
            UdsFd, Meta, Resp.slab_id, Resp.remote_base,
            LocalSlab, static_cast<size_t>(TotalBytes), std::move(SegDescs)));
    }

    void deallocate(std::vector<FinalizedAlloc> Allocs,
                    OnDeallocatedFunction OnDeallocated) override {
        for (auto& A : Allocs) A.release();
        OnDeallocated(llvm::Error::success());
    }

private:
    class UdsAlloc final : public InFlightAlloc {
    public:
        UdsAlloc(int fd, BridgeHotpatchMeta& meta, uint32_t slab_id, uint64_t remote_base,
                 void* local_slab, size_t total_bytes, std::vector<keel_hp_wire_seg_t> segs)
            : UdsFd(fd), Meta(meta), SlabId(slab_id), RemoteBase(remote_base),
              LocalSlab(local_slab), TotalBytes(total_bytes), Segs(std::move(segs)) {}

        ~UdsAlloc() override {
            if (LocalSlab) ::munmap(LocalSlab, TotalBytes);
        }

        void abandon(OnAbandonedFunction OnAbandoned) override {
            if (LocalSlab) {
                ::munmap(LocalSlab, TotalBytes);
                LocalSlab = nullptr;
            }
            OnAbandoned(llvm::Error::success());
        }

        void finalize(OnFinalizedFunction OnFinalized) override {
            struct {
                uint32_t slab_id;
                uint32_t slot_index;
                uint64_t entry_addr;
                uint64_t eh_frame_addr;
                uint64_t eh_frame_size;
                uint32_t num_segs;
                uint32_t pad;
            } CommitMeta{SlabId, Meta.slot_index, Meta.resolved_entry_addr,
                         Meta.eh_frame_addr, Meta.eh_frame_size,
                         static_cast<uint32_t>(Segs.size()), 0};
            uint32_t PayloadLen = static_cast<uint32_t>(
                sizeof(CommitMeta) + Segs.size() * sizeof(keel_hp_wire_seg_t) + TotalBytes);
            keel_hp_wire_hdr_t Hdr{KEEL_HP_MAGIC, KEEL_HP_OP_COMMIT_SLAB, 0, PayloadLen};
            bool ok = keel_hp_send_all(UdsFd, &Hdr, sizeof(Hdr)) == 0 &&
                      keel_hp_send_all(UdsFd, &CommitMeta, sizeof(CommitMeta)) == 0 &&
                      (Segs.empty() || keel_hp_send_all(UdsFd, Segs.data(),
                          Segs.size() * sizeof(keel_hp_wire_seg_t)) == 0) &&
                      keel_hp_send_all(UdsFd, LocalSlab, TotalBytes) == 0;
            ::munmap(LocalSlab, TotalBytes);
            LocalSlab = nullptr;
            if (!ok) {
                OnFinalized(llvm::make_error<llvm::StringError>(
                    "UDS COMMIT_SLAB send failed", llvm::inconvertibleErrorCode()));
                return;
            }
            struct { uint32_t status; uint32_t pad; uint64_t active_epoch; } Ack{};
            if (keel_hp_recv_all(UdsFd, &Ack, sizeof(Ack)) != 0 || Ack.status != 0) {
                OnFinalized(llvm::make_error<llvm::StringError>(
                    "UDS COMMIT_SLAB rejected", llvm::inconvertibleErrorCode()));
                return;
            }
            Meta.active_epoch = Ack.active_epoch;
            OnFinalized(FinalizedAlloc(llvm::orc::ExecutorAddr(RemoteBase)));
        }

    private:
        int UdsFd;
        BridgeHotpatchMeta& Meta;
        uint32_t SlabId;
        uint64_t RemoteBase;
        void* LocalSlab;
        size_t TotalBytes;
        std::vector<keel_hp_wire_seg_t> Segs;
    };

    int UdsFd;
    BridgeHotpatchMeta& Meta;
};

class BridgeUdsJITLinkContext final : public llvm::jitlink::JITLinkContext {
public:
    BridgeUdsJITLinkContext(llvm::jitlink::JITLinkMemoryManager& MM,
                            const std::unordered_map<std::string, uint64_t>& Syms,
                            BridgeHotpatchMeta& Meta, llvm::Error& OutErr)
        : JITLinkContext(nullptr), MemMgr(MM), RemoteSyms(Syms),
          SessionMeta(Meta), FinalErr(OutErr) {}

    llvm::jitlink::JITLinkMemoryManager& getMemoryManager() override { return MemMgr; }

    void notifyFailed(llvm::Error Err) override {
        FinalErr = llvm::joinErrors(std::move(FinalErr), std::move(Err));
    }

    void lookup(const LookupMap& Symbols,
                std::unique_ptr<llvm::jitlink::JITLinkAsyncLookupContinuation> LC) override {
        llvm::jitlink::AsyncLookupResult Res;
        for (const auto& KV : Symbols) {
            std::string Name = (*KV.first).str();
            auto It = RemoteSyms.find(Name);
            if (It == RemoteSyms.end() && !Name.empty() && Name[0] == '_') {
                It = RemoteSyms.find(Name.substr(1));
            }
            if (It == RemoteSyms.end()) {
                LC->run(llvm::make_error<llvm::StringError>(
                    "unresolved target symbol: " + Name, llvm::inconvertibleErrorCode()));
                return;
            }
            Res[KV.first] = llvm::orc::ExecutorSymbolDef(
                llvm::orc::ExecutorAddr(It->second),
                llvm::JITSymbolFlags::Exported | llvm::JITSymbolFlags::Callable);
        }
        LC->run(std::move(Res));
    }

    llvm::Error notifyResolved(llvm::jitlink::LinkGraph& G) override {
        for (llvm::jitlink::Symbol* S : G.defined_symbols()) {
            if (S->hasName() && (*S->getName() == SessionMeta.entry_symbol ||
                                 *S->getName() == ("_" + SessionMeta.entry_symbol))) {
                SessionMeta.resolved_entry_addr = S->getAddress().getValue();
            }
        }
        if (llvm::jitlink::Section* EHF = llvm::jitlink::getEHFrameSection(G)) {
            llvm::jitlink::SectionRange R(*EHF);
            if (!R.empty()) {
                uint64_t Start = R.getFirstBlock()->getAddress().getValue();
                uint64_t End = R.getLastBlock()->getAddress().getValue() +
                               R.getLastBlock()->getSize();
                SessionMeta.eh_frame_addr = Start;
                SessionMeta.eh_frame_size = End - Start;
            }
        }
        if (SessionMeta.resolved_entry_addr == 0) {
            return llvm::make_error<llvm::StringError>(
                "entry symbol not found: " + SessionMeta.entry_symbol,
                llvm::inconvertibleErrorCode());
        }
        return llvm::Error::success();
    }

    void notifyFinalized(llvm::jitlink::JITLinkMemoryManager::FinalizedAlloc FA) override {
        FA.release();
    }

    llvm::jitlink::LinkGraphPassFunction getMarkLivePass(const llvm::Triple&) const override {
        return llvm::jitlink::markAllSymbolsLive;
    }

private:
    llvm::jitlink::JITLinkMemoryManager& MemMgr;
    const std::unordered_map<std::string, uint64_t>& RemoteSyms;
    BridgeHotpatchMeta& SessionMeta;
    llvm::Error& FinalErr;
};

Status run_jitlink_uds(const char* object_path, const char* uds_socket_path,
                       const char* entry_symbol, uint32_t slot_index, uint64_t addr_hint,
                       uint64_t* out_entry_addr, uint64_t* out_epoch, Error* error) {
    auto BufOrErr = llvm::MemoryBuffer::getFile(object_path);
    if (!BufOrErr)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot open hotpatch object");
    auto SSP = std::make_shared<llvm::orc::SymbolStringPool>();
    auto GraphOrErr = llvm::jitlink::createLinkGraphFromObject((*BufOrErr)->getMemBufferRef(), SSP);
    if (!GraphOrErr)
        return fail(error, KOVA_LLVM_BRIDGE_EMIT_FAILED, llvm::toString(GraphOrErr.takeError()));

    int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "socket(AF_UNIX) failed");
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    if (std::strlen(uds_socket_path) >= sizeof(addr.sun_path)) {
        ::close(fd);
        return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "UDS socket path too long");
    }
    std::memcpy(addr.sun_path, uds_socket_path, std::strlen(uds_socket_path));
    if (::connect(fd, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr)) != 0) {
        ::close(fd);
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot connect to UDS hotpatch listener");
    }

    keel_hp_wire_hdr_t qhdr{KEEL_HP_MAGIC, KEEL_HP_OP_QUERY_SYMBOLS, 0, 0};
    uint32_t sym_count = 0;
    if (keel_hp_send_all(fd, &qhdr, sizeof(qhdr)) != 0 ||
        keel_hp_recv_all(fd, &sym_count, sizeof(sym_count)) != 0 || sym_count > 4096u) {
        ::close(fd);
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "KLHP QUERY_SYMBOLS failed");
    }
    std::unordered_map<std::string, uint64_t> remote_syms;
    for (uint32_t i = 0; i < sym_count; ++i) {
        keel_hp_wire_export_t es{};
        if (keel_hp_recv_all(fd, &es, sizeof(es)) != 0) {
            ::close(fd);
            return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "KLHP QUERY_SYMBOLS payload failed");
        }
        remote_syms[std::string(es.name, strnlen(es.name, sizeof(es.name)))] = es.addr;
    }

    BridgeHotpatchMeta meta;
    meta.slot_index = slot_index;
    meta.addr_hint = addr_hint;
    meta.entry_symbol = entry_symbol;
    BridgeUdsMemoryManager mem_mgr(fd, meta);
    llvm::Error link_err = llvm::Error::success();
    llvm::ErrorAsOutParameter eop(&link_err);
    auto ctx = std::make_unique<BridgeUdsJITLinkContext>(mem_mgr, remote_syms, meta, link_err);
    llvm::jitlink::link(std::move(*GraphOrErr), std::move(ctx));
    ::close(fd);

    if (link_err)
        return fail(error, KOVA_LLVM_BRIDGE_LINK_FAILED, llvm::toString(std::move(link_err)));
    if (out_entry_addr) *out_entry_addr = meta.resolved_entry_addr;
    if (out_epoch) *out_epoch = meta.active_epoch;
    return KOVA_LLVM_BRIDGE_OK;
}

} // namespace
#endif

extern "C" Status kova_llvm_bridge_jitlink_hotpatch(
    const char* object_path, const char* uds_socket_path,
    const char* entry_symbol, uint32_t slot_index, uint64_t addr_hint,
    uint64_t* out_entry_addr, uint64_t* out_epoch, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (out_entry_addr) *out_entry_addr = 0;
        if (out_epoch) *out_epoch = 0;
        if (!nonempty(object_path) || !nonempty(uds_socket_path) || !nonempty(entry_symbol))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "invalid jitlink hotpatch argument");
#if defined(KOVA_LLVM_BRIDGE_HAS_JITLINK) && !defined(_WIN32)
        return run_jitlink_uds(object_path, uds_socket_path, entry_symbol,
                               slot_index, addr_hint, out_entry_addr, out_epoch, error);
#else
        char err_msg[512] = {0};
        const int32_t rc = keel_hp_relocate_object_uds(
            object_path, uds_socket_path, entry_symbol, slot_index, addr_hint,
            out_entry_addr, out_epoch, err_msg, sizeof(err_msg));
        if (rc != 0)
            return fail(error, rc, err_msg[0] ? err_msg : "UDS hotpatch object relocation failed");
        return KOVA_LLVM_BRIDGE_OK;
#endif
    });
}

#if defined(KOVA_LLVM_BRIDGE_HAS_ORC_JIT_RUN)
namespace {

struct OrcJitChildError {
    Status status;
    char message[sizeof(Error::message)];
};

#if defined(__APPLE__)
void populate_macho_symtab(const std::string& dylib_path,
                           llvm::DenseMap<llvm::StringRef, uint64_t>& out) {
    char target_buf[PATH_MAX];
    std::string target_real =
        ::realpath(dylib_path.c_str(), target_buf) ? std::string(target_buf) : dylib_path;
    const uint32_t count = ::_dyld_image_count();
    for (uint32_t idx = count; idx > 0; --idx) {
        const uint32_t i = idx - 1;
        const char* img_name = ::_dyld_get_image_name(i);
        if (!img_name) continue;
        bool matched = (target_real == img_name);
        if (!matched) {
            char img_buf[PATH_MAX];
            if (::realpath(img_name, img_buf) && target_real == img_buf)
                matched = true;
        }
        if (!matched) continue;
        const auto* hdr = reinterpret_cast<const struct mach_header_64*>(::_dyld_get_image_header(i));
        if (!hdr || hdr->magic != MH_MAGIC_64) return;
        const intptr_t slide = ::_dyld_get_image_vmaddr_slide(i);
        const struct segment_command_64* linkedit_seg = nullptr;
        const struct symtab_command* symtab_cmd = nullptr;
        const uint8_t* cmd_ptr = reinterpret_cast<const uint8_t*>(hdr + 1);
        for (uint32_t c = 0; c < hdr->ncmds; ++c) {
            const auto* lc = reinterpret_cast<const struct load_command*>(cmd_ptr);
            if (lc->cmd == LC_SEGMENT_64) {
                const auto* seg = reinterpret_cast<const struct segment_command_64*>(cmd_ptr);
                if (std::strcmp(seg->segname, SEG_LINKEDIT) == 0)
                    linkedit_seg = seg;
            } else if (lc->cmd == LC_SYMTAB) {
                symtab_cmd = reinterpret_cast<const struct symtab_command*>(cmd_ptr);
            }
            cmd_ptr += lc->cmdsize;
        }
        if (!linkedit_seg || !symtab_cmd || symtab_cmd->nsyms == 0) return;
        const uintptr_t linkedit_base = static_cast<uintptr_t>(
            static_cast<intptr_t>(linkedit_seg->vmaddr) + slide -
            static_cast<intptr_t>(linkedit_seg->fileoff));
        const auto* syms = reinterpret_cast<const struct nlist_64*>(linkedit_base + symtab_cmd->symoff);
        const char* strtab = reinterpret_cast<const char*>(linkedit_base + symtab_cmd->stroff);
        out.reserve(symtab_cmd->nsyms / 2);
        for (uint32_t s = 0; s < symtab_cmd->nsyms; ++s) {
            const uint8_t ntype = syms[s].n_type;
            if ((ntype & N_STAB) != 0) continue;
            if ((ntype & N_TYPE) != N_SECT) continue;
            if ((ntype & (N_EXT | N_PEXT)) == 0) continue;
            if (syms[s].n_un.n_strx == 0 || syms[s].n_un.n_strx >= symtab_cmd->strsize) continue;
            const char* name = strtab + syms[s].n_un.n_strx;
            if (!*name) continue;
            const uint64_t addr = static_cast<uint64_t>(static_cast<intptr_t>(syms[s].n_value) + slide);
            out.try_emplace(llvm::StringRef(name), addr);
        }
        return;
    }
}
#endif

class OrcRuntimeDylibGenerator final : public llvm::orc::DefinitionGenerator {
public:
    OrcRuntimeDylibGenerator(void* dl_handle, char global_prefix,
                             llvm::DenseMap<llvm::StringRef, uint64_t> symtab)
        : dl_handle_(dl_handle), global_prefix_(global_prefix), symtab_(std::move(symtab)) {}

    static llvm::Expected<std::unique_ptr<OrcRuntimeDylibGenerator>>
    load(const std::string& dylib_path, char global_prefix) {
        void* handle = ::dlopen(dylib_path.c_str(), RTLD_LAZY | RTLD_LOCAL);
        if (!handle) {
            const char* err = ::dlerror();
            return llvm::make_error<llvm::StringError>(
                std::string("dlopen failed: ") + (err ? err : "unknown error"),
                llvm::inconvertibleErrorCode());
        }
        llvm::DenseMap<llvm::StringRef, uint64_t> symtab;
#if defined(__APPLE__)
        populate_macho_symtab(dylib_path, symtab);
#endif
        return std::make_unique<OrcRuntimeDylibGenerator>(handle, global_prefix, std::move(symtab));
    }

    llvm::Error tryToGenerate(llvm::orc::LookupState&, llvm::orc::LookupKind,
                              llvm::orc::JITDylib& jd, llvm::orc::JITDylibLookupFlags,
                              const llvm::orc::SymbolLookupSet& symbols) override {
        llvm::orc::SymbolMap found;
        for (const auto& kv : symbols) {
            llvm::StringRef mangled = *kv.first;
            llvm::StringRef unmangled = mangled;
            if (global_prefix_ != '\0' &&
                unmangled.starts_with(llvm::StringRef(&global_prefix_, 1)))
                unmangled = unmangled.drop_front(1);
            uint64_t addr = 0;
            if (void* sym = ::dlsym(dl_handle_, unmangled.str().c_str())) {
                addr = reinterpret_cast<uint64_t>(sym);
            } else {
                auto it = symtab_.find(mangled);
                if (it != symtab_.end())
                    addr = it->second;
            }
            if (addr != 0) {
                found[kv.first] = llvm::orc::ExecutorSymbolDef(
                    llvm::orc::ExecutorAddr(addr), llvm::JITSymbolFlags::Exported);
            }
        }
        if (found.empty())
            return llvm::Error::success();
        return jd.define(llvm::orc::absoluteSymbols(std::move(found)));
    }

private:
    void* dl_handle_;
    char global_prefix_;
    llvm::DenseMap<llvm::StringRef, uint64_t> symtab_;
};

bool orc_object_requires_native_link(llvm::MemoryBufferRef buf) {
    auto obj_or_err = llvm::object::ObjectFile::createObjectFile(buf);
    if (!obj_or_err) {
        llvm::consumeError(obj_or_err.takeError());
        return false;
    }
    const llvm::object::ObjectFile* obj = obj_or_err->get();
    if (const auto* macho = llvm::dyn_cast<llvm::object::MachOObjectFile>(obj)) {
        for (const auto& sec : macho->sections()) {
            const unsigned sec_type = macho->getSectionType(sec);
            // Mach-O thread-local section types: S_THREAD_LOCAL_REGULAR (0x11)
            // through S_THREAD_LOCAL_INIT_FUNCTION_POINTERS (0x15).
            if (sec_type >= 0x11u && sec_type <= 0x15u)
                return true;
        }
        // Isolated workers use runtime TLS even when the user object has no
        // TLS sections. Their arena cache teardown can crash in the forked
        // macOS JIT child. Use the driver's native executable fallback.
        for (const auto& symbol : macho->symbols()) {
            auto name = symbol.getName();
            if (!name) {
                llvm::consumeError(name.takeError());
                continue;
            }
            if (*name == "_keel_vthread_isolated_create")
                return true;
        }
        return false;
    }
    if (const auto* elf = llvm::dyn_cast<llvm::object::ELFObjectFileBase>(obj)) {
        for (const auto& sec : elf->sections()) {
            if ((llvm::object::ELFSectionRef(sec).getFlags() & llvm::ELF::SHF_TLS) != 0)
                return true;
        }
    }
    return false;
}

[[noreturn]] void orc_child_fail(int pipe_fd, Status status, llvm::StringRef message) noexcept {
    OrcJitChildError payload{};
    payload.status = status;
    const auto prefix = message.take_front(sizeof(payload.message) - 1);
    if (!prefix.empty())
        std::memcpy(payload.message, prefix.data(), prefix.size());
    payload.message[prefix.size()] = '\0';
    const char* ptr = reinterpret_cast<const char*>(&payload);
    size_t remaining = sizeof(payload);
    while (remaining > 0) {
        const ssize_t n = ::write(pipe_fd, ptr, remaining);
        if (n > 0) {
            ptr += n;
            remaining -= static_cast<size_t>(n);
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            break;
        }
    }
    ::close(pipe_fd);
    ::_exit(127);
}

Status run_orc_jit_objects(const char* const* object_paths, size_t object_count,
                           const char* runtime_dylib_path, int argc,
                           const char* const* argv, int* out_exit_code, Error* error) {
    std::vector<std::unique_ptr<llvm::MemoryBuffer>> buffers;
    buffers.reserve(object_count);
    for (size_t i = 0; i < object_count; ++i) {
        if (!nonempty(object_paths[i]))
            return fail(error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT, "ORC JIT object path must be nonempty");
        auto buf_or_err = llvm::MemoryBuffer::getFile(object_paths[i]);
        if (!buf_or_err) {
            return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR,
                        "cannot open object " + std::string(object_paths[i]) + ": " +
                            buf_or_err.getError().message());
        }
        if (orc_object_requires_native_link((*buf_or_err)->getMemBufferRef())) {
            return fail(error, KOVA_LLVM_BRIDGE_UNSUPPORTED_TARGET,
                        "native linking required for TLS sections or macOS isolated workers");
        }
        buffers.push_back(std::move(*buf_or_err));
    }

    std::vector<std::string> dylib_paths;
    if (nonempty(runtime_dylib_path)) {
        llvm::SmallVector<llvm::StringRef, 4> parts;
        llvm::StringRef(runtime_dylib_path).split(parts, '\n', /*MaxSplit=*/-1, /*KeepEmpty=*/false);
        for (llvm::StringRef part : parts) {
            if (part.empty()) continue;
            if (!llvm::sys::fs::exists(part))
                return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR,
                            "cannot open runtime dylib: " + part.str());
            dylib_paths.push_back(part.str());
        }
    }

    std::fflush(nullptr);
    int err_pipe[2] = {-1, -1};
    if (::pipe(err_pipe) != 0)
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "pipe() failed for ORC JIT child");

    const pid_t pid = ::fork();
    if (pid < 0) {
        ::close(err_pipe[0]);
        ::close(err_pipe[1]);
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "fork() failed for ORC JIT child");
    }

    if (pid == 0) {
        ::close(err_pipe[0]);
        try {
            initialize_targets();
            auto jit_or_err = llvm::orc::LLJITBuilder().create();
            if (!jit_or_err)
                orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_INTERNAL_ERROR,
                               "LLJIT create failed: " + llvm::toString(jit_or_err.takeError()));
            auto jit = std::move(*jit_or_err);
            const char global_prefix = jit->getDataLayout().getGlobalPrefix();
            llvm::orc::JITDylib& main_jd = jit->getMainJITDylib();

            for (const std::string& dylib_path : dylib_paths) {
                auto gen_or_err = OrcRuntimeDylibGenerator::load(dylib_path, global_prefix);
                if (!gen_or_err)
                    orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                                   "cannot load runtime dylib " + dylib_path + ": " +
                                       llvm::toString(gen_or_err.takeError()));
                main_jd.addGenerator(std::move(*gen_or_err));
            }

            if (!jit->getProcessSymbolsJITDylib()) {
                auto proc_or_err =
                    llvm::orc::DynamicLibrarySearchGenerator::GetForCurrentProcess(global_prefix);
                if (!proc_or_err)
                    orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                                   "cannot attach process symbols: " +
                                       llvm::toString(proc_or_err.takeError()));
                main_jd.addGenerator(std::move(*proc_or_err));
            }

            for (auto& buf : buffers) {
                if (auto err = jit->addObjectFile(std::move(buf)))
                    orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                                   "addObjectFile failed: " + llvm::toString(std::move(err)));
            }

            auto sym_or_err = jit->getExecutionSession().lookup(
                llvm::orc::makeJITDylibSearchOrder(
                    &main_jd, llvm::orc::JITDylibLookupFlags::MatchAllSymbols),
                jit->mangleAndIntern("main"));
            if (!sym_or_err)
                orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                               "lookup(main) failed: " + llvm::toString(sym_or_err.takeError()));

            using MainFn = int (*)(int, char**);
            MainFn main_fn = sym_or_err->getAddress().toPtr<MainFn>();
            if (!main_fn)
                orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_LINK_FAILED,
                               "resolved main symbol is null");

            // Closing the error pipe signals the parent that JIT linking succeeded.
            ::close(err_pipe[1]);

            std::vector<char*> c_argv;
            char default_arg0[] = "program";
            if (argc > 0 && argv != nullptr) {
                c_argv.reserve(static_cast<size_t>(argc) + 1);
                for (int i = 0; i < argc; ++i)
                    c_argv.push_back(const_cast<char*>(argv[i] ? argv[i] : ""));
                c_argv.push_back(nullptr);
            } else {
                c_argv.push_back(default_arg0);
                c_argv.push_back(nullptr);
            }
            const int c_argc = static_cast<int>(c_argv.size()) - 1;
            const int rc = main_fn(c_argc, c_argv.data());
            std::fflush(nullptr);
            ::_exit(rc & 0xff);
        } catch (const std::exception& ex) {
            orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_INTERNAL_ERROR, ex.what());
        } catch (...) {
            orc_child_fail(err_pipe[1], KOVA_LLVM_BRIDGE_INTERNAL_ERROR,
                           "unexpected exception in ORC JIT child");
        }
    }

    ::close(err_pipe[1]);
    OrcJitChildError child_err{};
    char* dst = reinterpret_cast<char*>(&child_err);
    size_t received = 0;
    while (received < sizeof(child_err)) {
        const ssize_t n = ::read(err_pipe[0], dst + received, sizeof(child_err) - received);
        if (n > 0) {
            received += static_cast<size_t>(n);
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            break;
        }
    }
    ::close(err_pipe[0]);

    int wstatus = 0;
    pid_t waited = -1;
    do {
        waited = ::waitpid(pid, &wstatus, 0);
    } while (waited < 0 && errno == EINTR);

    if (received == sizeof(child_err)) {
        child_err.message[sizeof(child_err.message) - 1] = '\0';
        return fail(error, child_err.status, child_err.message);
    }
    if (waited < 0)
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "waitpid() failed for ORC JIT child");

    if (WIFEXITED(wstatus)) {
        *out_exit_code = WEXITSTATUS(wstatus);
    } else if (WIFSIGNALED(wstatus)) {
        *out_exit_code = 128 + WTERMSIG(wstatus);
    } else {
        *out_exit_code = 1;
    }
    return KOVA_LLVM_BRIDGE_OK;
}

} // namespace
#endif

extern "C" Status kova_llvm_bridge_jit_run_objects(
    const char* const* object_paths, size_t object_count,
    const char* runtime_dylib_path, int argc, const char* const* argv,
    int* out_exit_code, char* error_buf) {
    Error error{};
    const Status status = call_bridge(&error, [&]() -> Status {
        if (out_exit_code) *out_exit_code = 0;
        if (!object_paths || object_count == 0 || !out_exit_code || argc < 0 ||
            (argc > 0 && !argv))
            return fail(&error, KOVA_LLVM_BRIDGE_INVALID_ARGUMENT,
                        "invalid ORC JIT run arguments");
#if defined(KOVA_LLVM_BRIDGE_HAS_ORC_JIT_RUN)
        return run_orc_jit_objects(object_paths, object_count, runtime_dylib_path,
                                   argc, argv, out_exit_code, &error);
#else
        (void)runtime_dylib_path;
        return fail(&error, KOVA_LLVM_BRIDGE_UNAVAILABLE,
                    "ORC JIT execution path is unavailable on this host build");
#endif
    });
    if (error_buf) {
        const size_t len = std::strlen(error.message);
        std::memcpy(error_buf, error.message, len + 1);
    }
    return status;
}

namespace {

auto native_link() {
#if defined(__APPLE__)
    return &lld::macho::link;
#elif defined(_WIN32)
    return &lld::coff::link;
#else
    return &lld::elf::link;
#endif
}

Status emit_worker_request(llvm::ArrayRef<const char*> args, Error* error) {
    unsigned level;
    unsigned pic;
    if ((args.size() != 7 && args.size() != 8) || llvm::StringRef(args[2]).getAsInteger(10, level) ||
        llvm::StringRef(args[3]).getAsInteger(10, pic))
        return fail(error, KOVA_LLVM_BRIDGE_INTERNAL_ERROR, "invalid LLVM worker emission request");
    const llvm::Triple triple(args[1]);
    kova_llvm_bridge_target_kind kind = KOVA_LLVM_BRIDGE_NATIVE;
    if (triple.isWasm())
        kind = triple.isArch64Bit() ? KOVA_LLVM_BRIDGE_WASM64 : KOVA_LLVM_BRIDGE_WASM32;
    const kova_llvm_bridge_cgu_options options{{kind, args[1]}, level, pic, *args[4] ? args[4] : nullptr};
    kova_llvm_bridge_cgu* handle = nullptr;
    const auto status = kova_llvm_bridge_cgu_create_with_cpu(&options, args.size() == 8 ? args[7] : nullptr, &handle, error);
    if (status != KOVA_LLVM_BRIDGE_OK)
        return status;
    const std::unique_ptr<kova_llvm_bridge_cgu> cgu(handle);
    const auto bitcode = llvm::MemoryBuffer::getFile(args[0]);
    if (!bitcode)
        return fail(error, KOVA_LLVM_BRIDGE_IO_ERROR, "cannot read LLVM worker module: " + bitcode.getError().message());
    auto module = llvm::parseBitcodeFile((*bitcode)->getMemBufferRef(), cgu->context);
    if (!module)
        return fail(error, KOVA_LLVM_BRIDGE_EMIT_FAILED, llvm::toString(module.takeError()));
    cgu->module = std::move(*module);
    return emit_object_direct(*cgu, args[5], *args[6] ? args[6] : nullptr, error);
}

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
    if (operation == "emit-v1" || operation == "emit-v2")
        return emit_worker_request(args, error);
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

// Dec-21 Stage-0 bootstrap seed compatibility forwarding aliases.
extern "C" {
int32_t keel_llvm_bridge_worker_entry(const char* request_path) { return kova_llvm_bridge_worker_entry(request_path); }
int64_t keel_llvm_bridge_gzip_size(const uint8_t* data, int64_t size) { return kova_llvm_bridge_gzip_size(data, size); }
kova_llvm_bridge_status keel_llvm_bridge_wasm_symbols(const char* path, const char* output_path, kova_llvm_bridge_error* error) { return kova_llvm_bridge_wasm_symbols(path, output_path, error); }
kova_llvm_bridge_status keel_llvm_bridge_default_host_triple(char* buf, size_t cap) { return kova_llvm_bridge_default_host_triple(buf, cap); }
kova_llvm_bridge_status keel_llvm_bridge_host_cpu_profile(char* buf, size_t cap) { return kova_llvm_bridge_host_cpu_profile(buf, cap); }
int32_t keel_llvm_bridge_is_host_target(const char* triple) { return kova_llvm_bridge_is_host_target(triple); }
kova_llvm_bridge_status keel_llvm_bridge_canonical_layout_target(const char* triple, char* buf, size_t cap) { return kova_llvm_bridge_canonical_layout_target(triple, buf, cap); }
kova_llvm_bridge_status keel_llvm_bridge_layout_query(const char* triple, const char* ir_decls, const char* type_name, uint64_t* out_size, uint64_t* out_align, char* out_field_offsets_json, size_t json_cap, kova_llvm_bridge_error* error) { return kova_llvm_bridge_layout_query(triple, ir_decls, type_name, out_size, out_align, out_field_offsets_json, json_cap, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_create(const kova_llvm_bridge_cgu_options* options, kova_llvm_bridge_cgu** out_cgu, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_create(options, out_cgu, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_create_with_cpu(const kova_llvm_bridge_cgu_options* options, const char* target_cpu, kova_llvm_bridge_cgu** out_cgu, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_create_with_cpu(options, target_cpu, out_cgu, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_get_target_info(const kova_llvm_bridge_cgu* cgu, kova_llvm_bridge_target_info* out_target, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_get_target_info(cgu, out_target, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_load_ir(kova_llvm_bridge_cgu* cgu, const char* ir, size_t ir_size, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_load_ir(cgu, ir, ir_size, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_lower_pir(kova_llvm_bridge_cgu* cgu, const uint8_t* pir_blob, size_t pir_size, const kova_llvm_bridge_pir_options* options, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_lower_pir(cgu, pir_blob, pir_size, options, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_load_portable_bitcode(kova_llvm_bridge_cgu* cgu, const char* path, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_load_portable_bitcode(cgu, path, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_optimize(kova_llvm_bridge_cgu* cgu, uint32_t opt_level, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_optimize(cgu, opt_level, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_optimize_sanitized(kova_llvm_bridge_cgu* cgu, uint32_t opt_level, uint32_t sanitizer, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_optimize_sanitized(cgu, opt_level, sanitizer, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_run_coroutine_passes(kova_llvm_bridge_cgu* cgu, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_run_coroutine_passes(cgu, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_ir(kova_llvm_bridge_cgu* cgu, const char* output_path, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_emit_ir(cgu, output_path, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_bitcode(kova_llvm_bridge_cgu* cgu, const char* output_path, uint32_t thin_lto, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_emit_bitcode(cgu, output_path, thin_lto, error); }
kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_object(kova_llvm_bridge_cgu* cgu, const char* output_path, const char* split_dwarf_output_path, kova_llvm_bridge_error* error) { return kova_llvm_bridge_cgu_emit_object(cgu, output_path, split_dwarf_output_path, error); }
void keel_llvm_bridge_cgu_destroy(kova_llvm_bridge_cgu* cgu) { kova_llvm_bridge_cgu_destroy(cgu); }
kova_llvm_bridge_status keel_llvm_bridge_write_archive(const char* output_path, const char* const* member_paths, size_t member_count, kova_llvm_bridge_error* error) { return kova_llvm_bridge_write_archive(output_path, member_paths, member_count, error); }
kova_llvm_bridge_status keel_llvm_bridge_link_native(const kova_llvm_bridge_link_options* options, kova_llvm_bridge_error* error) { return kova_llvm_bridge_link_native(options, error); }
kova_llvm_bridge_status keel_llvm_bridge_link_wasm(const kova_llvm_bridge_link_options* options, kova_llvm_bridge_error* error) { return kova_llvm_bridge_link_wasm(options, error); }
kova_llvm_bridge_status keel_llvm_bridge_jitlink_hotpatch(const char* object_path, const char* uds_socket_path, const char* entry_symbol, uint32_t slot_index, uint64_t addr_hint, uint64_t* out_entry_addr, uint64_t* out_epoch, kova_llvm_bridge_error* error) { return kova_llvm_bridge_jitlink_hotpatch(object_path, uds_socket_path, entry_symbol, slot_index, addr_hint, out_entry_addr, out_epoch, error); }
kova_llvm_bridge_status keel_llvm_bridge_jit_run_objects(const char* const* object_paths, size_t object_count, const char* runtime_dylib_path, int argc, const char* const* argv, int* out_exit_code, char* error_buf) { return kova_llvm_bridge_jit_run_objects(object_paths, object_count, runtime_dylib_path, argc, argv, out_exit_code, error_buf); }
}
