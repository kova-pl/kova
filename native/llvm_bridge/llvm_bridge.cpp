#include "llvm_bridge.h"

#include <lld/Common/Driver.h>
#include <llvm/ADT/STLExtras.h>
#include <llvm/ADT/SmallString.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/AsmParser/Parser.h>
#include <llvm/AsmParser/SlotMapping.h>
#include <llvm/BinaryFormat/Magic.h>
#include <llvm/Bitcode/BitcodeReader.h>
#include <llvm/Bitcode/BitcodeWriter.h>
#include <llvm/IR/DataLayout.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/DiagnosticInfo.h>
#include <llvm/IR/DiagnosticPrinter.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/MC/TargetRegistry.h>
#include <llvm/Object/Archive.h>
#include <llvm/Object/ArchiveWriter.h>
#include <llvm/Object/Wasm.h>
#ifdef _WIN32
#include <llvm/Option/ArgList.h>
#include <llvm/Option/OptTable.h>
#endif
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/CommandLine.h>
#include <llvm/Support/Compression.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/InitLLVM.h>
#include <llvm/Support/JSON.h>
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
#include <llvm/Transforms/Coroutines/CoroCleanup.h>
#include <llvm/Transforms/Coroutines/CoroEarly.h>
#include <llvm/Transforms/Coroutines/CoroElide.h>
#include <llvm/Transforms/Coroutines/CoroSplit.h>
#include <llvm/Transforms/IPO/GlobalDCE.h>
#include <llvm/Transforms/IPO/ThinLTOBitcodeWriter.h>
#include <llvm/Transforms/Utils/AssignGUID.h>
#include <llvm/Transforms/Utils/CanonicalizeAliases.h>
#include <llvm/Transforms/Utils/Cloning.h>
#include <llvm/Transforms/Utils/NameAnonGlobals.h>

#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <initializer_list>
#include <memory>
#include <optional>
#include <string>
#include <system_error>
#include <utility>
#include <vector>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#else
#include <pthread.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif
#endif

LLD_HAS_DRIVER(wasm)
#if defined(__APPLE__)
LLD_HAS_DRIVER(macho)
#elif defined(_WIN32)
LLD_HAS_DRIVER(coff)
// lldCOFF provides this table, but SDKs do not install COFF/Driver.h.
namespace lld::coff {
class COFFOptTable : public llvm::opt::GenericOptTable {
public:
    COFFOptTable();
};
} // namespace lld::coff
#else
LLD_HAS_DRIVER(elf)
#endif

struct keel_llvm_bridge_cgu {
    enum class State { Created, Loaded, Optimized, Finished };
    State state = State::Created;
    std::string triple;
    std::string data_layout;
    std::string split_dwarf_name;
    std::string llvm_error;

    // Reverse member order releases the module, context, then target machine.
    std::unique_ptr<llvm::TargetMachine> machine;
    llvm::LLVMContext context;
    std::unique_ptr<llvm::Module> module;
};

namespace {

using Status = keel_llvm_bridge_status;
using Error = keel_llvm_bridge_error;
using State = keel_llvm_bridge_cgu::State;

constexpr int worker_status_base = 64;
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
        return fail(error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR, exception.what());
    } catch (...) {
        return fail(error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR, "unexpected LLVM bridge exception");
    }
}

template <typename Fn>
auto run_with_worker_stack(Fn&& fn) -> decltype(fn()) {
#ifdef _WIN32
    return fn();
#else
    using Result = decltype(fn());
    struct StackTask { Fn* fn; std::optional<Result> out; std::exception_ptr err; } task{&fn, std::nullopt, nullptr};
    pthread_attr_t attr;
    if (::pthread_attr_init(&attr) != 0) return fn();
    constexpr size_t kMinStackBytes = 8u * 1024u * 1024u;
    size_t cur = 0;
    if (::pthread_attr_getstacksize(&attr, &cur) == 0 && cur < kMinStackBytes)
        (void)::pthread_attr_setstacksize(&attr, kMinStackBytes);
    pthread_t th;
    const int rc = ::pthread_create(&th, &attr, [](void* p) -> void* {
        auto* t = static_cast<StackTask*>(p);
        try { t->out.emplace((*t->fn)()); } catch (...) { t->err = std::current_exception(); }
        return nullptr;
    }, &task);
    (void)::pthread_attr_destroy(&attr);
    if (rc != 0) return fn();
    (void)::pthread_join(th, nullptr);
    if (task.err) std::rethrow_exception(task.err);
    return std::move(*task.out);
#endif
}

bool nonempty(const char* text) { return text && *text; }

bool has_loaded_module(State state) { return state == State::Loaded || state == State::Optimized; }

Status copy_output(llvm::StringRef value, char* buf, size_t cap, Error* error) {
    if (!buf || value.size() >= cap)
        return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "output buffer is missing or too small");
    std::memcpy(buf, value.data(), value.size());
    buf[value.size()] = '\0';
    return KEEL_LLVM_BRIDGE_OK;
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

void initialize_targets() {
    static const bool initialized = [] {
        llvm::InitializeNativeTarget();
        llvm::InitializeNativeTargetAsmPrinter();
        llvm::InitializeNativeTargetAsmParser();
#if defined(__x86_64__) || defined(_M_X64)
        LLVMInitializeX86TargetMC();
#elif defined(__aarch64__) || defined(_M_ARM64)
        LLVMInitializeAArch64TargetMC();
#endif
#ifndef KEEL_LLVM_DISABLE_WASM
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

llvm::Triple host_triple() { return llvm::Triple(llvm::Triple::normalize(llvm::sys::getDefaultTargetTriple())); }

Status resolve_target(const keel_llvm_bridge_target& target, llvm::Triple& triple, Error* error) {
    switch (target.kind) {
    case KEEL_LLVM_BRIDGE_NATIVE:
        triple = nonempty(target.triple) ? llvm::Triple(llvm::Triple::normalize(target.triple))
                                         : host_triple();
        if (triple.getArch() != llvm::Triple::UnknownArch && !triple.isWasm() &&
            !triple.isOSBinFormatWasm())
            return KEEL_LLVM_BRIDGE_OK;
        return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "expected a native target triple");
    case KEEL_LLVM_BRIDGE_WASM32:
    case KEEL_LLVM_BRIDGE_WASM64: {
        if (!nonempty(target.triple))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "Wasm requires an explicit triple");
        triple = llvm::Triple(llvm::Triple::normalize(target.triple));
        const auto arch = target.kind == KEEL_LLVM_BRIDGE_WASM32 ? llvm::Triple::wasm32
                                                                 : llvm::Triple::wasm64;
        if (triple.getArch() == arch && triple.isOSBinFormatWasm())
            return KEEL_LLVM_BRIDGE_OK;
        return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET,
                    "Wasm triple does not match the selected pointer width and object format");
    }
    default:
        return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "unknown target kind");
    }
}

