#pragma once

#include <string>
#include <unordered_set>

namespace llvm {
class Module;
}

namespace keel::codegen {

inline constexpr char kMaySuspend[] = "keel.may_suspend";
inline constexpr char kNoSuspend[] = "keel.no_suspend";
inline constexpr char kWasmRequireChunk[] = "keel_wasm_require_chunk";

[[nodiscard]] std::unordered_set<std::string> infer_stackless_functions(llvm::Module& module);

// Lower declared poll ABI entries and, when requested, eligible legacy spawn roots.
[[nodiscard]] bool run_stackless_coro_lowering(llvm::Module& module, bool legacy_spawn,
                                               std::string& error_out, bool wasm_entry = false,
                                               bool compact_wasm = false);

}  // namespace keel::codegen
