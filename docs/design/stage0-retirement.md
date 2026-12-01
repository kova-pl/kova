# Stage-0 C++ Frontend Retirement

> **Status**: Phase 1 completed with the Stage-0-free default in `v0.2.0`. The legacy compiler remains available for source bootstrap and parity tests.
> **Scope**: `stage1/`, `src/frontend/`, `src/sema/`, `src/ir/`, `keel_build`, and the Stage-0 bootstrap path

---

## Checkpoint 1 — Stage-0 C++ Frontend Frozen as Bootstrap Seed Only

The freeze starts at the Architecture Ablation Report §6 baseline, `8cb2111`.
All new language and UI features target Stage-1 exclusively, including syntax,
type checking, lowering, diagnostics, formatting, and tooling support.

- Preserve the seed language and formatter in `src/{frontend,sema,ir}/` and
  the corresponding headers. Limit changes there to fixes that keep the
  frozen seed able to compile Stage-1.
- Use `keelc-bootstrap` for a source cold start and seed verification.
  Configure `-DKEEL_BOOTSTRAP_FROM_SEED=OFF -DKEEL_LEGACY_STAGE0=ON` for this mode.
  To build Stage-1 with a prebuilt compiler, configure `-DKEEL_BOOTSTRAP_FROM_SEED=OFF`
  and `-DKEELC_BOOTSTRAP=/absolute/path/to/keelc`. Verify the Stage-2/Stage-3 fixed
  point when replacing a seed.
- Use Stage-1 snapshots as the source of semantic body facts. Stage-1 emits
  calls, context uses, manager scopes and retention edges, allocation sites,
  and inferred effects, including `may_evacuate` and `may_cold_err`. The
  C++ bridge validates and decodes the JSON. Missing required facts or invalid
  records fail with a diagnostic. Syntax-only checks and source errors
  explicitly mark body facts unavailable.

### Seed migration sentinels

At `8cb2111`, the **228 dual-compiler seed cases** are the expanded calls to
`verify` in `scripts/verify_stage1_parity.sh <build-dir> --gate=all`. Each case
runs `keelc-bootstrap` and public `keelc` on the same input and compares exit
status and stdout. Negative cases also compare the primary diagnostic code
and check source spans where the fixture specifies them.

| Script entry point | Seed cases to preserve |
| :--- | :--- |
| `verify_core` | The `verify` calls for scalar and error types, package visibility, ownership, effects, context, annotations, comptime, templates, const generics, dyn traits, patterns, select, runtime access, and project/import resolution |
| `verify_struct_field_defaults` | Defaults, diagnostics, package visibility, and generated metadata consumers that enter through `verify` |
| `verify_v1` | Bounded-container success and marked-diagnostic fixtures routed through `verify` |
| `--gate=all` fixture loops | Positive and negative cases from `tests/stage1_conformance/`, examples, `tests/pass/`, and `tests/fail/`, plus the RFC 2 import/context and path-with-spaces cases |

Keep these cases as a migration sentinel while the source seed is supported.
The report's static count of 503 covers the broader gate, which includes
Stage-1 conformance, formatter checks, and dedicated metadata checks.
Put new frontend feature coverage in the Stage-1 conformance or tooling suites.

---

## 1. What Is Already Self-Hosted

The normal, multi-stage `keelc` is the Stage-1 compiler. Its lexical, parsing,
semantic, formatting, and KIR-generation work is implemented in `stage1/*.keel`.
The C++ code retained in that binary is the LLVM/LLD backend, host services, and
the CLI/tool shells.

