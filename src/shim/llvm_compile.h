#pragma once

#include "keel/shim/llvm_lld_shim.h"

namespace llvm {
class MemoryBufferRef;
class raw_ostream;
}  // namespace llvm

namespace keel::shim {

int compile_llvm_ir(llvm::MemoryBufferRef input, const KeelLlvmCompileConfig& config,
                    const char* object_path, llvm::raw_ostream& diagnostics);

}  // namespace keel::shim
