#include "llvm_bridge.h"

#include <lld/Common/Driver.h>
#include <llvm/ADT/STLExtras.h>
#include <llvm/ADT/SmallString.h>
#include <llvm/ADT/SmallVector.h>
#include <llvm/AsmParser/Parser.h>
#include <llvm/BinaryFormat/Magic.h>
#include <llvm/Bitcode/BitcodeReader.h>
#include <llvm/Bitcode/BitcodeWriter.h>
#include <llvm/IR/DebugInfoMetadata.h>
#include <llvm/IR/DiagnosticInfo.h>
#include <llvm/IR/DiagnosticPrinter.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/MC/TargetRegistry.h>
#if defined(_WIN32) && defined(KEEL_LLVM_BRIDGE_WORKER_MAIN)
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

#if !defined(_WIN32) && !defined(KEEL_LLVM_BRIDGE_WORKER_MAIN)
#include <unistd.h>
#if defined(__linux__)
#include <fcntl.h>
#include <sys/mman.h>
#endif
#endif

#if defined(KEEL_LLVM_BRIDGE_WORKER_MAIN)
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
}
#else
LLD_HAS_DRIVER(elf)
#endif
#else
extern "C" void keel_llvm_bridge_write_worker_image(void* output,
                                                     void (*write)(void*, const char*, size_t));
#endif

