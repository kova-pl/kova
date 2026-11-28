# Stage-0 C++ 退役、自举引导与编译器去 C++ 演进规范

> **状态**：`v0.1.0` 基线已实装无 Stage-0 前端引导闭环（Active Architecture & Release Governance Spec）
> **适用范围**：`bootstrap/`、`stage1/`、`src/{frontend,sema,comptime,ir,build,driver,codegen}/` 及版本发布流程
> **核心准则**：**KIR 永久保留为纯 Keel 内存态中端中枢**；退役对象是重复的 C++ Stage-0 前端/语义/降级管线、C++ 侧 `.kir` 反序列化与 `llvm_backend.cpp` 重型胶水层。所有门禁全绿前，删除动作严格按阶段推进。

## 1. 终态编译器架构：保留纯 Keel KIR 中枢，收缩 C++ 至百行薄垫片

Keel 编译器的终态管线并非绕开 KIR，而是**将 KIR 升级为纯 Keel 内存态强类型中端中枢（Typed KIR）**，彻底消除跨语言序列化双写与数万行 C++ 历史包袱：

```text
Keel 源码 (*.keel)
   │
   ▼  纯 Keel 前端与语义分析（stage1/lexer, parser, sema, comptime）
Typed HIR / AST
   │
   ▼  纯 Keel 降级与中端检查（所有权/模态 MemManager 孤岛校验、using/defer 展开、单态化、常量折叠、CGU 切分）
纯 Keel 内存态 Typed KIR  ◄── 核心中枢（永久保留；支持 --emit-kir 供调试与自举审计，常规编译纯内存流转）
   ├──► 纯 Keel LLVM IR 发射器（stage1/emit_llvm.keel，内存缓冲拼装 .ll，零磁盘 I/O）
   │       │
   │       ▼  llvm::MemoryBuffer::getMemBuffer(ptr, len)
   │    单文件冻结 C++ 薄垫片（src/shim/llvm_lld_shim.cpp，约 200 行：LLVM 23 PassBuilder/CoroSplit + 内嵌 lld）
   └──► 多后端分流扩展（WASM / View 字节码等复用同一套内存态 KIR 中枢）
```

各语言职责边界定稿如下：

| 层级 | 终态实现语言 | 代码规模目标 | 职责边界 |
| :--- | :--- | :--- | :--- |
| **编译器主体**（词法、语法、Sema、Typed KIR 中枢、`.ll` 发射、CLI、`keel.mod`、`fmt`、`lint`、`doc`、LSP） | **100% Keel**（`stage1/`） | 纯 Keel 演进 | 承担全部语言语义、中端分析优化、工程构建图与工具链逻辑 |
| **LLVM / LLD 原生薄垫片**（`llvm_lld_shim.cpp`） | **单文件 C++23** | **~200–300 LOC** | 接收内存缓冲 `.ll`，调用 LLVM 23 `parseAssembly`、`PassBuilder`（含 `CoroSplit`）产出内存态对象并直连进程内 `lld`（ELF / Mach-O / COFF），冻结后不再随 Keel 语法改动 |
| **原生运行时底座**（`src/runtime/*.c`） | **纯 C11 + 平台汇编** | 精简保留内核原语 | 仅保留有栈协程上下文切换、OS `mmap`/信号栈、`io_uring`/`kqueue`/`IOCP` 系统调用封装与 C ABI 入口；高层协议栈逐步上移至 `std.*` |

## 2. 自举与版本发布治理规范（SemVer 铁律：`0.x.0` vs `0.x.z`）

在 `0.x` 演进周期内，**版本号递增严格绑定自举编译链的兼容性边界**。任何提交与发版必须遵守以下硬性规则：