| Surface | Stage-1 implementation | Remaining C++ shell | State |
| :--- | :--- | :--- | :--- |
| `keelc check` | `stage1/lexer.keel`, `parser.keel`, `sema_json.keel` | Multi-file/watch orchestration in `run_check_cli` | Self-hosted |
| `keelc build` | `stage1/keelc_s1.keel` frontend to KIR | Project resolution (`keel.mod`), LLVM/LLD backend | Self-hosted frontend |
| `keelc run` | Same KIR path as `build` | Host process launch | Self-hosted frontend |
| `keelc test` | Same KIR path plus Stage-1 test synthesis | Host process launch; doctest dispatch remains in C++ tools | Self-hosted frontend |
| `keelc emit-header` | Stage-1 KIR generation | C header emission through the KIR backend in `keel_codegen` | Self-hosted frontend |
| LSP analysis | `stage1_analyze_snapshot` | JSON-RPC framing and protocol state in `src/driver/lsp.hpp` | Self-hosted analysis |
| LSP formatting | `stage1_format_source` | LSP edit/range plumbing | Self-hosted formatter |
| `keelc fmt` | `stage1/fmt.keel`, `fmt_layout.keel`, `fmt_rules.keel` | File walking, `--check`/`--stdin`, atomic replacement | Self-hosted formatter |
| `keelc lint` | Stage-1 semantic snapshots | C++ lint policy and rendering in `keel_host_driver` | Self-hosted analysis |
| `keelc doc` | Stage-1 semantic snapshots | C++ documentation model and renderer in `keel_host_driver` | Self-hosted analysis |

Key formatter files:

- `stage1/fmt.keel` - trivia-preserving scanner, template strings, comments,
  error sentinels.
- `stage1/fmt_layout.keel` - delimiter validation, line layout, line wrapping,
  idempotent re-rendering.
- `stage1/fmt_rules.keel` - spacing, prefix operators, binders, import sorting.
- `stage1/keelc_s1.keel` - exports `stage1_format_source` and
  `stage1_format_available`.
- `src/driver/stage1_bridge.cpp` - weak-linked formatter bridge using
  `KEELFMT1\n` for success and `KEELFMTE1\n` for errors.

The host driver calls the Stage-1 formatter. The legacy driver compiles the C++
fallback in `src/driver/fmt_tool.hpp` and `src/driver/lsp.hpp` for use when the
Stage-1 formatter is unavailable.

---

## 2. Checkpoint 2 — Public Compiler Link Graph [DONE]

These are the direct links between the in-tree compiler targets in
[`CMakeLists.txt`](../../CMakeLists.txt). CMake defines these targets in all
three bootstrap modes.

```text
keelc-seed-boot    --PRIVATE--> keel_host_driver
keel_host_driver  --PUBLIC---> keel_codegen, keel_build
keel_host_driver  --PRIVATE--> keel_obs
keel_codegen      --PUBLIC---> keel_ir_analysis
keel_codegen      --PRIVATE--> keel_rt, keel_build
keel_ir_analysis  --PUBLIC---> keel_common
keel_build        --PUBLIC---> keel_common
```

`keel_common` builds `src/common/diag.cpp` and publishes the shared include
directory. `keel_codegen` also links LLVM and LLD privately. CMake selects
`lldMachO` on Apple platforms, `lldCOFF` on Windows, or `lldELF` elsewhere,
along with the Wasm and common LLD libraries. The `keel_codegen` dependencies
on `keel_rt_compact`, `keel_crypto_rt`, and `keel_rt_wasm` establish build
order through `add_dependencies`. `keel_obs` privately links
`ws2_32` on Windows or `Threads::Threads` and `${CMAKE_DL_LIBS}` elsewhere.
`keel_rt` links the same platform libraries with `PUBLIC` visibility.

`KEEL_LEGACY_STAGE0=ON` adds these targets and links.

```text
keelc-bootstrap   --PRIVATE--> keel_driver
keel_driver       --PUBLIC---> keel_codegen, keel_build, keel_ir, keel_comptime
keel_driver       --PRIVATE--> keel_obs
keel_ir           --PUBLIC---> keel_ir_analysis, keel_sema
keel_sema         --PUBLIC---> keel_frontend
keel_sema         --PRIVATE--> keel_build
keel_comptime     --PUBLIC---> keel_frontend
keel_frontend     --PUBLIC---> keel_common
```

`keel_host_driver` compiles the shared driver sources with `KEEL_HOST_ONLY=1`.
The optional `keel_driver` compiles those sources with the legacy paths enabled
and adds `src/driver/loader.cpp`.

The public `keelc` is produced by a custom command that compiles
`stage1/keelc_s1.keel`. In every bootstrap mode,
`scripts/gen_backend_rsp.py` extracts `keel_backend_libs.rsp` from the
`keelc-seed-boot` link command, so the public link closure follows the shared
graph even when legacy targets are enabled. The Stage-1 build receives the file
through `KEEL_BACKEND_RSP`. KIR-seed and prebuilt compilers receive
`--self-link`. In legacy source mode, `keelc-bootstrap` adds the response file
automatically when it sees the self-hosted backend entry points.

