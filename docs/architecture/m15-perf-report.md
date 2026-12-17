# M15 编译与运行性能验收

测量版本为 M14 基线（`build-baseline/kova-m14`）与 M15 `feat/m15-compile-perf` HEAD `0f40a7526`（`build/kova-stage3`，自举 Stage‑3 SHA‑256 为 `b390807219f9eecd00efe6f4cfacbcc3d19e029aa867bf44ed6461aee20ea86f`）。

M15 合入的主要优化轨道：

- **Track 1（`cd18808cf`、`c68119e18`、`0f40a7526`）**：Debug dylib `noop` 链接快路径与 ORC JITLink 预构建 dylib 复用，同时修复 in-place noop 检查保留输出并补充静态 CAS 恢复测试。
- **Track 2（`5ddaa0eb1`）**：包级增量前端与 PIR 复用（`KPRC`/`KPRF` 存储与 `splice` 局部修补）。
- **Track 3（`e9e51716b`）**：面向 trait 约束泛型的选择性 Debug 多态 witness lowering，降低 Debug 下单态化膨胀。

## 测试口径

macOS 27.0.1（arm64），12 个逻辑 CPU，栈上限 `ulimit -Ss 32768`，`KEEL_BACKEND_RSP=/Users/jihuayu/code/keel-wt-m15-perf/build/keel_backend_libs.rsp`。Kova 使用 Release 自举 Stage‑3（`build-baseline/kova-m14` 与 `build/kova-stage3`）；Rust 使用 Cargo 与 `rustc 1.96.1`。Debug 指 Kova `--opt=0` 与 Cargo dev，Release 指各自的 `--release`（含链接）。

- A 工程包含 4 个库、每库 50 个普通函数；C 工程包含 12 个库、每库 32 种具体类型实现同一库内的 trait（共 384 种实例），均带入口程序，无第三方依赖。
- 每轮预热 1 次后正式测量 10 轮（轮换工具链顺序），每组使用全新项目与缓存目录，依次测**首编**、**无修改**、**私有修改**（改最后一个库中私有函数的常数），并在计时外运行可执行文件校验输出。另跑 5 轮带 `--trace`（`KOVA_PIR_TIMINGS=1`）的分阶段对照，以及 5 轮**冷缓存**（每次运行独立临时 `KEEL_GLOBAL_CACHE_DIR` 与 `KEEL_LOCAL_CACHE_DIR`）`build/kova-stage3 run` 的 `KEEL_JIT_RUN=1` vs `0` 对照。
- 所有耗时为各轮中位数，单位 ms；`peak_MiB` 为 macOS 2 ms 采样进程树 RSS（可能重复计算共享页）。

## 主对比（10 轮同场实测中位数）

下表为 M14、M15 与 Rust 在同一次 10 轮轮换实验中的墙钟耗时中位数：

| 工程 | 构建 | M14 (ms) | M15 (ms) | Rust (ms) | M15 vs M14 | M15 vs Rust |
|---|---|---:|---:|---:|---:|---:|
| A.debug | 首编 | 252.94 | 209.69 | 207.07 | -17.1% | 1.01× |
| A.debug | 无修改 | 27.57 | 27.27 | 17.34 | -1.1% | 1.57× |
| A.debug | 私有修改 | 175.34 | 143.64 | 136.66 | -18.1% | 1.05× |
| A.release | 首编 | 292.87 | 271.25 | 200.62 | -7.4% | 1.35× |
| A.release | 无修改 | 24.97 | 27.06 | 17.03 | +8.4% | 1.59× |
| A.release | 私有修改 | 195.54 | 180.62 | 136.65 | -7.6% | 1.32× |
| C.debug | 首编 | 572.71 | 458.56 | 280.37 | -19.9% | 1.64× |
| C.debug | 无修改 | 27.27 | 27.47 | 17.73 | +0.7% | 1.55× |
| C.debug | 私有修改 | 355.14 | 287.95 | 144.83 | -18.9% | 1.99× |
| C.release | 首编 | 743.37 | 728.26 | 377.05 | -2.0% | 1.93× |
| C.release | 无修改 | 27.13 | 25.95 | 17.29 | -4.3% | 1.50× |
| C.release | 私有修改 | 407.71 | 331.56 | 233.17 | -18.7% | 1.42× |

### M13 → M14 → M15 跨里程碑演进（相对同场 Rust 倍率与耗时）