| 变更性质 | 判定标准（是否破坏当前引导编译契约） | 引导种子动作 | 必须发布的版本级别 |
| :--- | :--- | :--- | :--- |
| **破坏性自举更新**<br>（Breaking Bootstrap Change） | 满足任一条件即属破坏性更新：<br>1. **KIR 编码或指令集不兼容**：新增/修改/删除了引导所需的 KIR 指令文本格式，导致旧引导加载器或旧后端无法解析；<br>2. **自举 C-ABI 契约变更**：修改了 `kir_backend.h` 或 `stage1_host.h` 中自举必需的宿主符号签名；<br>3. **`stage1/` 源码自身采用新语法/新语义**：当前仓库内的 `bootstrap/stage1_seed.kir`（或上一个 `0.x.0` 发布版 `keelc`）已无法直接编译最新 `stage1/keelc_s1.keel`；<br>4. **引导种子载体升级**：例如引导种子从 `stage1_seed.kir` 切换为 `stage1_seed.ll` 或 `keelc_seed.wasm`。 | **必须刷新种子**：执行 `scripts/update_bootstrap_seed.sh` 完成「搭桥—过河—拆桥」滚动刷种并通过洁净室盲测，同步更新 `bootstrap/SEED_MANIFEST.txt`。 | **发布新的中版本（Minor）**<br>**`0.(x+1).0`**<br>（例如 `0.1.0` $\rightarrow$ `0.2.0` $\rightarrow$ `0.3.0`） |
| **非破坏性更新**<br>（Non-Breaking Change） | 同时满足以下全部条件：<br>1. **无需改动 `bootstrap/stage1_seed.kir`**：在保持当前 `0.x.0` 引导种子原封不动的前提下，`-DKEEL_BOOTSTRAP_FROM_SEED=ON`（以及上一 `0.x.0` 预编译 `keelc`）仍能直接编译最新 `stage1/keelc_s1.keel`；<br>2. **自举不动点保持全绿**：生成的编译器通过 `Stage-1 -> Stage-2 == Stage-3` 字节级固定点校验。<br>典型场景包括：编译器/运行时 Bug 修复、`std.*` 标准库扩展、优化 Pass 改进、`fmt`/`lint`/`doc`/LSP 增强，以及**仅向用户代码开放但 `stage1/` 源码自身尚未使用的向后兼容新特性**。 | **严禁无故刷种**：保持当前 `0.x` 系列的 `bootstrap/stage1_seed.kir` 不变，确保整个 `0.x.*` 补丁序列共享同一可信引导根。 | **发布小版本 / 补丁版本（Patch）**<br>**`0.x.z`**<br>（例如 `0.1.0` $\rightarrow$ `0.1.1` $\rightarrow$ `0.1.2`） |

> **工程推论（如何减少不必要的中版本跃迁）**：在开发新语言特性时，只要 `stage1/*.keel` 编译器源码自身暂不使用该新语法，旧引导种子就能直接编译出「支持该新语法」的新 `keelc`，此时可作为小版本（如 `0.1.x`）平滑交付；待需要让 `stage1/` 自身也用上新语法或重构 KIR 指令编码时，再集中执行一次滚动刷种并发布下一个中版本（`0.2.0`）。

## 3. `v0.1.0` 无 Stage-0 前端引导闭环与三种构建模式

`release/v0.1.0` 分支基于纯内核收敛节点 `f210864` 落地了完整的 KIR 引导基础设施：

- `bootstrap/boot_from_kir.c`：约 80 行纯 C11 极简引导驱动（目标名 `keelc-seed-boot`），零 `keel_frontend` 调用，直接读取 `bootstrap/stage1_seed.kir` 并通过 `keel_backend_link_kir(..., /*link_self_backend=*/1, "")` 还原出可自举的 `keelc-seed`。
- `bootstrap/stage1_seed.kir`：从 `Stage-2 == Stage-3` 不动点提取的确定性纯文本 KIR 引导种子（零宿主机绝对路径、零 OS/CPU `@cfg` 分支绑定）。
- `bootstrap/SEED_MANIFEST.txt`：记录种子版本、基线提交、字节数与 SHA-256 指纹：
  - `compiler_version=0.1.0`
  - `base_commit=f2108644010ffa86106965d64ccda1081e7eca4d`
  - `seed_bytes=1643206`（约 `1.57 MiB` 纯文本 KIR）
  - `seed_sha256=0558791913951292b9e9d12a00a3e3afc4ce216997c2cec285501e2be8f5875c`

