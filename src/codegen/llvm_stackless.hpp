#pragma once

#include <string>

namespace llvm {
class Module;
}

namespace keel::codegen {

/* Tier 4: rewrites eligible keel_vthread_spawn_native roots and their
 * may-suspend call graph into LLVM 23 switched-resume coroutines. Ineligible
 * roots are left untouched and keep the stackful fallback. */
[[nodiscard]] bool run_stackless_coro_lowering(llvm::Module& module, std::string& error_out);

}  // namespace keel::codegen