struct keel_llvm_bridge_cgu {
    enum class State { Created, Loaded, Finished };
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
#ifndef KEEL_LLVM_BRIDGE_WORKER_MAIN
constexpr lld::Flavor native_flavor =
#if defined(__APPLE__)
    lld::Darwin;
#elif defined(_WIN32)
    lld::WinLink;
#else
    lld::Gnu;
#endif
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

bool nonempty(const char* text) {
    return text && *text;
}

#ifndef KEEL_LLVM_BRIDGE_WORKER_MAIN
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
#endif

void initialize_targets() {
    static const bool initialized = [] {
        llvm::InitializeAllTargets();
        llvm::InitializeAllTargetMCs();
        llvm::InitializeAllAsmPrinters();
        llvm::InitializeAllAsmParsers();
        return true;
    }();
    (void)initialized;
}

llvm::Triple host_triple() {
    return llvm::Triple(llvm::Triple::normalize(llvm::sys::getDefaultTargetTriple()));
}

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

#ifndef KEEL_LLVM_BRIDGE_WORKER_MAIN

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
Status write_worker_file(llvm::StringRef path, Write write, Error* error) {
    int fd;
    if (const auto ec = llvm::sys::fs::openFileForWrite(path, fd))
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot open LLVM worker file: " + ec.message());
    ObjectOutput output(fd);
    write(output);
    if (const auto ec = output.finish())
        return fail(error, KEEL_LLVM_BRIDGE_IO_ERROR, "cannot write LLVM worker file: " + ec.message());
    return KEEL_LLVM_BRIDGE_OK;
}

void write_worker_image(llvm::raw_ostream& out) {
    keel_llvm_bridge_write_worker_image(&out, [](void* output, const char* bytes, size_t size) {
        static_cast<llvm::raw_ostream*>(output)->write(bytes, size);
    });
}

#ifdef __linux__
int open_worker_image() {
    unsigned flags = MFD_CLOEXEC;
#ifdef MFD_EXEC
    flags |= MFD_EXEC;
#endif
    int fd = ::memfd_create("keel_llvm_bridge_worker", flags);
    if (fd < 0 && flags != MFD_CLOEXEC && errno == EINVAL)
        fd = ::memfd_create("keel_llvm_bridge_worker", MFD_CLOEXEC);
    if (fd < 0 || fd > STDERR_FILENO)
        return fd;
    // Spawn redirects standard descriptors before resolving /proc/self/fd.
    const int moved = ::fcntl(fd, F_DUPFD_CLOEXEC, STDERR_FILENO + 1);
    (void)llvm::sys::Process::SafelyCloseFileDescriptor(fd);
    return moved;
}
#endif

Status run_worker(const WorkerFiles& files, llvm::StringRef operation,
                  llvm::ArrayRef<const char*> arguments, Status fallback, Error* error) {
    const auto request = files.path("arguments");
    // Preserve literal arguments and avoid imposing OS command-line size limits.
    const auto status = write_worker_file(request, [&](llvm::raw_ostream& out) {
        out << operation << '\0';
        for (const char* arg : arguments)
            out << arg << '\0';
    }, error);
    if (status != KEEL_LLVM_BRIDGE_OK)
        return status;

    const auto diagnostic = files.path("diagnostic");
    const std::optional<llvm::StringRef> redirects[] = {std::nullopt, "", diagnostic};
    std::string launch_error;
    int result = -1;
    const auto launch = [&](llvm::StringRef program) {
        bool launch_failed = false;
        launch_error.clear();
        result = llvm::sys::ExecuteAndWait(program, {program, request}, std::nullopt, redirects,
                                           0, 0, &launch_error, &launch_failed);
        return !launch_failed;
    };
    bool launched = false;
#ifdef __linux__
    if (const int fd = open_worker_image(); fd >= 0) {
        ObjectOutput image(fd);
        write_worker_image(image);
        image.flush();
        if (!image.has_error())
            launched = launch("/proc/self/fd/" + std::to_string(fd));
    }
#endif
    if (!launched) {
        Error disk_error;
        const auto launch_extracted = [&](const WorkerFiles& executable) -> Status {
#ifdef _WIN32
            const auto program = executable.path("worker.exe");
#else
            const auto program = executable.path("worker");
#endif
            const auto status = write_worker_file(program, write_worker_image, &disk_error);
            if (status != KEEL_LLVM_BRIDGE_OK)
                return status;
#ifndef _WIN32
            if (const auto ec = llvm::sys::fs::setPermissions(program, llvm::sys::fs::owner_read |
                                                                       llvm::sys::fs::owner_exe))
                return fail(&disk_error, KEEL_LLVM_BRIDGE_IO_ERROR,
                            "cannot make LLVM worker executable: " + ec.message());
#endif
            return launch(program) ? KEEL_LLVM_BRIDGE_OK :
                fail(&disk_error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR,
                     "cannot start LLVM bridge worker: " + launch_error);
        };
        Status launch_status;
#ifndef _WIN32
        const auto launch_from = [&](llvm::StringRef root) -> Status {
            WorkerFiles executable;
            if (const auto ec = executable.create(root))
                return fail(&disk_error, KEEL_LLVM_BRIDGE_IO_ERROR,
                            "cannot create LLVM worker executable directory: " + ec.message());
            return launch_extracted(executable);
        };
        // Keep the transport files in TMPDIR. A separate executable directory
        // allows a fresh exec even when TMPDIR is mounted noexec.
        if (const char* root = std::getenv("KEEL_LLVM_BRIDGE_EXEC_DIR"); nonempty(root))
            launch_status = launch_from(root);
        else
#endif
            launch_status = launch_extracted(files);
#ifndef _WIN32
        if (launch_status != KEEL_LLVM_BRIDGE_OK)
            launch_status = launch_from("/tmp");
#endif
        if (launch_status != KEEL_LLVM_BRIDGE_OK)
            return fail(error, launch_status, disk_error.message);
    }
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
    const auto status = write_worker_file(bitcode, [&](llvm::raw_ostream& out) {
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

#else

Status emit_object(keel_llvm_bridge_cgu& cgu, const char* path, const char* dwo_path, Error* error) {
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

#endif

#ifndef KEEL_LLVM_BRIDGE_WORKER_MAIN

bool one_of(llvm::StringRef arg, std::initializer_list<llvm::StringRef> options) {
    return llvm::is_contained(options, arg);
}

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
    return target.getArch() == host.getArch() && target.getSubArch() == host.getSubArch() &&
           target.getObjectFormat() == host.getObjectFormat() && same_os &&
           (!target.hasEnvironment() || !host.hasEnvironment() ||
            target.getEnvironment() == host.getEnvironment());
}

#endif

} // namespace

extern "C" Status keel_llvm_bridge_cgu_create(const keel_llvm_bridge_cgu_options* options,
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
        machine_options.FunctionSections = wasm;
        machine_options.DataSections = wasm;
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

#ifndef KEEL_LLVM_BRIDGE_WORKER_MAIN

extern "C" {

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
        std::string message;
        llvm::raw_string_ostream stream(message);
        if (!module) {
            diagnostic.print("LLVM bridge", stream, /*ShowColors=*/false);
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, message);
        }
        const auto& triple = cgu->machine->getTargetTriple();
        const auto& ir_triple = module->getTargetTriple();
        if (!ir_triple.str().empty() && llvm::Triple(llvm::Triple::normalize(ir_triple.str())) != triple)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, "IR target triple differs from the CGU triple");
        if (module->getDataLayout() != cgu->machine->createDataLayout())
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_IR, "IR data layout differs from the CGU data layout");
        module->setTargetTriple(triple);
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

Status keel_llvm_bridge_cgu_emit_object(keel_llvm_bridge_cgu* cgu, const char* output_path,
                                        const char* split_dwarf_output_path, Error* error) {
    return call_bridge(error, [&]() -> Status {
        if (!cgu)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "emit requires a CGU");
        if (std::exchange(cgu->state, State::Finished) != State::Loaded)
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_STATE, "emit requires a loaded CGU");
        if (!nonempty(output_path) || (split_dwarf_output_path && !*split_dwarf_output_path) ||
            (cgu->split_dwarf_name.empty() != (split_dwarf_output_path == nullptr)))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "emit requires an object path and matching split DWARF settings");
        if (split_dwarf_output_path &&
            (std::strcmp(output_path, split_dwarf_output_path) == 0 ||
             llvm::sys::fs::equivalent(output_path, split_dwarf_output_path)))
            return fail(error, KEEL_LLVM_BRIDGE_INVALID_ARGUMENT, "object and split DWARF outputs must be distinct");
        return emit_in_worker(*cgu, output_path, split_dwarf_output_path, error);
    });
}