### 3.1 三种 CMake 自举构建模式

1. **KIR 种子无 Stage-0 冷启动模式（推荐验证去 Stage-0 路径）**
   不构建 `keelc-bootstrap` 二进制，仅用 `boot_from_kir.c` 从 `bootstrap/stage1_seed.kir` 还原种子编译器并重编当前 `stage1/*.keel`：
   ```bash
   cmake -S . -B build/seed-release -G Ninja \
     -DCMAKE_BUILD_TYPE=Release \
     -DKEEL_BOOTSTRAP_FROM_SEED=ON
   cmake --build build/seed-release --target keelc
   test ! -e build/seed-release/keelc-bootstrap
   bash scripts/verify_bootstrap.sh build/seed-release
   ```
2. **外部预编译 `keelc` 引导模式（日常极速迭代与发行包接力构建）**
   直接指定已安装的同中版本 `keelc` 二进制跳过引导阶段：
   ```bash
   cmake -S . -B build/prebuilt-release -G Ninja \
     -DCMAKE_BUILD_TYPE=Release \
     -DKEELC_BOOTSTRAP=/path/to/keel-v0.1.0/bin/keelc
   cmake --build build/prebuilt-release --target keelc
   ```
3. **传统 C++ Stage-0 源码冷启动模式（归档删除前的对照兜底）**
   默认模式（不传上述两个开关时），构建 `keelc-bootstrap` 后引导 `stage1/keelc_s1.keel`。

> **本地快速链接选项**：在 Linux 本地开发或磁盘受限环境下，可附加 `-DKEEL_LINK_LLVM_DYLIB=ON` 链接系统共享 `libLLVM-23.so`（`keelc` 单体体积从静态全目标 `~162 MB` 降至 `~20 MB`，链接提速约 10 倍）；正式发行包保持默认 `OFF` 以产出零外部 `libLLVM.so` 依赖的静态单文件二进制。

### 3.2 首次提取与破坏性演进时的滚动刷种流程（「搭桥—过河—拆桥」）

- **从 Stage-0 不动点提取并盲测种子**：
  ```bash
  bash scripts/extract_bootstrap_seed.sh build/linux-x64-release
  ```
  该脚本自动串联五道门禁：① `Stage-0 -> Stage-1 -> Stage-2 == Stage-3` 固定点比对 $\rightarrow$ ② 拷贝 `stage2.kir` 至 `bootstrap/stage1_seed.kir` 并做宿主机路径零泄漏扫描 $\rightarrow$ ③ 生成 `bootstrap/SEED_MANIFEST.txt` $\rightarrow$ ④ 通过 `keelc-seed-boot` 还原编译器并重编 `stage1/` 比对 KIR 字节一致性 $\rightarrow$ ⑤ 拉起全新 `-DKEEL_BOOTSTRAP_FROM_SEED=ON` CMake 构建目录验证全程不生成 `keelc-bootstrap`。

- **中版本（`0.x.0`）破坏性更新时的滚动刷种协议**：
  当未来需要修改 KIR 指令格式或让 `stage1/` 使用新语法时，严禁一步到位直接删改旧解析分支，必须分两步提交并升级中版本号（例如 `0.1.x` $\rightarrow$ `0.2.0`）：
  1. **搭桥（兼容过渡态）**：在后端/发射器中新增新指令或新语法支持，同时暂时保留旧指令兼容分支（此时旧 `stage1_seed.kir` 仍能编译出「懂新格式」的过渡编译器）；
  2. **过河（滚动刷种）**：修改 `stage1/` 发射新格式、将版本号升至下一个中版本 `0.(x+1).0`，运行以下命令自动完成三代不动点重算、洁净室盲测与种子原子替换：
     ```bash
     bash scripts/update_bootstrap_seed.sh build/seed-release
     ```
  3. **拆桥（清理旧分支）**：新 `bootstrap/stage1_seed.kir` 已就位后，删除步骤 1 中的旧格式兼容分支，再次运行 `scripts/update_bootstrap_seed.sh` 确认 `Stage-2 == Stage-3` 字节级一致后提交发版。