The `keelc_stage2_no_stage0` CTest checks the response file for legacy linker
inputs and the public `keelc` for defined Stage-0 symbols. The response-file
audit catches legacy archives even when the linker extracts no members. After
generating Stage-2 and Stage-3 with `scripts/verify_bootstrap.sh`, audit those
executables with their symbol tables intact.

```bash
python3 scripts/verify_stage2_no_stage0.py \
  --rsp build/seed-release/keel_backend_libs.rsp --build-dir build/seed-release \
  build/seed-release/keelc-stage2 build/seed-release/keelc-stage3
```

Use these source searches to review the remaining header and code references.
The legacy driver and the shared backend both contribute hits.

```bash
rg -n '#include "keel/(frontend|sema|ir)/' src include
rg -n 'Lexer|Parser|AstContext|Checker|Lowerer|IrModule' src/build src/driver src/codegen
rg -n 'keel_frontend|keel_sema|keel_ir' CMakeLists.txt
```

### 2.1 `keel_frontend`

`keel_frontend` contains the C++ lexer, parser, and formatter. The legacy
driver, comptime evaluator, and semantic checker retain them for the source
bootstrap and comparison tests. `keel_build` uses its own lexer for manifest,
dependency, and import readers and its own parser and evaluator for `build_cfg`.
The shared KIR headers still use types from `include/keel/frontend/`, including
token and AST types.

### 2.2 `keel_sema`

`keel_sema` compiles the legacy checker and `.bmeta` implementation. Production
lint, doc, and LSP use Stage-1 snapshots. The Stage-1 bridge and the build
metadata readers use the header-only JSON reader in `keel/common/json.hpp`.
The C++ KIR backend still reconstructs `sema::TypePool` from serialized KIR
using types from `include/keel/sema/`.

### 2.3 `keel_ir`

`keel_ir` compiles `src/ir/lower.cpp` for Stage-0 AST lowering.
`keel_ir_analysis` separately compiles `src/ir/analysis.cpp` for both pipelines.
The production backend deserializes Stage-1 KIR into `ir::IrModule` and uses
the shared analysis and type model. Retiring those sources and headers requires
moving their remaining backend users to the Typed KIR and LLVM emission path
described in Phases 2 and 3 below.

---

## 3. Retirement Milestones

### Milestone 1 - Self-hosted `fmt` [DONE]

- [x] Add pure-Keel formatter split under 500 LOC per file:
  `stage1/fmt.keel`, `stage1/fmt_layout.keel`, `stage1/fmt_rules.keel`.
- [x] Preserve comments, ASI boundaries, raw strings, char literals, and nested
  template strings.
- [x] Handle compact `::`, ranges, closures, binders, generics, attributes,
  pointer types, postfix `?`, unary and binary operators.
- [x] Return errors for invalid templates, unterminated strings/comments, and
  unbalanced delimiters.
- [x] Export `stage1_format_source` / `stage1_format_available` through the
  weak-linked bridge.
- [x] Route self-hosted `keelc fmt` and LSP formatting through Stage-1.
- [x] Verify corpus parity, strict idempotency, and LSP formatting.

Exit evidence:

```bash
build/ws1-fmt-selfhost/keelc fmt --stdin < tests/stage1_conformance/wa55_pos_comptime_bitwise.keel
node editors/vscode/test_lsp_stdio.mjs build/ws1-fmt-selfhost/keelc
```

### Milestone 2 - Prebuilt `-DKEELC_BOOTSTRAP` [DONE]

- [x] Add `KEELC_BOOTSTRAP` as a `CACHE FILEPATH`.
- [x] Reject a configured path that does not exist.
- [x] Use the configured executable directly for the Stage-1 custom command.
- [x] Add `--self-link` for the prebuilt path so the generated Stage-1 compiler
  links the host driver symbols, matching the C++ seed's automatic behavior.
