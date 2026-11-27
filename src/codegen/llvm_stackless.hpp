#pragma once

#include <string>

namespace llvm {
class Module;
}

namespace keel::codegen {

inline constexpr char kMaySuspend[] = "keel.may_suspend";
inline constexpr char kNoSuspend[] = "keel.no_suspend";

// Lower declared poll ABI entries and, when requested, eligible legacy spawn roots.
[[nodiscard]] bool run_stackless_coro_lowering(llvm::Module& module, bool legacy_spawn,
                                               std::string& error_out);

}  // namespace keel::codegen
