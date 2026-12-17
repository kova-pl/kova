# M14 编译与运行性能验收

测量版本为 M13 基线 `7817d79e93598a76d49a48c2b1773d44c61fc78af2204788b218569fed4c780b`（`build-baseline/kova-m13`）与 M14 `feat/m14-compile-perf` HEAD `99d6480ed`（`build/kova-stage3`，自举 Stage‑3 SHA‑256 为 `6f7b042506b5908eba7ceb96f8848d5c927d2cc45edf07b229d270e2c61086d0`）。

M14 合入的主要优化轨道：

- **Track A（`1133a3e07`）**：新增紧凑 KPRI 读索引 sidecar，避免增量构建全量读取旧 PIR。
- **Track B（`c8ddc712c`）**：CGU worker 上限扩至 16、无冲突分片命名、并行发布/查找与快速分区。
- **Track C（`3d522ad26`）**：缓存运行时 ABI 查询，并行化 PIR 校验/哈希/独占检查，优化 capture 与 projection。
- **Track D（`86c618bad`）**：Debug 构建改用动态链接 `libkeel_rt.dylib` 并关闭 `-dead_strip`。
- **Track E（`a29e203de`、`971dfacd2`）**：为 `kova run` / `test` 新增基于 LLVM 23 ORC JITLink 的 `KEEL_JIT_RUN=1` 执行路径。

## 测试口径

macOS 27.0.1（Build 26A434）arm64，Apple M2 Max，12 个逻辑 CPU，栈上限 `ulimit -Ss 32768`。Kova 使用两版 Release 自举 Stage‑3；Rust 使用 Cargo 与 `rustc 1.96.1`（LLVM 22.1.2）。Debug 指 Kova `--opt=0` 与 Cargo dev，Release 指各自的 `--release`（含链接）。

- A 工程包含 4 个库、每库 50 个普通函数；C 工程包含 12 个库、每库 32 种具体类型实现同一库内的 trait（共 384 种实例），均带入口程序，无第三方依赖。
- 每轮预热 1 次后正式测量 10 轮（轮换工具链顺序），每组使用全新项目与缓存目录，依次测**首编**、**无修改**、**私有修改**（改最后一个库中私有函数的常数），并在计时外运行可执行文件校验输出。另跑 5 轮带 `--trace`（`KOVA_PIR_TIMINGS=1`）的分阶段对照，以及 5 轮 `kova run` 的 `KEEL_JIT_RUN=1` vs `0` 对照。
- 所有耗时为各轮中位数，单位 ms；`peak_MiB` 为 macOS 2 ms 采样进程树 RSS（可能重复计算共享页）。

## 主对比（10 轮中位数）

| 工程 | 构建 | M13 (ms) | M14 (ms) | Rust (ms) | M14 vs M13 | M14 vs Rust |
|---|---|---:|---:|---:|---:|---:|
| A.debug | 首编 | 400.52 | 345.06 | 374.27 | -13.8% | 0.92× |
| A.debug | 无修改 | 37.69 | 34.77 | 29.54 | -7.7% | 1.18× |
| A.debug | 私有修改 | 299.20 | 251.98 | 269.31 | -15.8% | 0.94× |
| A.release | 首编 | 421.89 | 412.98 | 334.62 | -2.1% | 1.23× |
| A.release | 无修改 | 35.27 | 38.64 | 33.05 | +9.6% | 1.17× |
| A.release | 私有修改 | 299.12 | 284.12 | 211.70 | -5.0% | 1.34× |
| C.debug | 首编 | 1154.46 | 807.55 | 595.48 | -30.0% | 1.36× |
| C.debug | 无修改 | 36.91 | 33.98 | 33.64 | -7.9% | 1.01× |
| C.debug | 私有修改 | 887.42 | 506.52 | 252.06 | -42.9% | 2.01× |
| C.release | 首编 | 1298.94 | 1157.73 | 713.07 | -10.9% | 1.62× |
| C.release | 无修改 | 36.76 | 37.30 | 33.28 | +1.5% | 1.12× |
| C.release | 私有修改 | 1010.37 | 592.02 | 362.06 | -41.4% | 1.64× |

主对比主要变化：

- **C 工程大幅提速**：`C.debug` 首编下降 30.0%（1154.46 → 807.55 ms），私有修改下降 42.9%（887.42 → 506.52 ms）；`C.release` 首编下降 10.9%（1298.94 → 1157.73 ms），私有修改下降 41.4%（1010.37 → 592.02 ms）。
- **A.debug 超越 Cargo**：`A.debug` 首编（345.06 ms vs 374.27 ms）与私有修改（251.98 ms vs 269.31 ms）均快于同配置 Cargo；Track D 动态链接也使 `A.debug` 产物从 228,160 B 降至 65,296 B（-71.4%），`C.debug` 从 394,704 B 降至 335,040 B（-15.1%）。
- **无修改构建基本持平**：M14 在 33.98–38.64 ms 区间，略慢于 Cargo（29.54–33.64 ms）约 1–5 ms。