- [x] With legacy support enabled, mark `keelc-bootstrap` `EXCLUDE_FROM_ALL`
  when the prebuilt compiler or KIR seed supplies the bootstrap compiler.
  Legacy test targets can still pull it into the build.
- [x] Retain the opt-in C++ source bootstrap for seed maintenance.

Exit evidence:

```bash
cmake -S . -B build/ws1-fmt-prevboot -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DKEEL_BOOTSTRAP_FROM_SEED=OFF \
  -DKEELC_BOOTSTRAP="$(pwd)/build/ws1-fmt-selfhost/keelc"
cmake --build build/ws1-fmt-prevboot --target keelc
test ! -e build/ws1-fmt-prevboot/keelc-bootstrap
build/ws1-fmt-prevboot/keelc --version
```

### Milestone 3 - Isolate the Legacy Source Pipeline [DONE]

- [x] Decouple `keel_build` from the Stage-0 frontend with independent manifest,
  dependency, import, and `build_cfg` readers.
- [x] Compile the legacy loader, compiler pipeline, and tool fallbacks in
  `keel_driver`. The public compiler's `keel_host_driver` uses Stage-1 for
  language analysis and formatting.
- [x] Share the JSON reader from `include/keel/common/json.hpp` and link
  `keel_ir_analysis` independently of `keel_ir`.
- [x] Use the host/backend response file from Section 2 in all three bootstrap
  modes and register the public link audit in CTest.

The independent C++ build readers and the Stage-1 tool shells remain in the
host implementation. Shared KIR analysis and type metadata remain in use
until the backend migration in Phase 3.

### Milestone 4 - Prebuilt Bootstrap Release And Checksums

Release CI packages the public Stage-1 compiler as `keel-v<version>-<platform>`
and publishes `SHA256SUMS.txt`. Use
`scripts/verify_bootstrap_release.sh --check-package <archive> <SHA256SUMS.txt>`
to verify the local archive's checksum and layout. Pin any bootstrap archive
used by CI by version and SHA-256.

For the release bootstrap gate, extract the verified package, run the extracted
`keelc --version`, and configure a matching source checkout with
`-DKEEL_BOOTSTRAP_FROM_SEED=OFF -DKEEL_LEGACY_STAGE0=OFF` and
`-DKEELC_BOOTSTRAP=<absolute-path-to-extracted-keelc>`. The new build generates
its own `keel_backend_libs.rsp` from its local host/backend targets. Build
`keelc` and run `scripts/verify_bootstrap.sh` or `scripts/verify_bootstrap.ps1`
on that build to check the Stage-2/Stage-3 fixed point.

### Milestone 5 - Archive And Delete The Stage-0 Frontend

Do not delete source until all gates are green:

- [ ] Resolve the remaining source and header dependencies in Section 2 before
  moving the legacy tree.
- [ ] Rebuild and verify the fixed point with the published bootstrap archive
  and `KEEL_LEGACY_STAGE0=OFF`.
- [ ] Stage-2 and Stage-3 KIR, objects, and executables are byte-identical.
- [ ] Full `ctest` is green.
- [ ] LSP test is `13/13 PASS`.
- [ ] Formatter corpus parity and idempotency are green.
- [ ] Release bootstrap checksum verification is green on every supported host.

Deletion order:

1. Keep the public link audit green for the KIR-seed, prebuilt, and legacy
   source bootstrap modes.
2. Replace or relocate the shared IR analysis, type model, and headers used
   by the backend before moving `src/ir/` and the related headers.
3. Remove the opt-in Stage-0 targets and tests from the active CMake build
   after the release bootstrap is verified.
4. Move the retired tree to `archive/stage0/` for one release cycle:
   - `src/frontend/`
   - `src/sema/`
   - `src/ir/`
   - related `include/keel/{frontend,sema,ir}/` headers
   - `src/comptime/`
   - legacy frontend/pipeline tests
5. After one green release, delete the archive.

Final acceptance:

```bash
rg -n '#include "keel/(frontend|sema|ir)/' src include
cmake --build build/ws1-fmt-selfhost
ctest --test-dir build/ws1-fmt-selfhost --output-on-failure
scripts/verify_bootstrap.sh build/ws1-fmt-selfhost
node editors/vscode/test_lsp_stdio.mjs build/ws1-fmt-selfhost/keelc
```