llvm::CodeGenOptLevel machine_opt_level(uint32_t level) {
    if (level == 0)
        return llvm::CodeGenOptLevel::None;
    if (level == 3)
        return llvm::CodeGenOptLevel::Aggressive;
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
    std::error_code create([[maybe_unused]] llvm::StringRef root = {}) {
        llvm::SmallString<128> path;
#ifdef _WIN32
        if (const auto ec = llvm::sys::fs::createUniqueDirectory("keel-llvm-bridge", path))
            return ec;
        directory_ = path.str();
#else
        if (root.empty())
            llvm::sys::path::system_temp_directory(/*erasedOnReboot=*/true, path);
        else
            path = root;
        llvm::sys::path::append(path, "keel-llvm-bridge-XXXXXX");
        directory_ = path.str();
        // mkdtemp creates the directory with owner-only permissions atomically.
        if (!::mkdtemp(directory_.data())) {
            const std::error_code ec(errno, std::generic_category());
            directory_.clear();
            return ec;
        }
#endif
        return {};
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
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot open " + path.str() + ": " + ec.message());
    ObjectOutput output(fd);
    write(output);
    if (const auto ec = output.finish())
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot write " + path.str() + ": " + ec.message());
    return KEEL_LLVM_BRIDGE_OK;
}

std::string resolve_self_executable() {
#if defined(__linux__)
    std::vector<char> buf(512);
    for (;;) {
        const ssize_t len = ::readlink("/proc/self/exe", buf.data(), buf.size());
        if (len <= 0)
            break;
        if (static_cast<size_t>(len) < buf.size())
            return std::string(buf.data(), static_cast<size_t>(len));
        buf.resize(buf.size() * 2);
    }
#elif defined(__APPLE__)
    uint32_t size = 0;
    (void)::_NSGetExecutablePath(nullptr, &size);
    if (size > 0) {
        std::vector<char> buf(size);
        if (::_NSGetExecutablePath(buf.data(), &size) == 0) {
            llvm::SmallString<256> real;
            if (!llvm::sys::fs::real_path(buf.data(), real))
                return real.str().str();
            return std::string(buf.data());
        }
    }
#elif defined(_WIN32)
    std::vector<wchar_t> wbuf(MAX_PATH);
    for (;;) {
        const DWORD len = ::GetModuleFileNameW(nullptr, wbuf.data(), static_cast<DWORD>(wbuf.size()));
        if (len == 0)
            break;
        if (len < wbuf.size()) {
            const int utf8_len = ::WideCharToMultiByte(CP_UTF8, 0, wbuf.data(), static_cast<int>(len),
                                                       nullptr, 0, nullptr, nullptr);
            if (utf8_len > 0) {
                std::string utf8(static_cast<size_t>(utf8_len), '\0');
                if (::WideCharToMultiByte(CP_UTF8, 0, wbuf.data(), static_cast<int>(len),
                                          utf8.data(), utf8_len, nullptr, nullptr) == utf8_len)
                    return utf8;
            }
            break;
        }
        wbuf.resize(wbuf.size() * 2);
    }
#endif
    return llvm::sys::fs::getMainExecutable(nullptr, reinterpret_cast<void*>(&resolve_self_executable));
}

std::string resolve_worker_executable() {
    const char* override_exe = std::getenv("KOVA_LLVM_BRIDGE_WORKER_EXE");
    return nonempty(override_exe) ? std::string(override_exe) : resolve_self_executable();
}

Status run_worker(const WorkerFiles& files, llvm::StringRef operation,
                  llvm::ArrayRef<const char*> arguments, Status fallback, Error* error) {
    const auto program = resolve_worker_executable();
    if (program.empty())
        return fail(error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR,
                    "cannot resolve current executable for LLVM bridge worker");
    const auto request = files.path("arguments");
    // Preserve literal arguments and avoid imposing OS command-line size limits.
    const auto status = write_output_file(request, [&](llvm::raw_ostream& out) {
        out << operation << '\0';
        for (const char* arg : arguments)
            out << arg << '\0';
    }, error);
    if (status != KEEL_LLVM_BRIDGE_OK)
        return status;

    const auto diagnostic = files.path("diagnostic");
    const std::optional<llvm::StringRef> redirects[] = {std::nullopt, "", diagnostic};
    std::string launch_error;
    bool launch_failed = false;
    const int result = llvm::sys::ExecuteAndWait(
        program, {program, "__internal_llvm_worker", request},
        std::nullopt, redirects, 0, 0, &launch_error, &launch_failed);
    if (launch_failed)
        return fail(error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR,
                    "cannot start LLVM bridge worker: " + launch_error);
    if (result == 0)
        return KEEL_LLVM_BRIDGE_OK;

    const Status reported = result > worker_status_base && result <= worker_status_base + KEEL_LLVM_BRIDGE_INTERNAL_ERROR
                                ? result - worker_status_base : fallback;
    const auto message = llvm::MemoryBuffer::getFile(diagnostic);
    if (message && (*message)->getBufferSize())
        return fail(error, reported, (*message)->getBuffer());
    return fail(error, reported, "LLVM bridge worker failed (exit " + std::to_string(result) + ")" +
                                 (launch_error.empty() ? "" : ": " + launch_error));
}

Status emit_in_worker(keel_llvm_bridge_cgu& cgu, const char* path, const char* dwo_path, Error* error) {
    WorkerFiles files;
    if (const auto ec = files.create())
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot create LLVM worker directory: " + ec.message());
    const auto bitcode = files.path("module.bc");
    const auto status = write_output_file(bitcode, [&](llvm::raw_ostream& out) {
        llvm::WriteBitcodeToFile(*cgu.module, out);
    }, error);
    if (status != KEEL_LLVM_BRIDGE_OK)
        return status;
    const auto level = std::to_string(static_cast<unsigned>(cgu.machine->getOptLevel()));
    const char* pic = cgu.machine->getRelocationModel() == llvm::Reloc::PIC_ ? "1" : "0";
    return run_worker(files, "emit-v1", {bitcode.c_str(), cgu.triple.c_str(), level.c_str(), pic,
                       cgu.split_dwarf_name.c_str(), path, dwo_path ? dwo_path : ""},
                      KEEL_LLVM_BRIDGE_EMIT_FAILED, error);
}

Status emit_object_direct(keel_llvm_bridge_cgu& cgu, const char* path, const char* dwo_path, Error* error) {
    int fd;
    const auto open_error = llvm::sys::fs::openFileForWrite(path, fd);
    if (open_error)
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot open object output: " + open_error.message());
    ObjectOutput object(fd);
    std::optional<ObjectOutput> sidecar;
    if (dwo_path) {
        // A new object path may now also exist under a different spelling.
        if (llvm::sys::fs::equivalent(path, dwo_path))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "object and split DWARF outputs must be distinct");
        const auto dwo_open_error = llvm::sys::fs::openFileForWrite(dwo_path, fd);
        if (dwo_open_error)
            return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR,
                        "cannot open split DWARF output: " + dwo_open_error.message());
        sidecar.emplace(fd);
    }

    {
        llvm::legacy::PassManager passes;
        if (cgu.machine->addPassesToEmitFile(passes, object, sidecar ? &*sidecar : nullptr,
                                             llvm::CodeGenFileType::ObjectFile, /*DisableVerify=*/true))
            return fail(error, KEEL_LLVM_BRIDGE_EMIT_FAILED, "LLVM target cannot emit an object file");
        passes.run(*cgu.module);
    }
    const auto object_error = object.finish();
    const auto dwo_error = sidecar ? sidecar->finish() : std::error_code{};
    if (object_error)
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot write object output: " + object_error.message());
    if (dwo_error)
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot write split DWARF output: " + dwo_error.message());
    if (!cgu.llvm_error.empty())
        return fail(error, KEEL_LLVM_BRIDGE_EMIT_FAILED, cgu.llvm_error);
    return KEEL_LLVM_BRIDGE_OK;
}

