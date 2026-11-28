#include "llvm_compile.h"

#include <llvm/Support/ErrorHandling.h>
#include <llvm/Support/InitLLVM.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/raw_ostream.h>

#include <cstdio>
#include <cstdlib>

namespace {

int fail(const llvm::Twine& message) {
    llvm::errs() << message << '\n';
    return 1;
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
    const llvm::MemoryBufferRef ir((*input)->getBuffer(), "seed.ll");
    return keel::shim::compile_llvm_ir(ir, cfg, argv[5], llvm::errs());
}