Review the first command's results for references to archived headers. The
remaining commands must stay green throughout every checkpoint.

---

## Stage-0 C++ 退役、自举引导与编译器去 C++ 演进规范

> **状态**：`v0.2.0` 已默认使用 KIR 种子引导。Stage-0 源码引导和对照测试需显式启用。
> **适用范围**：`bootstrap/`、`stage1/`、`src/{frontend,sema,comptime,ir,build,driver,codegen}/` 及版本发布流程
> **核心准则**：**KIR 永久保留为纯 Keel 内存态中端中枢**；退役对象是重复的 C++ Stage-0 前端/语义/降级管线、C++ 侧 `.kir` 反序列化与 `llvm_backend.cpp` 重型胶水层。所有门禁全绿前，删除动作严格按阶段推进。

### 1. 终态编译器架构：保留纯 Keel KIR 中枢，收缩 C++ 至百行薄垫片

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

### 2. 自举与版本发布治理规范（SemVer 铁律：`0.x.0` vs `0.x.z`）

在 `0.x` 演进周期内，**版本号递增严格绑定自举编译链的兼容性边界**。任何提交与发版必须遵守以下硬性规则：

| 变更性质 | 判定标准（是否破坏当前引导编译契约） | 引导种子动作 | 必须发布的版本级别 |
| :--- | :--- | :--- | :--- |
| **破坏性自举更新**<br>（Breaking Bootstrap Change） | 满足任一条件即属破坏性更新：<br>1. **KIR 编码或指令集不兼容**：新增/修改/删除了引导所需的 KIR 指令文本格式，导致旧引导加载器或旧后端无法解析；<br>2. **自举 C-ABI 契约变更**：修改了 `kir_backend.h` 或 `stage1_host.h` 中自举必需的宿主符号签名；<br>3. **`stage1/` 源码自身采用新语法/新语义**：当前仓库内的 `bootstrap/stage1_seed.kir`（或上一个 `0.x.0` 发布版 `keelc`）已无法直接编译最新 `stage1/keelc_s1.keel`；<br>4. **引导种子载体升级**：例如引导种子从 `stage1_seed.kir` 切换为 `stage1_seed.ll` 或 `keelc_seed.wasm`。 | **必须刷新种子**：执行 `scripts/update_bootstrap_seed.sh` 完成「搭桥—过河—拆桥」滚动刷种并通过洁净室盲测，同步更新 `bootstrap/SEED_MANIFEST.txt`。 | **发布新的中版本（Minor）**<br>**`0.(x+1).0`**<br>（例如 `0.1.0` $\rightarrow$ `0.2.0` $\rightarrow$ `0.3.0`） |
| **非破坏性更新**<br>（Non-Breaking Change） | 同时满足以下全部条件：<br>1. **无需改动 `bootstrap/stage1_seed.kir`**：在保持当前 `0.x.0` 引导种子原封不动的前提下，`-DKEEL_BOOTSTRAP_FROM_SEED=ON`（以及上一 `0.x.0` 预编译 `keelc`）仍能直接编译最新 `stage1/keelc_s1.keel`；<br>2. **自举不动点保持全绿**：生成的编译器通过 `Stage-1 -> Stage-2 == Stage-3` 字节级固定点校验。<br>典型场景包括：编译器/运行时 Bug 修复、`std.*` 标准库扩展、优化 Pass 改进、`fmt`/`lint`/`doc`/LSP 增强，以及**仅向用户代码开放但 `stage1/` 源码自身尚未使用的向后兼容新特性**。 | **严禁无故刷种**：保持当前 `0.x` 系列的 `bootstrap/stage1_seed.kir` 不变，确保整个 `0.x.*` 补丁序列共享同一可信引导根。 | **发布小版本 / 补丁版本（Patch）**<br>**`0.x.z`**<br>（例如 `0.1.0` $\rightarrow$ `0.1.1` $\rightarrow$ `0.1.2`） |

> **工程推论（如何减少不必要的中版本跃迁）**：在开发新语言特性时，只要 `stage1/*.keel` 编译器源码自身暂不使用该新语法，旧引导种子就能直接编译出「支持该新语法」的新 `keelc`，此时可作为小版本（如 `0.1.x`）平滑交付；待需要让 `stage1/` 自身也用上新语法或重构 KIR 指令编码时，再集中执行一次滚动刷种并发布下一个中版本（`0.2.0`）。