bool one_of(llvm::StringRef arg, std::initializer_list<llvm::StringRef> options) { return llvm::is_contained(options, arg); }

bool overrides_link_selection(llvm::StringRef arg, lld::Flavor flavor,
                              keel_llvm_bridge_link_kind kind) {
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
           (kind != KEEL_LLVM_BRIDGE_NATIVE_EXECUTABLE &&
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

Status run_linker(const keel_llvm_bridge_link_options& options, lld::Flavor flavor,
                  const std::vector<std::string>& selection, Error* error) {
    llvm::SmallVector<const char*, 32> inputs;
    for (size_t i = 0; i < options.argument_count; ++i) {
        const auto* arg = options.arguments[i];
        if (!nonempty(arg))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "link arguments must be nonempty");
        inputs.push_back(arg);
    }
    // Validate the flattened arguments and pass that same sequence to LLD.
    llvm::BumpPtrAllocator response_storage;
    llvm::cl::ExpansionContext response(response_storage, response_tokenizer(inputs, flavor));
    if (auto expansion_error = response.expandResponseFiles(inputs))
        return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, llvm::toString(std::move(expansion_error)));
    if (inputs.empty())
        return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "link requires linker inputs");

    std::vector<std::string> owned_static_args;
    llvm::SmallVector<const char*, 32> argv;
    for (const auto& arg : selection)
        argv.push_back(arg.c_str());
    for (const auto* arg : inputs) {
        if (!nonempty(arg))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "link arguments must be nonempty");
        if (overrides_link_selection(arg, flavor, options.kind))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT,
                        "link argument overrides bridge selections: " + std::string(arg));
        argv.push_back(arg);
    }
    if (const char* static_sysroot = std::getenv("KOVA_STATIC_TOOLCHAIN_SYSROOT");
        flavor == lld::Gnu && options.kind == KEEL_LLVM_BRIDGE_NATIVE_EXECUTABLE && nonempty(static_sysroot) &&
        !llvm::is_contained(inputs, llvm::StringRef("-Bstatic")) &&
        !llvm::is_contained(inputs, llvm::StringRef("-static"))) {
        const std::string sysroot(static_sysroot);
        owned_static_args = {sysroot + "/crt1.o", sysroot + "/crti.o", "-L" + sysroot, sysroot + "/crtn.o"};
        llvm::SmallVector<const char*, 32> rewritten;
        for (const auto& arg : selection) rewritten.push_back(arg.c_str());
        rewritten.append({"-Bstatic", "--no-dynamic-linker", "-z", "stack-size=8388608"});
        bool injected_crt = false;
        for (size_t i = 0; i < inputs.size(); ++i) {
            const llvm::StringRef a(inputs[i]);
            if (a == "-pie" || a == "-lgcc" || a == "-ldl") continue;
            if (a == "-dynamic-linker" || a == "--dynamic-linker") { ++i; continue; }
            if (a.starts_with("-L/usr/lib") || a.starts_with("-L/lib")) continue;
            const auto base = llvm::sys::path::filename(a);
            if (base == "Scrt1.o" || base == "crt1.o" || base == "crti.o") {
                if (!injected_crt) {
                    rewritten.push_back(owned_static_args[0].c_str());
                    rewritten.push_back(owned_static_args[1].c_str());
                    injected_crt = true;
                }
                continue;
            }
            if (base == "crtn.o") continue;
            rewritten.push_back(inputs[i]);
        }
        rewritten.append({owned_static_args[2].c_str(), "-lc", owned_static_args[3].c_str()});
        argv = std::move(rewritten);
    }

    // Isolate LLD exits and process-global state from the caller.
    WorkerFiles files;
    if (const auto ec = files.create())
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot create LLVM worker directory: " + ec.message());
    llvm::sys::fs::file_status before, after;
    const bool coff = flavor == lld::WinLink;
    const bool had_output = coff && !llvm::sys::fs::status(options.output_path, before);
    const auto status = run_worker(files, flavor == lld::Wasm ? "link-wasm-v1" : "link-native-v1", argv,
                                   KEEL_LLVM_BRIDGE_LINK_FAILED, error);
    if (status != KEEL_LLVM_BRIDGE_OK || !coff)
        return status;
    // Verify that LLD wrote a fresh PE at the requested path.
    llvm::file_magic magic;
    if (llvm::sys::fs::status(options.output_path, after) ||
        (had_output && before.getUniqueID() == after.getUniqueID() &&
         before.getLastModificationTime() == after.getLastModificationTime() &&
         before.getSize() == after.getSize()) ||
        llvm::identify_magic(options.output_path, magic) || magic != llvm::file_magic::pecoff_executable)
        return fail(error, KEEL_LLVM_BRIDGE_LINK_FAILED, "COFF linker did not produce the requested PE image");
    return KEEL_LLVM_BRIDGE_OK;
}