## 4. 已完成自举面与剩余 C++ 依赖清退台账

### 4.1 当前 Stage-1 自举覆盖面

| 能力面 | Stage-1 纯 Keel 实现 | 剩余 C++ 宿主壳层 | 当前状态 |
| :--- | :--- | :--- | :--- |
| `keelc check` | `stage1/lexer.keel`、`parser.keel`、`sema_json.keel` | 多文件/`--watch` 调度壳层位于 `run_check_cli` | 前端与语义已自举 |
| `keelc build` / `run` | `stage1/keelc_s1.keel` 前端至 KIR 发射 | `keel.mod` 解析、进程启动、KIR$\rightarrow$LLVM/LLD 后端 | 前端已自举 |
| `keelc test` | 同 `build` 管线 + Stage-1 测试入口合成 | 宿主进程运行与 doctest 提取位于 C++ 工具层 | 前端已自举 |
| `keelc fmt` & LSP 格式化 | `stage1/fmt.keel`、`fmt_layout.keel`、`fmt_rules.keel` | 文件遍历、`--check`/`--stdin` 原子落盘 | 100% 自举 |
| LSP 语义分析 | `stage1_analyze_snapshot` | `src/driver/lsp.hpp` JSON-RPC 2.0 帧收发 | 分析核心已自举 |
| `keelc lint` / `doc` | 优先消费 Stage-1 语义快照 | 仍保留 Stage-0 回退分支与 C++ 渲染器 | Stage-1 优先，待断奶 |
| **编译器引导冷启动** | **`bootstrap/stage1_seed.kir` + `boot_from_kir.c`** | **`-DKEEL_BOOTSTRAP_FROM_SEED=ON` 跳过 `keelc-bootstrap`** | **`v0.1.0` 已实装** |

### 4.2 待解耦与清退的 C++ 依赖清单

静态审计命令：

```bash
grep -rn '#include "keel/\(frontend\|sema\|ir\)/' src include
grep -rn 'Lexer\|Parser\|AstContext\|Checker\|Lowerer\|IrModule' src/build src/driver src/codegen
grep -rn 'keel_frontend\|keel_sema\|keel_ir' CMakeLists.txt
```

1. **`keel_frontend`（`src/frontend/lexer.cpp`, `parser.cpp`, `formatter.cpp`）**
   - `src/build/manifest.cpp`、`src/build/fetch.inc`：仍调用 C++ `Lexer` 解析 `keel.mod` / `keel.work` $\rightarrow$ 迁移至 Stage-1 `stage1_parse_manifest` 或纯 Keel 清单解析器。
   - `src/build/step_dag.cpp`：使用 `AstContext` 求值 `build_cfg` $\rightarrow$ 迁移至 `stage1_evaluate_build_cfg`。
   - `include/keel/build/tidy.hpp`：用 C++ `Lexer` 扫描 import $\rightarrow$ 复用 `stage1_analyze_snapshot` 导入表。
   - `src/driver/driver.cpp`、`loader.cpp`、`fmt_tool.hpp`：隔离并删除 Stage-0 编译分支与 C++ formatter 兜底。

2. **`keel_sema` 与 `keel_comptime`（`src/sema/checker.cpp`, `bmeta.cpp`, `src/comptime/eval.cpp`）**
   - `src/driver/lint_tool.hpp`（`snapshot_from_stage0`）、`doc_tool.hpp`、`lsp.hpp`：删除 Stage-0 语义回退，100% 强制走 `stage1_analyze_snapshot`；将通用 JSON 解析抽离为独立轻量工具头。
   - `src/codegen/llvm_backend.cpp`、`src/driver/c_interop.hpp`：当前后端反序列化 KIR 时仍构造 `sema::TypePool` $\rightarrow$ 随 Phase 3 纯 Keel `.ll` 发射器落地一并退役。

