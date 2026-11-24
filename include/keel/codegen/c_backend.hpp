#pragma once

#include "keel/ir/ir.hpp"

#include <string>

namespace keel::codegen {

class CBackend {
public:
    [[nodiscard]] std::string emit_c(const ir::IrModule& mod);

    // Compiles emitted C11 source to a native executable using system `cc -O0` (Fast Debug track).
    [[nodiscard]] static bool compile_native(const std::string& c_source,
                                             const std::string& out_binary,
                                             std::string& error_out);
};

}  // namespace keel::codegen