Status validate_link(const keel_llvm_bridge_link_options* options, bool wasm,
                     llvm::Triple& triple, Error* error) {
    if (!options || !nonempty(options->output_path) || !options->arguments || !options->argument_count)
        return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "link requires an output path and linker inputs");
    if (wasm) {
        if ((options->kind != KEEL_LLVM_BRIDGE_WASM_STANDALONE &&
             options->kind != KEEL_LLVM_BRIDGE_WASM_LAYERED) ||
            (options->target.kind != KEEL_LLVM_BRIDGE_WASM32 && options->target.kind != KEEL_LLVM_BRIDGE_WASM64))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "expected a Wasm link kind and target");
    } else if ((options->kind != KEEL_LLVM_BRIDGE_NATIVE_EXECUTABLE &&
                options->kind != KEEL_LLVM_BRIDGE_NATIVE_SHARED) ||
               options->target.kind != KEEL_LLVM_BRIDGE_NATIVE) {
        return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "expected a native link kind and target");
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

Status resolve_layout_target(const char* requested, std::string& out_triple,
                             std::string& out_data_layout, Error* error) {
    const auto normalized_str = nonempty(requested) ? llvm::Triple::normalize(requested) : host_triple().str();
    const llvm::Triple candidate(normalized_str);
    const keel_llvm_bridge_target_kind kind = candidate.isWasm()
        ? (candidate.isArch64Bit() ? KEEL_LLVM_BRIDGE_WASM64 : KEEL_LLVM_BRIDGE_WASM32)
        : KEEL_LLVM_BRIDGE_NATIVE;
    const keel_llvm_bridge_cgu_options options{{kind, normalized_str.c_str()}, 0, 0, nullptr};
    keel_llvm_bridge_cgu* handle = nullptr;
    if (keel_llvm_bridge_cgu_create(&options, &handle, error) == KEEL_LLVM_BRIDGE_OK) {
        const std::unique_ptr<keel_llvm_bridge_cgu> cgu(handle);
        out_triple = cgu->triple;
        out_data_layout = cgu->data_layout;
        return KEEL_LLVM_BRIDGE_OK;
    }
    // Allow target-independent ABI/layout inspection across official 64-bit Kova
    // triples even when foreign native CodeGen archives are pruned from this host.
    llvm::Triple resolved;
    if (const auto status = resolve_target(options.target, resolved, error); status != KEEL_LLVM_BRIDGE_OK)
        return status;
    const bool official_native =
        (resolved.isAArch64() || resolved.getArch() == llvm::Triple::x86_64) &&
        (resolved.isOSLinux() || resolved.isOSDarwin() || resolved.isOSWindows());
    if (official_native) {
        std::string computed = resolved.computeDataLayout();
        if (!computed.empty()) {
            if (error)
                error->message[0] = '\0';
            out_triple = resolved.str();
            out_data_layout = std::move(computed);
            return KEEL_LLVM_BRIDGE_OK;
        }
    }
    return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "unsupported layout target triple");
}

Status invalid_assembly(const llvm::SMDiagnostic& diagnostic, Error* error) {
    std::string message;
    llvm::raw_string_ostream stream(message);
    diagnostic.print("LLVM bridge", stream, /*ShowColors=*/false);
    return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, message);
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

void add_coroutine_passes(llvm::ModulePassManager& pipeline) {
    pipeline.addPass(llvm::CoroEarlyPass());
    pipeline.addPass(llvm::createModuleToPostOrderCGSCCPassAdaptor(llvm::CoroSplitPass()));
    pipeline.addPass(llvm::createModuleToFunctionPassAdaptor(llvm::CoroElidePass()));
    pipeline.addPass(llvm::CoroCleanupPass());
}

void optimize_module(keel_llvm_bridge_cgu& cgu, llvm::OptimizationLevel level) {
    llvm::PassBuilder builder(cgu.machine.get());
    llvm::ModulePassManager pipeline;

    // LLVM's O1–O3 default pipelines include coroutine elision. The O0
    // pipeline splits coroutines but omits elision.
    if (level == llvm::OptimizationLevel::O0 &&
        llvm::any_of(*cgu.module, [](const llvm::Function& f) {
            return f.hasFnAttribute(llvm::Attribute::PresplitCoroutine);
        })) {
        add_coroutine_passes(pipeline);
    }
    pipeline.addPass(builder.buildPerModuleDefaultPipeline(level));
    run_pipeline(*cgu.module, builder, pipeline);
}

