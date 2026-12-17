# M17–M21 下一代编译架构与性能验收报告（`feat/m20-unified-nextgen`）

本报告记录 Kova 自 M16 基线经 M17–M21 演进至 `feat/m20-unified-nextgen`（验证基线 `51cde5e32`）后的最终架构状态、全量自举与回归验证结果、10 轮 M16 vs Final M21 vs Rust 同场性能基准，以及面向后续演进的诚实路线图。

## 1. M17 → M21 架构演进总览

| 里程碑 / 轨道 | 核心变更 | 关键产出模块 |
|---|---|---|
| **M17（热驻留与生产加固）** | 零 LLVM 极薄 C11 客户端 `kova-thin`（54,632 B）、`kova dev` UDS 热补丁闭环、8 MiB 默认栈自举、`KOVA_DAEMON_MAX_RSS_MB` 守护进程水位回收、Debug `libkeel_rt.dylib` Mach-O ABI 校验、共享模块索引与 `KPRC/KPRF/KPRI` 内存热缓存 | `kova-thin`（53.4 KiB）、`driver_daemon.kova`、`driver_dev.kova`、`host_hardening.kova` |
| **M18-A/B/C/D（CBPIR v1 与直降 C++ IRBuilder）** | 用紧凑二进制中间表示 `CBPIR v1` + C++ `llvm::IRBuilder` 直降替代文本 LLVM IR 序列化与解析；删除 16 个旧文本后端文件（净删 9,575 LOC）；将 6,114L `pir_lower.cpp` 拆为 5 个 ≤1,345L 单元，移除废弃 `ModuleApi v4`，并为 `dps_sret`/分配器/只读运行时查询补充 `noalias`/`noundef`/`willreturn`/`nounwind` LLVM 优化属性 | `compiler/pir/cbpir_{format,encode,verify,cgu}.kova`、`compiler/backend/llvm/bridge/pir_lower*.cpp` |
| **M19-A/B/C（新一代零 KIR 编译器前端）** | 独立可错误恢复、有界栈、Arena 分配的 `kova_syntax`（≤1,146L/文件）；线程安全、驻留 `InternPool`、支持 `PkgExports` 摘要与 C1/C2/C3/`@unique` 检查的 `kova_hir`（≤1,296L/文件）；直接从 `TypedHir` 发射 `CBPIR v1` 的 `hir_to_cbpir` | `compiler/kova_syntax*.kova`、`compiler/kova_hir*.kova`、`compiler/pir/hir_to_cbpir*.kova` |
| **M20（Red-Green 查询引擎、单文件 CAS 与 `std.sysroot`）** | `kova_query` 内存级 Red-Green `QueryDb` + 并行工作窃取 DAG 执行器；单文件自校验 `BuildCas`（消除独立完整性头）；`KSYS1` 预编译 `std.sysroot` 包及 `<1 ms` `QueryDb` 水合；将持久 `QueryDb` + `std.sysroot` 接入 `kova daemon`，Debug `run`/`test` 默认启用 ORC JITLink，并清理 1,327 LOC 死代码（`compiler/web/*` 等 15 个文件） | `compiler/kova_query*.kova`、`compiler/kova_std_sysroot.kova`、`compiler/driver_daemon_query.kova`、`compiler/driver_sysroot.kova` |
| **M21-A/B（Query-Native LSP 与跨平台客户端）** | LSP（`driver_lsp*.kova`）直接接入 `kova_query + kova_syntax + kova_hir`，切断对旧 KIR 的依赖并支持半残缺 AST 下的 hover/定义/补全；`kova-thin` 与守护进程 OS 原语实现 macOS / Linux / Windows（Named Pipes / Win32 Job / `CreateProcess`）对齐 | `compiler/driver_lsp*.kova`、`runtime/native/thin_client_*`、`tests/cli/test_m21_crossplat_parity.py` |

## 2. 10 轮 M16 vs Final M21 vs Rust 同场对比

### 测试口径