## 并行扩展与分阶段剖析（5 轮 `--trace` 中位数）

### C.release 多配置对照

| 配置 | 首编 (ms) | 首编 CPU (ms) | 无修改 (ms) | 私有修改 (ms) | 私有修改 CPU (ms) | 峰值 RSS (首编 MiB) |
|---|---:|---:|---:|---:|---:|---:|
| M13 基线 | 1333.51 | 2277.30 | 42.12 | 1021.94 | 924.08 | 452.41 |
| M14 默认（16 CGU） | 1225.98 | 2380.40 | 41.23 | 623.62 | 559.70 | 682.64 |
| M14 单 CGU（`m13j1`） | 2856.97 | 2344.43 | 41.42 | 628.93 | 566.88 | 185.39 |
| Rust Cargo 默认 | 734.33 | 2139.51 | 35.78 | 421.20 | 386.04 | 1168.39 |
| Rust 单 crate 12 模块（`mod`） | 689.79 | 1326.62 | 34.95 | 730.45 | 1340.46 | 204.92 |

`M14 默认` 相比 `M14 单 CGU` 将 `C.release` 首编从 2856.97 ms 压至 1225.98 ms（2.33× 加速），同时私有修改因为只重编单个受影响分片，单/多 CGU 耗时接近（628.93 ms vs 623.62 ms）。

### Kova PIR 内部阶段分解（`KOVA_PIR_TIMINGS=1`，单位 ms）

下表为 `stage1_compile_pir_in` 内部阶段中位数（`capture` 嵌套在 `frontend` 内，不重复加总；`total_us` 不含进程启动等驱动外部开销）。

#### C.release（5 轮中位数）

| 阶段 | M13 首编 | M14 首编 | 变化 | M13 私有修改 | M14 私有修改 | 变化 |
|---|---:|---:|---:|---:|---:|---:|
| `lookup` | 36.24 | 39.45 | +8.9% | 23.07 | 18.00 | -22.0% |
| `frontend`（含 `capture`） | 266.06 | 177.55 | -33.3% | 255.26 | 197.21 | -22.7% |
| 其中 `capture` | 168.86 | 75.83 | -55.1% | 162.41 | 73.14 | -55.0% |
| `projection` | 23.84 | 17.89 | -25.0% | 28.78 | 18.38 | -36.1% |
| `readers`（旧 PIR / KPRI） | 0.29 | 0.39 | — | 122.42 | 3.13 | -97.4% |
| `body_keys` | 4.84 | 3.20 | -33.9% | 3.14 | 3.17 | +1.0% |
| `compatibility` | 7.17 | 5.86 | -18.3% | 6.04 | 5.19 | -14.1% |
| `target`（代码生成与链接） | 850.91 | 896.27 | +5.3% | 425.93 | 334.49 | -21.5% |
| `journal`（暂存与发布） | 96.67 | 3.74 | -96.1% | 122.10 | 3.04 | -97.5% |
| `timings.total_us` | 1279.55 | 1164.57 | -9.0% | 964.35 | 574.61 | -40.4% |

#### A.debug 与 C.debug（5 轮中位数）

| 阶段 | A.debug 首编 (M13→M14) | A.debug 私有 (M13→M14) | C.debug 首编 (M13→M14) | C.debug 私有 (M13→M14) |
|---|---:|---:|---:|---:|
| `lookup` | — → 36.96 | — → 15.94 | 38.85 → 35.36 | 23.19 → 20.95 |
| `frontend` | — → 36.28 | — → 32.35 | 275.71 → 182.13 | 275.86 → 169.42 |
| 其中 `capture` | — → 13.43 | — → 8.85 | 156.15 → 68.76 | 163.59 → 65.91 |
| `projection` | — → 3.08 | — → 2.12 | 18.49 → 13.92 | 19.70 → 14.40 |
| `readers` | — → 0.34 | — → 0.25 | 0.29 → 0.30 | 111.46 → 1.63 |
| `journal` | — → 0.22 | — → 0.22 | 88.92 → 2.41 | 86.48 → 3.15 |
| `target` | — → 224.45 | — → 188.28 | 621.20 → 489.49 | 298.36 → 203.35 |
| `timings.total_us` | — → 302.90 | — → 250.88 | 1058.76 → 761.94 | 863.30 → 452.60 |

（注：`trace-debug` 中未对 `A.debug.m13` 与 `A.debug.m12` 做逐阶段并列抽取；`C.debug` 完整覆盖 M13 与 M14。）

阶段数据说明：

