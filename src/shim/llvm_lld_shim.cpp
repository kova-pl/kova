#include "keel/shim/llvm_lld_shim.h"

#include <lld/Common/Driver.h>
#include <llvm/ADT/SmallString.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/FileUtilities.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/Path.h>
#include <llvm/Support/Program.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/TargetParser/Host.h>
#include <llvm/TargetParser/Triple.h>

#include <algorithm>
#include <array>
#include <cstring>
#include <mutex>
#include <optional>
#include <string>
#include <vector>

LLD_HAS_DRIVER(elf)
LLD_HAS_DRIVER(macho)
LLD_HAS_DRIVER(coff)
LLD_HAS_DRIVER(wasm)

namespace {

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

std::string compile_worker_path() {
    const auto executable = llvm::sys::fs::getMainExecutable(nullptr, nullptr);
    if (!executable.empty()) {
        llvm::SmallString<256> sibling(llvm::sys::path::parent_path(executable));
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
    const KeelLlvmCompileConfig config{
        .version = KEEL_LLVM_COMPILE_CONFIG_VERSION, .target_triple = triple,
        .cpu = nullptr, .features = nullptr, .opt_level = 0, .pic = 1, .portable_seed_override = 0,
    };
    return keel_llvm_compile_ll_to_obj(ll, ll ? std::strlen(ll) : 0, &config, object, error, capacity);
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