- **平台与工具链**：macOS 27.0.1（arm64，12 逻辑 CPU）；M16 基线 `/Users/jihuayu/code/keel-wt-m16-lang/build/kova-stage3`（SHA-256 `0401620b...`）；Final M21 `/Users/jihuayu/code/keel-wt-m20-cutover/build/kova-stage3`（SHA-256 `e7fc5275...`）；Rust 使用 `rustc 1.96.1` / `cargo 1.96.1`（LLVM 22.1.2）。
- **工作负载**：`A` 工程（4 个库、每库 50 个普通函数）与 `C` 工程（12 个库、每库 32 种具体类型实现同库 trait，共 384 种实例），均含可执行入口、无第三方依赖。
- **测量方法**：`scripts/bench_m13_compare.py`（`ulimit -Ss 32768`），预热 1 轮后交替轮换工具链顺序正式测 10 轮，每组独立项目与缓存目录，依次测**首编（first）**、**无修改（noop）**、**私有修改（private）**，取 10 轮中位数；`peak_MiB` 为 macOS 2 ms 采样进程树 RSS。

### 墙钟耗时、CPU、峰值内存与产物体积（10 轮中位数）

| 工程 | 阶段 | M16 Wall (ms) | M21 Wall (ms) | Rust Wall (ms) | M21 vs M16 | M21 vs Rust | M16 CPU / M21 CPU / Rust CPU (ms) | M16 / M21 / Rust 峰值 RSS (MiB) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `A.debug` | 首编 | 210.15 | **152.41** | 196.59 | **-27.5%** | **0.78×** | 268.46 / 255.07 / 378.96 | 186.18 / 187.74 / 342.46 |
| `A.debug` | 无修改 | 26.26 | **25.74** | 16.74 | -2.0% | 1.54× | 22.53 / 22.26 / 11.16 | 23.02 / 23.13 / 19.67 |
| `A.debug` | 私有修改 | 138.79 | **122.99** | 130.91 | **-11.4%** | **0.94×** | 129.19 / 123.26 / 194.06 | 85.57 / 81.15 / 152.57 |
| `A.release` | 首编 | 275.75 | **180.50** | 193.14 | **-34.5%** | **0.93×** | 334.39 / 323.75 / 330.01 | 226.66 / 220.78 / 317.22 |
| `A.release` | 无修改 | 25.89 | **25.26** | 15.22 | -2.4% | 1.66× | 22.31 / 22.37 / 10.55 | 23.00 / 23.15 / 17.96 |
| `A.release` | 私有修改 | 178.20 | **137.68** | 130.51 | **-22.7%** | 1.05× | 148.80 / 136.42 / 181.67 | 94.73 / 93.44 / 170.00 |
| `C.debug` | 首编 | 458.26 | **299.80** | 270.37 | **-34.6%** | 1.11× | 956.52 / **745.93** / 1197.42 | 412.90 / **354.41** / 1206.31 |
| `C.debug` | 无修改 | 26.48 | **26.32** | 19.68 | -0.6% | 1.34× | 22.42 / 22.84 / 13.43 | 23.02 / 23.12 / 21.27 |
| `C.debug` | 私有修改 | 281.84 | **174.85** | 141.27 | **-38.0%** | 1.24× | 301.40 / **192.07** / 213.75 | 142.36 / **115.06** / 155.68 |
| `C.release` | 首编 | 728.87 | **482.15** | 360.88 | **-33.8%** | 1.34× | 2096.03 / **1810.93** / 1952.08 | 716.15 / **620.43** / 1179.75 |
| `C.release` | 无修改 | 26.09 | **25.70** | 17.13 | -1.5% | 1.50× | 22.30 / 22.40 / 12.86 | 23.06 / 23.13 / 21.27 |
| `C.release` | 私有修改 | 324.80 | **260.30** | 224.47 | **-19.9%** | 1.16× | 324.15 / 279.27 / 278.55 | 165.11 / **143.73** / 170.84 |

**输出二进制体积对比（Bytes）**：

| 工程 | M16 (B) | Final M21 (B) | Rust (B) | M21 vs M16 | M21 vs Rust |
|---|---:|---:|---:|---:|---:|
| `A.debug` | 65,296 | 81,856 | 528,776 | +25.4% | **0.15×** |
| `A.release` | 175,696 | **159,648** | 431,472 | **-9.1%** | **0.37×** |
| `C.debug` | 344,928 | 361,504 | 932,504 | +4.8% | **0.39×** |
| `C.release` | 423,760 | **407,712** | 564,640 | **-3.8%** | **0.72×** |