1. **Track A + Track C 精准消除了增量读取与写盘瓶颈**：`C.release` 私有修改的 `readers` 从 122.42 ms 降至 3.13 ms（-97.4%），`journal` 从 122.10 ms 降至 3.04 ms（-97.5%）；`capture` 从 162.41 ms 降至 73.14 ms（-55.0%）。
2. **Track D 明显压低 Debug `target`**：`C.debug` 首编 `target` 从 621.20 ms 降至 489.49 ms（-21.2%），私有修改 `target` 从 298.36 ms 降至 203.35 ms（-31.8%）。

## ORC JITLink `run` 实测（5 轮中位数）

在全新临时缓存目录、启用 `KEEL_BACKEND_RSP=build/keel_backend_libs.rsp` 的条件下，预热 1 轮后对 `build/kova-stage3 run` 交替测量 5 轮 `KEEL_JIT_RUN=1`（ORC JITLink）与 `KEEL_JIT_RUN=0`（AOT 链接后执行），全部输出校验通过。

| 用例 | `KEEL_JIT_RUN=1` 各轮 (ms) | `KEEL_JIT_RUN=1` 中位数 | `KEEL_JIT_RUN=0` 各轮 (ms) | `KEEL_JIT_RUN=0` 中位数 | 差异 |
|---|---|---:|---|---:|---:|
| `examples/hello.kova` | 554.00, 534.78, 558.79, 527.19, 571.53 | 554.00 | 496.49, 477.58, 492.27, 463.66, 506.18 | 492.27 | +61.73 ms（+12.5%） |
| `A.debug`（`--opt=0`） | 533.92, 548.90, 535.96, 563.39, 561.51 | 548.90 | 513.90, 595.54, 528.88, 508.04, 517.76 | 517.76 | +31.14 ms（+6.0%） |
| `C.debug`（`--opt=0`） | 906.13, 934.70, 875.40, 982.88, 883.84 | 906.13 | 905.19, 851.63, 914.65, 832.05, 906.83 | 905.19 | +0.94 ms（+0.1%） |

实测表明，在单次冷启动 `kova run` 场景下，ORC JITLink 目前在 `hello`（+12.5%）与 `A.debug`（+6.0%）上仍慢于 AOT 路径，仅在规模更大的 `C.debug`（384 个 trait 实例）上打平（906.13 ms vs 905.19 ms）。其原因在于单次进程内 JIT 会话与 `libkeel_rt.dylib` 符号解析/重定位的固定开销大于小工程 `ld64` 链接单个动态库可执行文件的成本；因此当前默认路径下小工程 AOT `run` 仍具优势，ORC JITLink 需配合更轻量的运行时符号绑定或跨测试/多入口复用才能在冷启动 `run` 中体现正收益。

## 后续瓶颈与优先方向

1. **全工程 Frontend 重复降级（私有修改）**：在 `C.release` 私有修改中，`frontend` 仍耗时 197.21 ms（占 `total_us` 574.61 ms 的 34.3%，其中 `sub_cap_lower_source` 42.12 ms、`sub_lower_visit` 32.20 ms、`sub_cap_verify_lowered` 11.54 ms），`C.debug` 私有修改也需 169.42 ms。仅修改末尾包私有函数时，未受影响包的 frontend lowering 与校验仍有较大跳过或包级增量复用空间。
2. **`target` 阶段绝对耗时**：`C.release` 首编 `target` 仍达 896.27 ms（占 `total_us` 77.0%），使整体首编（1157.73 ms）仍为 Cargo（713.07 ms）的 1.62×；`C.debug` 首编 `target` 仍占 489.49 ms（64.2%）。需要继续剖析 LLVM IR 生成、优化通道与链接器开销。
3. **进程启动与 `noop` 固定开销**：`noop` 场景 `timings.total_us` 仅 5.27–6.15 ms，但端到端墙钟时间达 33.98–38.64 ms，约 28–32 ms 耗在进程启动、参数/工程发现与驱动初始化上。
4. **ORC JITLink 冷启动开销**：缩小单次 `kova run` 下 JIT 会话初始化与动态符号绑定成本，避免小中型工程出现负收益。

## 可复现命令

```sh
ulimit -Ss 32768
export KEEL_BACKEND_RSP=/Users/jihuayu/code/keel-wt-m14-perf/build/keel_backend_libs.rsp

python3 scripts/bench_m13_compare.py build/m14-bench/run --m12 build-baseline/kova-m13 --m13 build/kova-stage3 --rounds 10 --versions m12,m13,rust
python3 scripts/bench_m13_compare.py build/m14-bench/trace --m12 build-baseline/kova-m13 --m13 build/kova-stage3 --cases C --profiles release --trace --versions m12,m13,m13j1,rust,mod --rounds 5
python3 scripts/bench_m13_compare.py build/m14-bench/trace-debug --m12 build-baseline/kova-m13 --m13 build/kova-stage3 --cases A,C --profiles debug --trace --versions m12,m13,rust --rounds 5
```
