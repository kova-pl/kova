# ADR-C2-08：HIR 模态区域逃逸分析与局部 Arena 静态栈化标量化（编译降指令与运行双提速，KOV-740）

## 1. 背景与双重收益机制
Kovar 语言原生具备显式 `ArenaMgr` 与 `FrozenIsland` 内存模态以及 `may_suspend` 协程染色契约。若将函数内短生命周期、未逃逸的局部 `Arena` 对象一律降级为 `keel_arena_enter` / `keel_chunk_mgr_alloc` / `keel_evacuate_check` 外部调用，不仅产生运行期调用与内存读写开销，还会因外部指针别名阻断 LLVM `SROA`/`Mem2Reg`，显著膨胀 LLVM `-O3` 优化遍的指令规模与编译时间。

## 2. 核心设计（`include/keel/compile_v2/modal_escape_scalarizer.hpp`）
1. **$O(V+E)$ 单趟别名与挂起点前缀和判定（`ModalEscapeScalarizer`）**：跟踪别名传递链 `[def_idx, last_use_idx]`，利用 `suspend_prefix` 前缀和在 $O(1)$ 内判定生命周期是否跨越 `SuspendPoint` / `CallMaySuspend`。
2. **协程栈安全红线**：任何跨越无栈协程挂起点的对象（即使不逃逸出当前函数）严禁提升至原生 C 栈帧（防止协程挂起回退 C 栈导致悬垂指针），100% 保留在堆 `Arena` 中；仅将非逃逸且不跨挂起点的定长对象直接改写为纯 SSA 标量，一举削减 LLVM IR 规模、加速 `-O3` 编译并大幅提升运行期吞吐。