### 3. KIR 引导基线与三种构建模式

`release/v0.1.0` 分支基于纯内核收敛节点 `f210864` 落地了完整的 KIR 引导基础设施：

- `bootstrap/boot_from_kir.c`：约 80 行纯 C11 极简引导驱动（目标名 `keelc-seed-boot`），零 `keel_frontend` 调用，直接读取 `bootstrap/stage1_seed.kir` 并通过 `keel_backend_link_kir(..., /*link_self_backend=*/1, "")` 还原出可自举的 `keelc-seed`。
- `bootstrap/stage1_seed.kir`：从 `Stage-2 == Stage-3` 不动点提取的确定性纯文本 KIR 引导种子（零宿主机绝对路径、零 OS/CPU `@cfg` 分支绑定）。
- `bootstrap/SEED_MANIFEST.txt`：记录种子版本、基线提交、字节数与 SHA-256 指纹：
  - `compiler_version=0.1.0`
  - `base_commit=f2108644010ffa86106965d64ccda1081e7eca4d`
  - `seed_bytes=1643206`（约 `1.57 MiB` 纯文本 KIR）
  - `seed_sha256=0558791913951292b9e9d12a00a3e3afc4ce216997c2cec285501e2be8f5875c`

#### 3.1 三种 CMake 自举构建模式

1. **KIR 种子冷启动模式（`v0.2.0` 起默认启用）**
   默认组合为 `KEEL_BOOTSTRAP_FROM_SEED=ON`、`KEEL_LEGACY_STAGE0=OFF`。链接 `keel_host_driver` 的 `keelc-seed-boot` 从 `bootstrap/stage1_seed.kir` 还原种子编译器，再由种子编译器引导当前 `stage1/*.keel`。
   ```bash
   cmake -S . -B build/seed-release -G Ninja \
     -DCMAKE_BUILD_TYPE=Release
   cmake --build build/seed-release --target keelc
   test ! -e build/seed-release/keelc-bootstrap
   bash scripts/verify_bootstrap.sh build/seed-release
   ```
2. **外部预编译 `keelc` 引导模式（日常极速迭代与发行包接力构建）**
   指定已安装的同中版本 `keelc` 来编译当前 Stage-1。此模式仍构建本地 `keelc-seed-boot`，用于生成当前构建的后端链接响应文件。
   ```bash
   cmake -S . -B build/prebuilt-release -G Ninja \
     -DCMAKE_BUILD_TYPE=Release \
     -DKEEL_BOOTSTRAP_FROM_SEED=OFF \
     -DKEELC_BOOTSTRAP=/path/to/keel-v0.2.0/bin/keelc
   cmake --build build/prebuilt-release --target keelc
   ```
3. **传统 C++ Stage-0 源码冷启动模式（归档删除前的对照兜底）**
   设置 `-DKEEL_BOOTSTRAP_FROM_SEED=OFF -DKEEL_LEGACY_STAGE0=ON`，保持 `KEELC_BOOTSTRAP` 为空。构建 `keelc-bootstrap` 后用它引导 `stage1/keelc_s1.keel`，生成的公开编译器仍使用 `keelc-seed-boot` 提供的宿主链接依赖。

   在 KIR 种子或预编译模式下也可启用 `KEEL_LEGACY_STAGE0=ON` 来运行旧管线的对照测试。此时 `keelc-bootstrap` 标记为 `EXCLUDE_FROM_ALL`，依赖它的测试目标仍可触发构建。

> CMake 检测到共享 LLD 时会配套链接共享 LLVM。使用静态 LLD 的非 Windows 构建可设置 `KEEL_LINK_LLVM_DYLIB=ON` 选择共享 LLVM。

#### 3.2 首次提取与破坏性演进时的滚动刷种流程（「搭桥—过河—拆桥」）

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

### 4. 已完成自举面与剩余 C++ 依赖清退台账

#### 4.1 当前 Stage-1 自举覆盖面