template <typename Write>
Status emit_module(const keel_llvm_bridge_cgu* cgu, const char* path, Write write, Error* error) {
    if (!cgu || !nonempty(path))
        return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "emit requires a CGU and an output path");
    if (!has_loaded_module(cgu->state))
        return fail(error, KEEL_LLVM_BRIDGE_INVALID_STATE, "emit requires a loaded CGU");
    return write_output_file(path, [&](llvm::raw_ostream& out) { write(*cgu->module, out); }, error);
}

auto native_link_driver() {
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
    if (args.size() != 7 || llvm::StringRef(args[2]).getAsInteger(10, level) ||
        llvm::StringRef(args[3]).getAsInteger(10, pic))
        return fail(error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR, "invalid LLVM worker emission request");
    const llvm::Triple triple(args[1]);
    keel_llvm_bridge_target_kind kind = KEEL_LLVM_BRIDGE_NATIVE;
    if (triple.isWasm())
        kind = triple.isArch64Bit() ? KEEL_LLVM_BRIDGE_WASM64 : KEEL_LLVM_BRIDGE_WASM32;
    const keel_llvm_bridge_cgu_options options{{kind, args[1]}, level, pic, *args[4] ? args[4] : nullptr};
    keel_llvm_bridge_cgu* handle = nullptr;
    const auto status = keel_llvm_bridge_cgu_create(&options, &handle, error);
    if (status != KEEL_LLVM_BRIDGE_OK)
        return status;
    const std::unique_ptr<keel_llvm_bridge_cgu> cgu(handle);
    const auto bitcode = llvm::MemoryBuffer::getFile(args[0]);
    if (!bitcode)
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot read LLVM worker module: " + bitcode.getError().message());
    auto module = llvm::parseBitcodeFile((*bitcode)->getMemBufferRef(), cgu->context);
    if (!module)
        return fail(error, KEEL_LLVM_BRIDGE_EMIT_FAILED, llvm::toString(module.takeError()));
    cgu->module = std::move(*module);
    return emit_object_direct(*cgu, args[5], *args[6] ? args[6] : nullptr, error);
}

Status handle_worker_request(const char* path, Error* error) {
    const auto request = llvm::MemoryBuffer::getFile(path);
    if (!request)
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot read LLVM worker request: " + request.getError().message());
    const auto bytes = (*request)->getBuffer();
    if (bytes.empty() || bytes.back() != '\0')
        return fail(error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR, "invalid LLVM worker request");
    llvm::SmallVector<llvm::StringRef, 32> fields;
    bytes.drop_back().split(fields, '\0');
    const auto operation = fields.front();
    llvm::SmallVector<const char*, 32> args;
    for (const auto field : llvm::ArrayRef(fields).drop_front())
        args.push_back(field.data());
    if (operation == "emit-v1")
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
                return fail(error, KEEL_LLVM_BRIDGE_LINK_FAILED, "COFF link requires file inputs to produce the requested PE image");
        }
#endif
        const auto driver = operation == "link-wasm-v1" ? &lld::wasm::link : native_link_driver();
        // The child handles one link. Preserve fatal diagnostics on stderr and
        // let LLD exit directly when its global state cannot be reused.
        return driver(args, llvm::errs(), llvm::errs(), /*exitEarly=*/true, /*disableOutput=*/false)
                   ? KEEL_LLVM_BRIDGE_OK : KEEL_LLVM_BRIDGE_LINK_FAILED;
    }
    return fail(error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR, "unknown LLVM worker operation");
}

} // namespace

extern "C" {

int32_t keel_llvm_bridge_worker_entry(const char* request_path) {
    const char* worker_argv_storage[] = {"kova-llvm-worker", request_path ? request_path : "", nullptr};
    int worker_argc = request_path ? 2 : 1;
    const char** worker_argv = worker_argv_storage;
    const llvm::InitLLVM init(worker_argc, worker_argv);
#ifdef _WIN32
    if (nonempty(request_path) && worker_argc == 3 &&
        std::strcmp(worker_argv[1], "__internal_llvm_worker") == 0) {
        request_path = worker_argv[2];
    }
#endif
    Error error;
    const auto status = call_bridge(&error, [&] {
        return nonempty(request_path)
                   ? run_with_worker_stack([&] { return handle_worker_request(request_path, &error); })
                   : fail(&error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR, "expected an LLVM worker request path");
    });
    if (status == KEEL_LLVM_BRIDGE_OK)
        return 0;
    if (error.message[0]) {
        llvm::errs() << error.message;
        llvm::errs().flush();
    }
    // Reserve low exit codes for LLVM/LLD's own fatal failures.
    return worker_status_base + status;
}

Status keel_llvm_bridge_cgu_create(const keel_llvm_bridge_cgu_options* options,
                                   keel_llvm_bridge_cgu** out_cgu, Error* error) {
    if (out_cgu)
        *out_cgu = nullptr;
    return call_bridge(error, [&]() -> Status {
        if (!options || !out_cgu)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "create requires options and an output handle");
        const auto level = options->codegen_opt_level;
        if ((level != 0 && level != 2 && level != 3) || options->position_independent > 1 ||
            (options->split_dwarf_name && !*options->split_dwarf_name))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "invalid codegen level, PIC setting or split DWARF name");

        llvm::Triple triple;
        if (const auto status = resolve_target(options->target, triple, error); status != KEEL_LLVM_BRIDGE_OK)
            return status;
        if (options->split_dwarf_name && !triple.isOSBinFormatELF() &&
            !triple.isOSBinFormatCOFF() && !triple.isOSBinFormatWasm())
            return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "split DWARF requires an ELF, COFF or Wasm target");
        initialize_targets();
        std::string lookup_error;
        const auto* target = llvm::TargetRegistry::lookupTarget(triple, lookup_error);
        if (!target)
            return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, lookup_error);

        auto cgu = std::make_unique<keel_llvm_bridge_cgu>();
        llvm::TargetOptions machine_options;
        const bool wasm = triple.isWasm();
        const bool separate_sections = wasm || triple.isOSBinFormatELF() || triple.isOSBinFormatCOFF();
        machine_options.FunctionSections = separate_sections;
        machine_options.DataSections = separate_sections;
        if (options->split_dwarf_name) {
            cgu->split_dwarf_name = options->split_dwarf_name;
            machine_options.MCOptions.SplitDwarfFile = cgu->split_dwarf_name;
        }
        const bool apple_arm = triple.isAArch64() && triple.isMacOSX();
        cgu->machine.reset(target->createTargetMachine(
            triple, apple_arm ? "apple-m1" : "generic",
            wasm ? "+bulk-memory,+sign-ext,+nontrapping-fptoint" : "", machine_options,
            options->position_independent ? llvm::Reloc::PIC_ : llvm::Reloc::Static,
            std::nullopt, machine_opt_level(level)));
        if (!cgu->machine)
            return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "LLVM could not create a target machine");
        // Keep the stack argument ABI consistent across separately emitted CGUs.
        if (apple_arm && level == 0)
            cgu->machine->setGlobalISel(false);
        cgu->triple = cgu->machine->getTargetTriple().str();
        cgu->data_layout = cgu->machine->createDataLayout().getStringRepresentation();
        cgu->context.setDiagnosticHandlerCallBack(capture_llvm_error, &cgu->llvm_error);
        *out_cgu = cgu.release();
        return KEEL_LLVM_BRIDGE_OK;
    });
}

