#pragma once

#include "keel/ir/ir.hpp"

#include <string>

namespace keel::codegen {

class LlvmBackend {
public:
    // Translates Keel IR into verified LLVM 23 IR text (for `--emit-llvm` and tests).
    [[nodiscard]] bool emit_llvm_ir(const ir::IrModule& mod,
                                    std::string& ir_out,
                                    std::string& error_out);

    // Translates Keel IR -> LLVM IR -> native ELF/Mach-O object file via LLVM TargetMachine.
    [[nodiscard]] bool compile_object(const ir::IrModule& mod,
                                      const std::string& obj_path,
                                      std::string& error_out);

    // Links the LLVM-generated object file with libkeel_rt.a into a native executable.
    [[nodiscard]] static bool link_executable(const std::string& obj_path,
                                              const std::string& exe_path,
                                              std::string& error_out);
};

}  // namespace keel::codegen