注：M13 与 M14 历史列引自 [`m14-perf-report.md`](file:///Users/jihuayu/code/keel-wt-m15-perf/docs/architecture/m14-perf-report.md)（当时测得基线绝对耗时较高，括号内为各自对同场 Rust 的倍率）；M14 复测与 M15 为本次同场 10 轮实测结果。

| 工程 | 构建 | M13 历史 (ms / vs Rust) | M14 历史 (ms / vs Rust) | M14 本次复测 (ms / vs Rust) | M15 本次实测 (ms / vs Rust) |
|---|---|---:|---:|---:|---:|
| A.debug | 首编 | 400.52 (1.07×) | 345.06 (0.92×) | 252.94 (1.22×) | 209.69 (1.01×) |
| A.debug | 私有修改 | 299.20 (1.11×) | 251.98 (0.94×) | 175.34 (1.28×) | 143.64 (1.05×) |
| A.release | 首编 | 421.89 (1.26×) | 412.98 (1.23×) | 292.87 (1.46×) | 271.25 (1.35×) |
| A.release | 私有修改 | 299.12 (1.41×) | 284.12 (1.34×) | 195.54 (1.43×) | 180.62 (1.32×) |
| C.debug | 首编 | 1154.46 (1.94×) | 807.55 (1.36×) | 572.71 (2.04×) | 458.56 (1.64×) |
| C.debug | 私有修改 | 887.42 (3.52×) | 506.52 (2.01×) | 355.14 (2.45×) | 287.95 (1.99×) |
| C.release | 首编 | 1298.94 (1.82×) | 1157.73 (1.62×) | 743.37 (1.97×) | 728.26 (1.93×) |
| C.release | 私有修改 | 1010.37 (2.79×) | 592.02 (1.64×) | 407.71 (1.75×) | 331.56 (1.42×) |

主对比主要变化：

- **Debug 工程全面提速 17%–20%**：`A.debug` 首编（252.94 → 209.69 ms，-17.1%）与私有修改（175.34 → 143.64 ms，-18.1%）基本追平同配置 Cargo（207.07 ms / 136.66 ms）；`C.debug` 首编下降 19.9%（572.71 → 458.56 ms），峰值 RSS 从 489.24 MiB 降至 386.12 MiB（-21.1%），私有修改下降 18.9%（355.14 → 287.95 ms）。产物大小方面，`A.debug` 维持 65,296 B（Cargo 528,776 B），`C.debug` 因多态 witness 表由 335,040 B 增至 344,928 B（+3.0%，仍显著小于 Cargo 的 932,504 B）。
- **C.release 私有修改显著加速**：从 407.71 ms 降至 331.56 ms（-18.7%），相对 Cargo 倍率从 1.75× 收窄至 1.42×；`C.release` 首编微降 2.0%（743.37 → 728.26 ms）。
- **无修改构建基本持平**：M15 在 25.95–27.47 ms 区间，与 M14（24.97–27.57 ms）处于同一水平，慢于 Cargo（17.03–17.73 ms）约 9–10 ms。

## 并行扩展与分阶段剖析（5 轮 `--trace` 中位数）

### C.release 多配置对照

| 配置 | 首编 (ms) | 首编 CPU (ms) | 无修改 (ms) | 私有修改 (ms) | 私有修改 CPU (ms) | 峰值 RSS (首编 MiB) |
|---|---:|---:|---:|---:|---:|---:|
| M14（`build-baseline/kova-m14`） | 799.15 | 2148.99 | 27.26 | 414.08 | 411.16 | 688.91 |
| M15（`build/kova-stage3`） | 763.16 | 2144.11 | 26.92 | 332.94 | 332.35 | 711.78 |
| Rust Cargo 默认 | 392.09 | 1988.69 | 17.30 | 232.22 | 281.91 | 1182.05 |
| Rust 单 crate 12 模块（`mod`） | 357.95 | 1024.80 | 14.65 | 364.55 | 1054.55 | 204.97 |

在 `C.release` 私有修改场景下，M15（332.94 ms）已低于 Rust 单 crate `mod` 布局（364.55 ms），且首编峰值 RSS（711.78 MiB）低于 Cargo 默认多 crate 构建（1182.05 MiB）。

### Kova PIR 与驱动内部阶段分解（`KOVA_PIR_TIMINGS=1`，单位 ms）

下表为 `stage1_compile_pir_in` 与驱动各阶段 5 轮中位数（`capture` 嵌套在 `frontend` 内，不重复加总；`drv.total_us` 不含进程启动等驱动外部开销）。

#### C.release（5 轮中位数）

| 阶段 | M14 首编 | M15 首编 | 变化 | M14 私有修改 | M15 私有修改 | 变化 |
|---|---:|---:|---:|---:|---:|---:|
| `pir.lookup` | 27.68 | 28.78 | +4.0% | 12.17 | 22.52 | +85.0% |
| `pir.frontend`（含 `capture`） | 125.92 | 149.19 | +18.5% | 127.06 | 55.85 | -56.0% |
| 其中 `pir.capture` | 50.73 | 75.04 | +47.9% | 50.40 | 46.47 | -7.8% |
| 其中 `sub_cap_lower_source` | 29.81 | 29.77 | -0.1% | 29.69 | 0.00 | -100.0% |
| 其中 `sub_store_kprc` + `kprf` | 0.00 | 17.02 | — | 0.00 | 0.00 | — |
| 其中 `sub_splice_*`（4 项合计） | 0.00 | 0.00 | — | 0.00 | 43.72 | — |
| `pir.projection` | 7.89 | 7.84 | -0.6% | 8.06 | 7.92 | -1.7% |
| `pir.readers` | 0.30 | 0.28 | — | 1.59 | 1.54 | -3.1% |
| `pir.target` | 568.21 | 521.69 | -8.2% | 218.10 | 198.32 | -9.1% |
| `drv.parse_collect_us` | 4.66 | 5.54 | +18.9% | 4.72 | 0.51 | -89.2% |
| `drv.sema_emit_kir_us` | 41.74 | 41.37 | -0.9% | 41.45 | 2.85 | -93.1% |
| `drv.llvm_lower_us` | 245.28 | 198.30 | -19.2% | 7.93 | 7.88 | -0.6% |
| `drv.llvm_codegen_us`（累计） | 2217.51 | 2176.47 | -1.9% | 96.58 | 94.91 | -1.7% |
| `drv.lld_link_us` | 114.01 | 76.39 | -33.0% | 85.18 | 66.80 | -21.6% |
| `drv.total_us` | 756.93 | 720.33 | -4.8% | 375.30 | 295.38 | -21.3% |

#### A.debug 与 C.debug（5 轮中位数）

| 阶段 | A.debug 首编 (M14→M15) | A.debug 私有 (M14→M15) | C.debug 首编 (M14→M15) | C.debug 私有 (M14→M15) |
|---|---:|---:|---:|---:|
| `pir.lookup` | 25.10 → 26.87 | 11.02 → 13.10 | 27.99 → 28.17 | 19.72 → 19.09 |
| `pir.frontend` | 18.58 → 26.58 | 18.56 → 13.86 | 136.24 → 116.87 | 136.85 → 117.73 |
| 其中 `pir.capture` | 6.68 → 13.24 | 6.68 → 9.57 | 52.89 → 59.13 | 52.45 → 59.73 |
| `pir.projection` | 1.29 → 1.35 | 1.29 → 1.38 | 7.72 → 4.86 | 7.97 → 4.95 |
| `pir.target` | 168.93 → 121.94 | 107.86 → 81.57 | 352.29 → 273.93 | 153.07 → 104.21 |
| `drv.sema_emit_kir_us` | 3.58 → 3.69 | 3.35 → 1.00 | 41.82 → 23.57 | 41.50 → 23.43 |
| `drv.llvm_lower_us` | 10.13 → 8.99 | 2.02 → 1.94 | 208.78 → 146.91 | 8.38 → 5.62 |
| `drv.lld_link_us` | 83.08 → 37.23 | 65.16 → 36.64 | 96.73 → 38.95 | 78.26 → 38.35 |
| `drv.total_us` | 216.26 → 175.91 | 141.12 → 112.02 | 536.14 → 431.50 | 322.94 → 254.95 |

阶段数据说明：

1. **Track 1 明显压低 Debug 链接开销**：`A.debug` 首编 `drv.lld_link_us` 从 83.08 ms 降至 37.23 ms（-55.2%），`C.debug` 首编从 96.73 ms 降至 38.95 ms（-59.7%），私有修改从 78.26 ms 降至 38.35 ms（-51.0%）。
2. **Track 2 在 `C.release` 与 `A.debug` 私有修改命中包级复用**：`C.release` 私有修改 `pir.frontend` 从 127.06 ms 降至 55.85 ms（-56.0%），其中 `drv.parse_collect_us`（4.72 → 0.51 ms）与 `drv.sema_emit_kir_us`（41.45 → 2.85 ms）几乎消除，全量 `sub_cap_lower_source`（29.69 → 0.00 ms）被 `sub_splice_forms/decode/patch/encode`（5.68 + 7.27 + 15.41 + 15.36 ms）替代；作为代价，首编需额外写入 `KPRC`/`KPRF`（17.02 ms）。`A.debug` 私有修改 `pir.frontend` 也从 18.56 ms 降至 13.86 ms（-25.3%）。
3. **Track 3 有效削减 trait 密集型 Debug lowering**：`C.debug` 首编 `drv.sema_emit_kir_us` 从 41.82 ms 降至 23.57 ms（-43.6%），`drv.llvm_lower_us` 从 208.78 ms 降至 146.91 ms（-29.6%），`pir.target` 从 352.29 ms 降至 273.93 ms（-22.2%）。

## 冷缓存 ORC JITLink `run` 实测（5 轮中位数）

在每次运行均使用全新临时 `KEEL_GLOBAL_CACHE_DIR` 与 `KEEL_LOCAL_CACHE_DIR`、启用 `KEEL_BACKEND_RSP=build/keel_backend_libs.rsp` 的条件下，预热 1 轮后对 `build/kova-stage3 run` 交替测量 5 轮 `KEEL_JIT_RUN=1`（ORC JITLink）与 `KEEL_JIT_RUN=0`（AOT 链接后执行），全部输出校验通过。

| 用例 | `KEEL_JIT_RUN=1` 各轮 (ms) | `KEEL_JIT_RUN=1` 中位数 | `KEEL_JIT_RUN=0` 各轮 (ms) | `KEEL_JIT_RUN=0` 中位数 | 差异 |
|---|---|---:|---|---:|---:|
| `examples/hello.kova` | 77.21, 85.44, 84.76, 77.15, 125.89 | 84.76 | 457.19, 404.88, 391.30, 384.12, 507.93 | 404.88 | -320.12 ms（-79.1%） |
| `A.debug`（`--opt=0`） | 154.02, 149.81, 148.58, 147.01, 151.32 | 149.81 | 462.16, 458.24, 547.67, 466.88, 552.66 | 466.88 | -317.07 ms（-67.9%） |
| `C.debug`（`--opt=0`） | 421.16, 559.57, 392.39, 411.50, 403.10 | 411.50 | 723.47, 893.87, 734.88, 718.30, 732.01 | 732.01 | -320.51 ms（-43.8%） |

与 M14（`hello` +12.5%、`A.debug` +6.0%、`C.debug` +0.1% 仍慢于或持平 AOT）相比，M15 通过预构建 dylib 复用消除了 ~320 ms 的重复链接/重定位开销，使冷缓存 `kova run` 下 `KEEL_JIT_RUN=1` 在三类用例上全部反超 AOT（快 1.8×–4.8×）。

## 诚实的剩余差距

1. **`C.release` 首编 `target` 阶段绝对耗时**：`C.release` 首编（728.26 ms）仍为 Cargo（377.05 ms）的 1.93×，其中 `pir.target` 占 521.69 ms（`drv.total_us` 720.33 ms 的 72.4%），`drv.llvm_codegen_us` 累计 CPU 达 2176.47 ms、`drv.llvm_lower_us` 达 198.30 ms，`drv.lld_link_us` 仍需 76.39 ms。
2. **`C.debug` 私有修改未命中 `splice` 跳过与 `C.debug` 对 Rust 倍率**：`C.debug` 私有修改中 `pir.frontend` 仍耗时 117.73 ms（`sub_cap_lower_source` 23.50 ms、`sub_splice_*` 为 0.00 ms），未像 `C.release` 与 `A.debug` 那样走通包级 `splice` 复用；同时 `C.debug` 首编（458.56 ms vs 280.37 ms，1.64×）与私有修改（287.95 ms vs 144.83 ms，1.99×）仍显著慢于 Cargo。
3. **`noop` 固定启动开销**：`noop` 场景 `drv.total_us` 仅 4.6–5.0 ms，但端到端墙钟时间达 25.95–27.47 ms（Cargo 17.03–17.73 ms），约 21–22 ms 耗在进程启动、动态库加载与驱动初始化上。
4. **Release 私有修改 `splice` 序列化与 `lookup` 开销**：`C.release` 私有修改中 `sub_splice_patch`（15.41 ms）+ `sub_splice_encode`（15.36 ms）+ `sub_splice_decode`（7.27 ms）仍占去前端大部分耗时，且 `pir.lookup` 从 M14 的 12.17 ms 升至 22.52 ms。

## 可复现命令

```sh
ulimit -Ss 32768
export KEEL_BACKEND_RSP=/Users/jihuayu/code/keel-wt-m15-perf/build/keel_backend_libs.rsp

python3 scripts/bench_m13_compare.py build/m15-bench/run --m12 build-baseline/kova-m14 --m13 build/kova-stage3 --rounds 10 --versions m12,m13,rust
python3 scripts/bench_m13_compare.py build/m15-bench/trace-rel --m12 build-baseline/kova-m14 --m13 build/kova-stage3 --cases C --profiles release --trace --versions m12,m13,rust,mod --rounds 5
python3 scripts/bench_m13_compare.py build/m15-bench/trace-dbg --m12 build-baseline/kova-m14 --m13 build/kova-stage3 --cases A,C --profiles debug --trace --versions m12,m13,rust --rounds 5
```