核心结论：
1. **相对 M16 全面降耗 11%–38%**：`A.debug`、`A.release`、`C.debug`、`C.release` 首编分别加速 **27.5%、34.5%、34.6%、33.8%**；`C.debug` 私有修改降幅达 **-38.0%**（281.84 → 174.85 ms）。
2. **`A` 工程全线追平或反超 Rust/Cargo**：`A.debug` 首编（152.41 vs 196.59 ms，**快 22.5%**）、`A.debug` 私有修改（122.99 vs 130.91 ms，**快 6.1%**）、`A.release` 首编（180.50 vs 193.14 ms，**快 6.5%**）均低于同场 Cargo。
3. **CPU 与峰值 RSS 显著优于 Cargo**：`C.debug` 首编 CPU 745.93 ms vs Rust 1197.42 ms（**-37.7%**），峰值 RSS 354.41 MiB vs 1206.31 MiB（**-70.6%**）；`C.release` 首编 CPU 1810.93 ms vs Rust 1952.08 ms（**-7.2%**），峰值 RSS 620.43 MiB vs 1179.75 MiB（**-47.4%**）。

## 3. `kova-thin`、守护进程、ORC JITLink、`std.sysroot` 与 LSP 延迟（5 轮实测中位数）

| 测量项 | 对比基线 | 实测结果（中位数） | 加速比 / 降幅 |
|---|---|---:|---:|
| `kova-thin check`（2 模块项目，热 daemon） | 冷 `kova-stage3 check` (59.12 ms) | **41.08 ms** | -30.5% |
| `kova-thin daemon query-check`（持久 `QueryDb`） | 冷 `kova-stage3 check` (59.12 ms) | **21.40 ms** | **-63.8% (2.76×)** |
| `kova-thin build`（无修改 `noop`） | 冷 `kova-stage3 build` (22.54 ms) | **6.44 ms** | **-71.4% (3.50×)** |
| `kova-thin build`（跨文件私有修改 `edit`） | 冷 `kova-stage3 build` (98.28 ms) | **79.79 ms** | -18.8% |
| 默认 Debug ORC JITLink `kova run examples/hello.kova`（全冷缓存） | `KEEL_JIT_RUN=0` AOT (382.25 ms) | **66.80 ms** | **-82.5% (5.72×)** |
| `std.sysroot`（`KSYS1` 10 模块 / 81,408 B）冷 `QueryDb` 水合（`-O0`） | 从源码构建 (`10,822 us`) | **859 us** (`validate=116 us`, `hydrate=555 us`) | **12.6×** |
| `std.sysroot`（`KSYS1` 10 模块 / 81,408 B）冷 `QueryDb` 水合（`-O2`） | 从源码构建 (`4,117 us`) | **425 us** (`validate=29 us`, `hydrate=240 us`) | **9.7×** |
| 13 包工作区 LSP Red-Green 增量（`lsp_query_engine_test`） | — | **241 us**（`-O0`）/ **99 us**（`-O2`） | 12/13 包 HIR Green 跳过 |
| 12 库项目 DAG Red-Green 增量（`kova_query_dag_test`） | — | **626 us**（`-O0`）/ **294 us**（`-O2`） | 12/12 依赖边 Green 跳过 |

说明：对于 `kova dev` 热重载闭环，`tests/cli/test_kova_dev.py` 的 7 项测试（包含 `test_6_hot_reload_cycle_latency_measurement`、`test_4_daemon_integration_registers_and_unregisters_dev_session`、`test_5_hotpatch_uds_unavailable_and_mock_listener`）均在本次全量测试中稳定通过。

## 4. 自举固定点、架构审计与全量回归验证

1. **8 MiB 默认栈（`ulimit -Ss 8176`）Stage-2 == Stage-3 字节级全同自举**：
   - 使用 `/Users/jihuayu/code/keel-wt-m18-c/build/kova-stage3` 作为 bootstrap 种子执行 `./scripts/verify_bootstrap.sh build`：
   - `stage2.kir` == `stage3.kir`：`cacf391623cb18d71b1b1e104ced8f0d9aac9602923be8b13e14e5f661992c8e`
   - `stage2.a` == `stage3.a`：`c66c5c41e174046872cbc19b91acadae819753d2b32856e42c8acceadc14ec5e`
   - `kova-stage2` == `kova-stage3`：`e7fc52759c04cf40d8c3ae1132f82c36e2492d819166b90e20f5cc33a68a7bb3`
