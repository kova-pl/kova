#pragma once

#include "keel/ir/ir.hpp"

#include <string>
#include <vector>

namespace keel::codegen {

#if defined(KEEL_VERIFY_LLVM_IR)
inline constexpr bool kDefaultVerifyLlvm = true;
#else
inline constexpr bool kDefaultVerifyLlvm = false;
#endif

struct CodegenOptions {
    bool release_opt = false;  // Default track: fast debug O0 or release AOT O3.
    int opt_level = -1;        // Explicit O0, O2 or O3, or -1 to select the track above.
    // Verifying the LLVM module is valuable for compiler tests, but dominates
    // -O0 incremental builds. Callers opt in via --verify-llvm; test targets
    // opt in by defining KEEL_VERIFY_LLVM_IR.
    bool verify_llvm = kDefaultVerifyLlvm;
};

struct CodegenTimings {
    double llvm_lower_us = 0;
    double llvm_codegen_us = 0;
};

class LlvmBackend {
public:
    [[nodiscard]] bool emit_llvm_ir(const ir::IrModule& mod,
                                    std::string& ir_out,
                                    std::string& error_out,
                                    const CodegenOptions& opts = {});

    [[nodiscard]] bool compile_object(const ir::IrModule& mod,
                                      const std::string& obj_path,
                                      std::string& error_out,
                                      const CodegenOptions& opts = {});

    [[nodiscard]] static std::vector<std::string> bootstrap_link_libraries();
    [[nodiscard]] static std::string executable_directory();
    [[nodiscard]] static int run_executable(const std::string& path, std::string& error_out);

    [[nodiscard]] static bool link_executable(const std::string& obj_path,
                                              const std::string& exe_path,
                                              std::string& error_out,
                                              const std::vector<std::string>& extra_libs = {});

    [[nodiscard]] const CodegenTimings& last_timings() const noexcept { return timings_; }

private:
    CodegenTimings timings_;
};

}  // namespace keel::codegen