Status keel_llvm_bridge_default_host_triple(char* buf, size_t cap) {
    if (buf && cap)
        buf[0] = '\0';
    return call_bridge(nullptr, [&] { return copy_output(host_triple().str(), buf, cap, nullptr); });
}

int32_t keel_llvm_bridge_is_host_target(const char* triple) {
    return call_bridge(nullptr, [&]() -> Status {
        const keel_llvm_bridge_target target{KEEL_LLVM_BRIDGE_NATIVE, triple};
        llvm::Triple resolved;
        return resolve_target(target, resolved, nullptr) == KEEL_LLVM_BRIDGE_OK &&
               host_compatible(resolved) ? KEEL_LLVM_BRIDGE_OK : KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET;
    }) == KEEL_LLVM_BRIDGE_OK;
}

Status keel_llvm_bridge_canonical_layout_target(const char* triple, char* buf, size_t cap) {
    const auto status = call_bridge(nullptr, [&]() -> Status {
        if (!buf || !cap)
            return KEEL_LLVM_BRIDGE_INVALID_ARGUMENT;
        std::string resolved_triple, data_layout_str;
        if (const auto status = resolve_layout_target(triple, resolved_triple, data_layout_str, nullptr);
            status != KEEL_LLVM_BRIDGE_OK)
            return status;
        const llvm::DataLayout layout(data_layout_str);
        const auto description = resolved_triple + " " + std::to_string(layout.getPointerSize()) +
                                 (layout.isLittleEndian() ? " little" : " big");
        return copy_output(description, buf, cap, nullptr);
    });
    if (status != KEEL_LLVM_BRIDGE_OK && buf && cap)
        buf[0] = '\0';
    return status;
}

Status keel_llvm_bridge_layout_query(const char* triple, const char* ir_decls, const char* type_name,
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
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "layout query requires a type and all outputs");
        std::string resolved_triple, data_layout_str;
        if (const auto status = resolve_layout_target(triple, resolved_triple, data_layout_str, error);
            status != KEEL_LLVM_BRIDGE_OK)
            return status;
        const llvm::DataLayout layout(data_layout_str);
        llvm::LLVMContext context;
        llvm::SMDiagnostic diagnostic;
        llvm::SlotMapping slots;
        const auto buffer = llvm::MemoryBuffer::getMemBuffer(ir_decls ? ir_decls : "", "<layout declarations>");
        const auto module = llvm::parseAssembly(buffer->getMemBufferRef(), diagnostic, context, &slots,
            [&](llvm::StringRef, llvm::StringRef) -> std::optional<std::string> { return data_layout_str; });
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
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, "layout query requires a sized LLVM type or void");
        const auto size = type->isVoidTy() ? llvm::TypeSize::getFixed(0) : layout.getTypeAllocSize(type);
        if (size.isScalable())
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, "layout query requires a fixed-size LLVM type");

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
            status != KEEL_LLVM_BRIDGE_OK)
            return status;
        *out_size = size.getFixedValue();
        *out_align = type->isVoidTy() ? 1 : layout.getABITypeAlign(type).value();
        return KEEL_LLVM_BRIDGE_OK;
    });
}

Status keel_llvm_bridge_cgu_get_target_info(const keel_llvm_bridge_cgu* cgu,
                                            keel_llvm_bridge_target_info* out_target, Error* error) {
    if (out_target)
        *out_target = {};
    return call_bridge(error, [&]() -> Status {
        if (!cgu || !out_target)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "target query requires a handle and output");
        if (cgu->state != State::Created)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_STATE, "target query requires an unloaded CGU");
        *out_target = {cgu->triple.c_str(), cgu->data_layout.c_str()};
        return KEEL_LLVM_BRIDGE_OK;
    });
}

Status keel_llvm_bridge_cgu_load_ir(keel_llvm_bridge_cgu* cgu, const char* ir, size_t ir_size, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "load requires a CGU");
        if (std::exchange(cgu->state, State::Finished) != State::Created)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_STATE, "load requires an unloaded CGU");
        if (!ir)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "load requires LLVM assembly bytes");
        llvm::StringRef bytes(ir, ir_size);
        bytes.consume_back(llvm::StringRef("\0", 1));
        if (bytes.contains('\0'))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, "LLVM assembly contains an embedded NUL");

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
        const auto& triple = cgu->machine->getTargetTriple();
        const auto& ir_triple = module->getTargetTriple();
        if (!ir_triple.str().empty() && llvm::Triple(llvm::Triple::normalize(ir_triple.str())) != triple)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, "IR target triple differs from the CGU triple");
        if (module->getDataLayout() != cgu->machine->createDataLayout())
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, "IR data layout differs from the CGU data layout");
        module->setTargetTriple(triple);
        std::string message;
        llvm::raw_string_ostream stream(message);
        if (llvm::verifyModule(*module, &stream))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, message);
        if (!cgu->llvm_error.empty())
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, cgu->llvm_error);
        if (!cgu->split_dwarf_name.empty() && !matches_split_dwarf(*module, cgu->split_dwarf_name))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR,
                        "IR split DWARF metadata must specify the configured published name");
        cgu->module = std::move(module);
        cgu->state = State::Loaded;
        return KEEL_LLVM_BRIDGE_OK;
    });
}

