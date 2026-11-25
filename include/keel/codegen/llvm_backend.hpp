#pragma once

#include "keel/ir/ir.hpp"

#include <string>
#include <vector>

namespace keel::codegen {

struct CodegenOptions {
    bool release_opt = false;  // false = Fast Debug (-O0), true = Release AOT (-O2 PassBuilder)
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

    [[nodiscard]] static bool link_executable(const std::string& obj_path,
                                              const std::string& exe_path,
                                              std::string& error_out,
                                              const std::vector<std::string>& extra_libs = {});
};

}  // namespace keel::codegen