3. **`keel_ir` 与重型 `keel_codegen`（`src/ir/*.cpp`, `src/codegen/llvm_backend.cpp`, `llvm_stackless.cpp`）**
   - 当前 `llvm_backend.cpp`（~7,900 行）将文本 KIR 反序列化回 C++ `ir::IrModule` 再调用 C++ `IRBuilder` 生成 LLVM IR。
   - 在 `stage1/` 升级为纯 Keel 内存态 Typed KIR 并新增 `stage1/emit_llvm.keel` 直接向内存缓冲发射 LLVM 23 `.ll` 后，`src/ir/`、`llvm_backend.cpp` 与 `llvm_stackless.cpp` 将整体替换为 ~200 行的 `src/shim/llvm_lld_shim.cpp`。

## 5. 分阶段去 C++ 路线图与删除门禁（P0–P4）

- **Phase 0（`v0.1.0` 已完成）—— 冻结内核基线与无 Stage-0 引导闭环**
  - [x] 基于 `f210864` 切出 `release/v0.1.0`，对齐全仓 `0.1.0` 版本标识与发行脚本。
  - [x] 落地 `bootstrap/boot_from_kir.c`、`-DKEEL_BOOTSTRAP_FROM_SEED=ON`、`scripts/extract_bootstrap_seed.sh` 与 `scripts/update_bootstrap_seed.sh`。
  - [x] 提取并通过洁净室盲测固化 `bootstrap/stage1_seed.kir`（SHA-256: `05587919...8f5875c`）。
- **Phase 1（目标 `v0.2.0`）—— 斩断 `keel_build` / `keel_driver` 对 Stage-0 C++ 前端与 Sema 的依赖，删除 ~1.8 万行 Stage-0 C++**
  - [ ] 迁移 `manifest.cpp`、`step_dag.cpp`、`tidy.hpp`、`lint_tool.hpp` 的 Stage-0 AST/Sema 调用至 Stage-1。
  - [ ] 将 `KEEL_BOOTSTRAP_FROM_SEED=ON` 设为默认构建路径，归档并移除 `src/frontend/`、`src/sema/`、`src/comptime/` 与 `src/ir/lower.cpp`（因改变默认自举链路，按第 2 节规范发布 **`v0.2.0`**）。
- **Phase 2（目标 `v0.3.0`）—— 升级 `stage1/` 纯 Keel 内存态 Typed KIR 中枢并下沉 CLI/工具链**
  - [ ] 在 `stage1/` 中完善内存态 Typed KIR 数据结构与分析 Pass（模态孤岛校验、清理链展开、CGU 哈希切分），并将 `lint` / `doc` / LSP 协议壳层迁入纯 Keel。
- **Phase 3（目标 `v0.4.0`）—— 纯 Keel 内存缓冲直出 `.ll` + 200 行 `llvm_lld_shim.cpp` 替换 `llvm_backend.cpp`**
  - [ ] 新增 `stage1/emit_llvm.keel`，从内存态 Typed KIR 直接拼装目标无关/目标精确的 LLVM 23 `.ll` 内存缓冲。
  - [ ] 新增单文件 `src/shim/llvm_lld_shim.cpp`（`MemoryBuffer` $\rightarrow$ `PassBuilder` / `CoroSplit` $\rightarrow$ 内嵌 `lld`），引导种子切换为 `bootstrap/stage1_seed.ll`（按第 2 节规范发布 **`v0.4.0`**），彻底删除 `llvm_backend.cpp`、`llvm_stackless.cpp` 与 C++ `IrModule`。
- **Phase 4（`v0.5.0` $\rightarrow$ `v1.0`）—— 运行时 C 代码瘦身与单目标 LLVM 裁剪打包**
  - [ ] 将 HTTP/SQL/TLS 高层逻辑收敛至纯 Keel `std.*`，`src/runtime/*.c` 仅保留纤程/OS 系统调用微内核；各平台发行包按宿主架构裁剪静态 LLVM Target，大幅压缩 `keelc` 发行体积。
