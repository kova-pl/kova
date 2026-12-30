// Exercise the bridge flag independently of the frontend's range analysis.
#include "cbpir_wire.h"
#include "llvm_bridge.h"
#include <fstream>
#include <iostream>
#include <vector>

int main(int argc, char** argv) {
    using namespace kova::cbpir;
    if (argc != 3) return 1;
    std::ifstream file(argv[1], std::ios::binary);
    std::vector<uint8_t> bytes(std::istreambuf_iterator<char>{file}, {});
    CbpirView view{};
    if (!CbpirView::parse(bytes.data(), bytes.size(), view)) return 2;
    for (size_t i = 0; i < view.inst_count; ++i) {
        auto& inst = const_cast<CbpirInst&>(view.insts[i]);
        if (inst.opcode == CBPIR_OP_SLICE_SUB) inst.flags |= CBPIR_FLAG_INBOUNDS;
    }
    kova_llvm_bridge_cgu* cgu = nullptr;
    kova_llvm_bridge_cgu_options options{{KOVA_LLVM_BRIDGE_NATIVE}};
    kova_llvm_bridge_pir_options pir{};
    kova_llvm_bridge_error error{};
    bool failed = kova_llvm_bridge_cgu_create(&options, &cgu, &error) ||
        kova_llvm_bridge_cgu_lower_pir(cgu, bytes.data(), bytes.size(), &pir, &error) ||
        kova_llvm_bridge_cgu_emit_ir(cgu, argv[2], &error);
    kova_llvm_bridge_cgu_destroy(cgu);
    if (failed) std::cerr << error.message << '\n';
    return failed;
}