| 能力面 | Stage-1 纯 Keel 实现 | 剩余 C++ 宿主壳层 | 当前状态 |
| :--- | :--- | :--- | :--- |
| `keelc check` | `stage1/lexer.keel`、`parser.keel`、`sema_json.keel` | 多文件/`--watch` 调度壳层位于 `run_check_cli` | 前端与语义已自举 |
| `keelc build` / `run` | `stage1/keelc_s1.keel` 前端至 KIR 发射 | `keel.mod` 解析、进程启动、KIR$\rightarrow$LLVM/LLD 后端 | 前端已自举 |
| `keelc test` | 同 `build` 管线 + Stage-1 测试入口合成 | 宿主进程运行与 doctest 提取位于 C++ 工具层 | 前端已自举 |
| `keelc fmt` & LSP 格式化 | `stage1/fmt.keel`、`fmt_layout.keel`、`fmt_rules.keel` | 文件遍历、`--check`/`--stdin` 原子落盘 | 100% 自举 |
| LSP 语义分析 | `stage1_analyze_snapshot` | `src/driver/lsp.hpp` JSON-RPC 2.0 帧收发 | 分析核心已自举 |
| `keelc lint` / `doc` | 消费 Stage-1 语义快照 | C++ 渲染器 | 生产构建仅使用 Stage-1 分析 |
| **编译器引导冷启动** | **`bootstrap/stage1_seed.kir` + `boot_from_kir.c`** | **`-DKEEL_BOOTSTRAP_FROM_SEED=ON` 跳过 `keelc-bootstrap`** | **`v0.1.0` 已实装** |

#### 4.2 待解耦与清退的 C++ 依赖清单

静态审计命令：

```bash
grep -rn '#include "keel/\(frontend\|sema\|ir\)/' src include
grep -rn 'Lexer\|Parser\|AstContext\|Checker\|Lowerer\|IrModule' src/build src/driver src/codegen
grep -rn 'keel_frontend\|keel_sema\|keel_ir' CMakeLists.txt
```

1. **`keel_frontend`（`src/frontend/lexer.cpp`, `parser.cpp`, `formatter.cpp`）**
   - `keel_build` 使用独立的清单解析、构建脚本求值和 import 扫描代码，公开链接 `keel_common`。
   - `KEEL_LEGACY_STAGE0=ON` 定义 `keel_driver`，保留旧编译与格式化路径。各引导模式下的公开编译器均通过 `keel_host_driver` 使用 Stage-1。

2. **`keel_sema` 与 `keel_comptime`（`src/sema/checker.cpp`, `bmeta.cpp`, `src/comptime/eval.cpp`）**
   - 生产构建中的 lint、doc 和 LSP 使用 Stage-1 语义快照。通用 JSON 解析由 `keel/common/json.hpp` 提供。
   - 后端反序列化 KIR 时仍构造 `sema::TypePool`，随 Phase 3 纯 Keel `.ll` 发射器落地一并退役。

3. **`keel_ir` 与重型 `keel_codegen`（`src/ir/*.cpp`, `src/codegen/llvm_backend.cpp`, `llvm_stackless.cpp`）**
   - `keel_ir` 中的 `src/ir/lower.cpp` 用于 Stage-0 降级。生产后端链接独立的 `keel_ir_analysis`，将文本 KIR 反序列化为 C++ `ir::IrModule`，再用 `IRBuilder` 生成 LLVM IR。归档前需迁移共享分析代码和类型头文件的使用方。
   - 在 `stage1/` 升级为纯 Keel 内存态 Typed KIR 并新增 `stage1/emit_llvm.keel` 直接向内存缓冲发射 LLVM 23 `.ll` 后，`src/ir/`、`llvm_backend.cpp` 与 `llvm_stackless.cpp` 将整体替换为 ~200 行的 `src/shim/llvm_lld_shim.cpp`。

### 5. 分阶段去 C++ 路线图与删除门禁（P0–P4）

- **Phase 0（`v0.1.0` 已完成）—— 冻结内核基线与无 Stage-0 引导闭环**
  - [x] 基于 `f210864` 切出 `release/v0.1.0`，对齐全仓 `0.1.0` 版本标识与发行脚本。
  - [x] 落地 `bootstrap/boot_from_kir.c`、`-DKEEL_BOOTSTRAP_FROM_SEED=ON`、`scripts/extract_bootstrap_seed.sh` 与 `scripts/update_bootstrap_seed.sh`。
  - [x] 提取并通过洁净室盲测固化 `bootstrap/stage1_seed.kir`（SHA-256: `05587919...8f5875c`）。
