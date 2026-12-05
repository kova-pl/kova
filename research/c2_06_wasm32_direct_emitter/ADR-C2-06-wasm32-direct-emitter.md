# ADR-C2-06：免 LLVM 流式直出 Wasm32 字节码后端与确定性分层模块亚毫秒热替换（KOV-738）

## 1. 背景与主线瓶颈
主线 `src/codegen/llvm_backend.cpp:4762-5015` 在构建 `wasm32` 及 `kovar-ui` Web 预览目标时，必须将模块全量降级为 LLVM IR、运行 `PassBuilder` 并写出 `.o/.wasm` 后重新实例化。由于 WebAssembly 本身就是结构化控制流栈式字节码（`block`/`loop`/`br_if`），开发态完全无需经过 LLVM 寄存器分配与指令选择。

## 2. 核心设计（`include/keel/compile_v2/wasm32_direct_emitter.hpp`）
1. **单趟流式 Wasm32 编码器（`Wasm32DirectEmitter`）**：零 LLVM 依赖，直接在内存中流式编码 `\0asm\x01` 魔数、ULEB128/SLEB128 变长整数及 `Type`/`Import`/`Function`/`Export`/`Element`/`Code` Section。
2. **状态保持分层热替换（`emit_hotswap_patch_chunk`）**：宿主模块导入共享 `env.memory`（`WebAssembly.Memory`）与 `env.__indirect_function_table`（`WebAssembly.Table`）。修改单个 UI 组件函数时，仅发射 `~165 B` 的单函数补丁 Chunk，通过 Active `Element` 段原子覆写目标 `table_slot`，100% 保留线性内存中的组件状态与 Arena 数据。
3. **双轨路由契约**：`kovar dev --target wasm32` / `kovar-ui preview` 默认走 `Wasm32DirectEmitter`；`--release` 产线发布继续走 LLVM `-O3` + `wasm-simd128` 向量化后端。