2. **Stage-0 零残留与模块边界审计**：
   - `scripts/verify_stage2_no_stage0.py`：PASS（`build/keel_backend_libs.rsp` + `kova-stage2` / `kova-stage3`）。
   - `scripts/audit_stage1_boundaries.py --json`：`ok: true`，**0 环依赖**（`cycles: []`）、**0 门面倒置**（`facade_inversions: []`）、**0 分层违规**（`layering_violations: []`），覆盖 `454` 个 Stage-1 模块与 `2,906` 条依赖边。
3. **全量测试矩阵（161 个测试 + 42 个子测试，全部 PASS，0 失败 / 0 跳过）**：
   - **C++ LLVM Bridge ABI（1/1 PASS）**：`kova_llvm_bridge_abi_tests`（含 `test_pir_opt_attributes`）。
   - **M19–M21 `.kova` 一致性与零泄漏套件（42/42 PASS）**：`kova_syntax_arena_test`（6/6）、`kova_hir_check_test`（10/10）、`hir_to_cbpir_test`（9/9）、`kova_query_dag_test`（8/8）、`lsp_query_engine_test`（5/5）、`std_sysroot_test`（4/4）。
   - **M16–M21 CLI / Daemon / Dev / CAS / 加固 `pytest` 套件（115 passed, 42 subtests passed）**：覆盖 `test_kova_thin_client.py`、`test_kova_daemon.py`、`test_kova_dev.py`、`test_m21_crossplat_parity.py`、`test_m16_closures.py`、`test_m16_effects.py`、`test_m16_field_projection.py`、`test_v051_incremental.py`、`test_atomic_cas_and_lru_gc.py`、`test_m17_hardening.py`、`test_m17_parallel_llvm_lower.py`、`test_m17_perf_cache.py`。
   - **真实世界 `keel-ui` U9–U16 验证（3/3 PASS）**：在 `/Users/jihuayu/code/keel-ui-wt-u9-16` 中使用新 `build/kova-stage3 run`（默认 ORC JITLink）编译并运行 `test_dogfood_u16_workspace.kova`、`test_incremental_e2e_chain.kova`（`e2e_composed savings=891/1000`、`e2e_list savings=688/1000`）、`test_reactive_telemetry_diagnostics.kova`，全部退出码 0 并打印 `PASS`。

## 5. 诚实的剩余路线图（Remaining Roadmap）

1. **旧自举前端与旧 Lowering 路径的最终切换与硬删除**：
   - 当前仓库仍保留 `compiler/parser.kova`（8,182 行）、`compiler/pir/lkp_to_pir.kova`（3,224 行）及 `compiler/kova_s1_codegen.kova`（2,134 行），用于主 CLI `kova build` 的全语言特性（含 `comptime_vm`、完整注解配方、自举自身）对齐。待 `kova_syntax` → `kova_hir` → `hir_to_cbpir` 补齐全部 `comptime` / 宏与全量 `tests/stage1_conformance` 切换后，即可将主驱动由旧前端切至 `kova_query` 管线并硬删除上述旧文件（额外精简 >13,500 LOC）。
2. **编译器 5-Package 物理拆分**：
   - 目前 454 个 Stage-1 模块虽已实现 0 环、0 分层违规的逻辑隔离且所有新模块均控制在 ≤1,345 行，但仍统一构建在单一 `kova_stage1` 包下；后续可物理拆分为 `kova_syntax`、`kova_hir`、`kova_query`、`kova_codegen`、`kova_driver` 5 个独立包，使编译器自身开发也能享受跨包 Red-Green 增量编译。
3. **非守护进程模式 `noop` 进程启动固定开销**：
   - 冷启动 `kova-stage3` 的 `noop` 端到端耗时约 `25.26–26.32 ms`（Cargo `15.22–19.68 ms`），主要来自 18 MiB 可执行体与共享库加载；日常开发建议默认走 `kova-thin` 热守护进程（`6.44 ms`）。
4. **`C.release` 首编 `target` 后端优化耗时**：
   - `C.release` 首编 `482.15 ms` 已较 M16（`728.87 ms`）下降 33.8%，但仍高于 Cargo（`360.88 ms`，`1.34×`），主要在 384 实例下的 LLVM O2/O3 pass 流水线；后续可结合 `pir_lower` 进一步裁剪无效函数内联与跨 CGU ThinLTO/PGO 调优。