void keel_llvm_bridge_cgu_destroy(keel_llvm_bridge_cgu* cgu) {
    delete cgu;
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

#else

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
    return emit_object(*cgu, args[5], *args[6] ? args[6] : nullptr, error);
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
        const auto driver = operation == "link-wasm-v1" ? &lld::wasm::link : native_link();
        // The process handles one link. Preserve fatal diagnostics on stderr
        // and let LLD exit directly, including when its state cannot be reused.
        return driver(args, llvm::errs(), llvm::errs(), /*exitEarly=*/true, /*disableOutput=*/false)
                   ? KEEL_LLVM_BRIDGE_OK : KEEL_LLVM_BRIDGE_LINK_FAILED;
    }
    return fail(error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR, "unknown LLVM worker operation");
}

} // namespace

int main(int argc, char** argv) {
    const llvm::InitLLVM init(argc, argv);
    Error error;
    const auto status = call_bridge(&error, [&] {
        return argc == 2 ? handle_worker_request(argv[1], &error)
                         : fail(&error, KEEL_LLVM_BRIDGE_INTERNAL_ERROR, "expected an LLVM worker request path");
    });
    if (status == KEEL_LLVM_BRIDGE_OK)
        return 0;
    if (error.message[0])
        llvm::errs() << error.message;
    // Reserve low exit codes for LLVM/LLD's own fatal failures.
    return worker_status_base + status;
}

#endif // KEEL_LLVM_BRIDGE_WORKER_MAIN