Status keel_llvm_bridge_cgu_load_portable_bitcode(keel_llvm_bridge_cgu* cgu, const char* path, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu || !nonempty(path))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "bitcode load requires a CGU and an input path");
        if (std::exchange(cgu->state, State::Finished) != State::Created)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_STATE, "bitcode load requires an unloaded CGU");
        if (cgu->machine->getTargetTriple().isWasm() ||
            !cgu->machine->getTargetTriple().isArch64Bit() || !cgu->split_dwarf_name.empty())
            return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "portable bitcode requires a native 64-bit CGU");
        const auto buffer = llvm::MemoryBuffer::getFile(path);
        if (!buffer)
            return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, buffer.getError().message());
        auto parsed = llvm::parseBitcodeFile((*buffer)->getMemBufferRef(), cgu->context);
        if (!parsed)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, llvm::toString(parsed.takeError()));
        auto module = std::move(*parsed);
        if (!module->getTargetTriple().str().empty() || !module->getDataLayoutStr().empty())
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, "portable bitcode must omit its triple and data layout");
        module->setTargetTriple(cgu->machine->getTargetTriple());
        module->setDataLayout(cgu->machine->createDataLayout());
        std::string message;
        llvm::raw_string_ostream diagnostics(message);
        if (llvm::verifyModule(*module, &diagnostics))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, message);
        cgu->module = std::move(module);
        cgu->state = State::Loaded;
        return KEEL_LLVM_BRIDGE_OK;
    });
}

Status keel_llvm_bridge_cgu_optimize(keel_llvm_bridge_cgu* cgu, uint32_t opt_level, Error* error) {
    return call_bridge(error, [&]() -> Status {
        const llvm::OptimizationLevel levels[] = {
            llvm::OptimizationLevel::O0, llvm::OptimizationLevel::O1,
            llvm::OptimizationLevel::O2, llvm::OptimizationLevel::O3
        };
        if (!cgu || opt_level > 3)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "optimize requires a CGU and a level from 0 to 3");
        if (cgu->state != State::Loaded)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_STATE, "optimize requires a freshly loaded CGU");
        cgu->state = State::Finished;
        run_with_worker_stack([&] { optimize_module(*cgu, levels[opt_level]); return 0; });
        if (!cgu->llvm_error.empty())
            return fail(error, KEEL_LLVM_BRIDGE_EMIT_FAILED, cgu->llvm_error);
        std::string message;
        llvm::raw_string_ostream diagnostics(message);
        if (llvm::verifyModule(*cgu->module, &diagnostics))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, message);
        cgu->state = State::Optimized;
        return KEEL_LLVM_BRIDGE_OK;
    });
}

Status keel_llvm_bridge_cgu_run_coroutine_passes(keel_llvm_bridge_cgu* cgu, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu || cgu->state != State::Loaded)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_STATE, "coroutine passes require a loaded CGU");
        cgu->state = State::Finished;
        llvm::PassBuilder builder(cgu->machine.get());
        llvm::ModulePassManager pipeline;
        add_coroutine_passes(pipeline);
        run_pipeline(*cgu->module, builder, pipeline);
        if (!cgu->llvm_error.empty())
            return fail(error, KEEL_LLVM_BRIDGE_EMIT_FAILED, cgu->llvm_error);
        std::string message;
        llvm::raw_string_ostream diagnostics(message);
        if (llvm::verifyModule(*cgu->module, &diagnostics))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, message);
        cgu->state = State::Loaded;
        return KEEL_LLVM_BRIDGE_OK;
    });
}

int64_t keel_llvm_bridge_gzip_size(const uint8_t* data, int64_t size) {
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

Status keel_llvm_bridge_wasm_symbols(const char* path, const char* output_path, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!nonempty(path) || !nonempty(output_path))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "symbol inspection requires input and output paths");
        auto binary = llvm::object::createBinary(path);
        if (!binary) return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, llvm::toString(binary.takeError()));
        llvm::json::Array result;
        const auto collect = [&](const llvm::object::WasmObjectFile& object) {
            for (const auto& entry : object.symbols()) {
                const auto& symbol = object.getWasmSymbol(entry);
                result.emplace_back(llvm::json::Object{
                    {"name", symbol.Info.Name.str()}, {"flags", symbol.Info.Flags}, {"kind", symbol.Info.Kind},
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
                    return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, llvm::toString(member.takeError()));
                }
                if (const auto* object = llvm::dyn_cast<llvm::object::WasmObjectFile>(member->get()))
                    collect(*object);
            }
            if (failure) return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, llvm::toString(std::move(failure)));
        } else {
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "expected a Wasm object or archive");
        }
        std::error_code ec;
        llvm::raw_fd_ostream out(output_path, ec, llvm::sys::fs::OF_None);
        if (ec) return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, ec.message());
        out << llvm::json::Value(std::move(result));
        out.close();
        if (out.has_error()) {
            ec = out.error();
            out.clear_error();
            return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, ec.message());
        }
        return KEEL_LLVM_BRIDGE_OK;
    });
}

Status keel_llvm_bridge_cgu_emit_ir(keel_llvm_bridge_cgu* cgu, const char* output_path, Error* error) {
    return call_bridge(error, [&] {
        return emit_module(cgu, output_path, [](const llvm::Module& module, llvm::raw_ostream& out) {
            module.print(out, nullptr);
        }, error);
    });
}