- **Phase 1（`v0.2.0` 已完成）—— 公开编译器完成 Stage-0 C++ 前端、语义检查与降级管线的链接解耦**
  - [x] `keel_build` 使用独立的构建解析器，`keel_build` 和 `keel_ir_analysis` 均公开链接 `keel_common`。`keel_host_driver` 通过 Stage-1 获取语义、诊断及格式化结果。
  - [x] 默认设置 `KEEL_BOOTSTRAP_FROM_SEED=ON` 和 `KEEL_LEGACY_STAGE0=OFF`。三种引导模式均从链接 `keel_host_driver` 的 `keelc-seed-boot` 提取后端链接响应文件。`keelc_stage2_no_stage0` 审计响应文件和公开 `keelc` 的已定义符号。
  - [x] 通过 `KEEL_LEGACY_STAGE0=ON` 保留 C++ 前端、语义检查、编译期求值和 IR 降级管线，供源码刷种及对照测试使用。
- **Phase 2（目标 `v0.3.0`）—— 升级 `stage1/` 纯 Keel 内存态 Typed KIR 中枢并下沉 CLI/工具链**
  - [ ] 在 `stage1/` 中完善内存态 Typed KIR 数据结构与分析 Pass（模态孤岛校验、清理链展开、CGU 哈希切分），并将 `lint` / `doc` / LSP 协议壳层迁入纯 Keel。
- **Phase 3（目标 `v0.4.0`）—— 纯 Keel 内存缓冲直出 `.ll` + 200 行 `llvm_lld_shim.cpp` 替换 `llvm_backend.cpp`**
  - [ ] 新增 `stage1/emit_llvm.keel`，从内存态 Typed KIR 直接拼装目标无关/目标精确的 LLVM 23 `.ll` 内存缓冲。
  - [ ] 新增单文件 `src/shim/llvm_lld_shim.cpp`（`MemoryBuffer` $\rightarrow$ `PassBuilder` / `CoroSplit` $\rightarrow$ 内嵌 `lld`），引导种子切换为 `bootstrap/stage1_seed.ll`（按第 2 节规范发布 **`v0.4.0`**），彻底删除 `llvm_backend.cpp`、`llvm_stackless.cpp` 与 C++ `IrModule`。
- **Phase 4（`v0.5.0` $\rightarrow$ `v1.0`）—— 运行时 C 代码瘦身与单目标 LLVM 裁剪打包**
  - [ ] 将 HTTP/SQL/TLS 高层逻辑收敛至纯 Keel `std.*`，`src/runtime/*.c` 仅保留纤程/OS 系统调用微内核；各平台发行包按宿主架构裁剪静态 LLVM Target，大幅压缩 `keelc` 发行体积。

#### 5.1 `KEEL_LEGACY_STAGE0=ON` 专属 CTest

| CTest | Stage-0 用途 |
| :--- | :--- |
| `keelc_frontend_tests` | C++ 词法、语法与前端，以及跨编译器对照 |
| `keelc_pipeline_tests` | C++ 编译器内部管线 |
| `keelc_tool_dispatch_stage0_tests` | Stage-0 内建帮助命令的分派 |
| `keelc_bmeta_stage0_comparison` | Stage-0 与 Stage-1 的元数据字节对照 |
| `keelc_tooling_ffi_stage0_tests` | C++ CLI 与语义查询会话 |
| `keelc_cgu_codegen_stage0_tests` | C++ 前端生成的模态和清理路径 LLVM IR |
| `keelc_llvm_perf_stage0_tests` | C++ 源码管线生成的 LLVM IR 和可执行产物 |

默认构建运行自举编译器的工具与 FFI 测试、元数据稳定性测试，以及直接使用 KIR 的后端测试。
启用 `KEEL_LEGACY_STAGE0=ON` 时，WASIp2 标准库测试也运行 Stage-0 子用例。
启用传统**源码引导**时，受支持的其他 Node/WASM 端到端测试也会调用 `keelc-bootstrap`。