Status keel_llvm_bridge_cgu_emit_bitcode(keel_llvm_bridge_cgu* cgu, const char* output_path,
                                         uint32_t thin_lto, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (thin_lto > 1)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "thin_lto must be 0 or 1");
        return emit_module(cgu, output_path, [&](const llvm::Module& module, llvm::raw_ostream& out) {
            if (!thin_lto) {
                llvm::WriteBitcodeToFile(module, out);
                return;
            }
            // LTO preparation can rewrite symbols and metadata. Preserve the
            // loaded module for subsequent IR and object emission.
            const auto clone = llvm::CloneModule(module);
            llvm::PassBuilder builder(cgu->machine.get());
            llvm::ModulePassManager pipeline;
            pipeline.addPass(llvm::CanonicalizeAliasesPass());
            pipeline.addPass(llvm::NameAnonGlobalPass());
            pipeline.addPass(llvm::AssignGUIDPass());
            pipeline.addPass(llvm::ThinLTOBitcodeWriterPass(out, /*ThinLinkOS=*/nullptr));
            run_pipeline(*clone, builder, pipeline);
        }, error);
    });
}

Status keel_llvm_bridge_cgu_emit_object(keel_llvm_bridge_cgu* cgu, const char* output_path,
                                        const char* split_dwarf_output_path, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "emit requires a CGU");
        if (!has_loaded_module(std::exchange(cgu->state, State::Finished)))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_STATE, "emit requires a loaded CGU");
        if (!nonempty(output_path) || (split_dwarf_output_path && !*split_dwarf_output_path) ||
            (cgu->split_dwarf_name.empty() != (split_dwarf_output_path == nullptr)))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "emit requires an object path and matching split DWARF settings");
        if (split_dwarf_output_path &&
            (std::strcmp(output_path, split_dwarf_output_path) == 0 ||
             llvm::sys::fs::equivalent(output_path, split_dwarf_output_path)))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "object and split DWARF outputs must be distinct");
        // COFF resolves undefined symbols before /OPT:REF drops dead sections.
        // Run this at object emission so O0 IR inspection retains those bodies.
        if (cgu->machine->getOptLevel() == llvm::CodeGenOptLevel::None &&
            cgu->module->getTargetTriple().isOSBinFormatCOFF()) {
            llvm::PassBuilder builder(cgu->machine.get());
            llvm::ModulePassManager pipeline;
            pipeline.addPass(llvm::GlobalDCEPass());
            run_pipeline(*cgu->module, builder, pipeline);
        }
        return emit_in_worker(*cgu, output_path, split_dwarf_output_path, error);
    });
}

void keel_llvm_bridge_cgu_destroy(keel_llvm_bridge_cgu* cgu) { delete cgu; }

Status keel_llvm_bridge_write_archive(const char* output_path, const char* const* member_paths,
                                      size_t member_count, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!nonempty(output_path) || !member_paths || !member_count)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "archive requires an output path and members");
        std::vector<llvm::NewArchiveMember> members;
        members.reserve(member_count);
        for (size_t i = 0; i < member_count; ++i) {
            if (!nonempty(member_paths[i]))
                return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "archive member paths must be nonempty");
            auto member = llvm::NewArchiveMember::getFile(member_paths[i], /*Deterministic=*/true);
            if (!member)
                return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, llvm::toString(member.takeError()));
            members.push_back(std::move(*member));
        }
        if (auto failure = llvm::writeArchive(output_path, members, llvm::SymtabWritingMode::NormalSymtab,
                                              members.front().detectKindFromObject(),
                                              /*Deterministic=*/true, /*Thin=*/false))
            return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, llvm::toString(std::move(failure)));
        return KEEL_LLVM_BRIDGE_OK;
    });
}

Status keel_llvm_bridge_link_native(const keel_llvm_bridge_link_options* options, Error* error) {
    return call_bridge(error, [&]() -> Status {
        llvm::Triple triple;
        if (const auto status = validate_link(options, false, triple, error); status != KEEL_LLVM_BRIDGE_OK)
            return status;
        if (!host_compatible(triple))
            return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "native link requires a host-compatible triple");
        const bool shared = options->kind == KEEL_LLVM_BRIDGE_NATIVE_SHARED;
#if defined(__APPLE__)
        llvm::VersionTuple version;
        if (!triple.getMacOSXVersion(version))
            return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "invalid macOS target version");
        std::vector<std::string> args{
            "ld64.lld", "-arch", triple.isAArch64() ? "arm64" : triple.getArchName().str(),
            "-platform_version", "macos", version.getAsString(), version.getAsString(),
            "-arch_errors_fatal", shared ? "-dylib" : "-execute", "-o", linker_path(options->output_path)};
#elif defined(_WIN32)
        if (!triple.isAArch64() && triple.getArch() != llvm::Triple::x86_64)
            return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "unsupported COFF host architecture");
        std::vector<std::string> args{"lld-link", "/nologo", triple.isAArch64() ? "/machine:arm64" : "/machine:x64",
                                      "/out:" + linker_path(options->output_path)};
        if (shared)
            args.push_back("/dll");
#else
        if (!triple.isAArch64() && triple.getArch() != llvm::Triple::x86_64)
            return fail(error, KEEL_LLVM_BRIDGE_UNSUPPORTED_TARGET, "unsupported ELF host architecture");
        const char* emulation = triple.isAArch64() ? "aarch64linux" : "elf_x86_64";
        std::vector<std::string> args{"ld.lld", "-m", emulation, "-o", linker_path(options->output_path)};
        if (shared)
            args.push_back("-shared");
#endif
        return run_linker(*options, native_flavor, args, error);
    });
}

Status keel_llvm_bridge_link_wasm(const keel_llvm_bridge_link_options* options, Error* error) {
    return call_bridge(error, [&]() -> Status {
        llvm::Triple triple;
        if (const auto status = validate_link(options, true, triple, error); status != KEEL_LLVM_BRIDGE_OK)
            return status;
        std::vector<std::string> args{"wasm-ld", "-m", triple.isArch64Bit() ? "wasm64" : "wasm32",
                                      "-o", linker_path(options->output_path)};
        if (options->kind == KEEL_LLVM_BRIDGE_WASM_LAYERED)
            args.insert(args.end(), {"--experimental-pic", "--shared"});
        else
            args.push_back("--no-entry");
        return run_linker(*options, lld::Wasm, args, error);
    });
}

} // extern "C"
