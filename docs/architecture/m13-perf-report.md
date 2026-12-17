# M13 自举、并行与编译性能验收

测量版本为 M12 `5b0fe7f0f`、M13 `9a2730f99`。接口与约束详见[作用域并行](scoped-parallelism-review.md)。

## 测试口径

macOS 27.0.1 arm64，12 个逻辑 CPU，Kova 使用两版 Release 自举 Stage‑3。Rust 使用 Cargo 和 rustc 1.96.1。Debug 指 Kova 目标 `--opt=0` 和 Cargo dev，Release 指各自的 `--release`，包括链接。工具链默认调试信息、优化、运行时和分包策略存在差异。项目不引入第三方依赖，也不代表宏密集的 Rust 项目。结果只比较开发者等待编译的时间。

- A 工程包含 4 个库，每库 50 个普通函数。C 工程包含 12 个库，每库 32 种具体类型实现同一库内的 trait，共 384 种实例。两者均有入口程序。
- 首编使用新的项目目录和编译缓存，保留操作系统的文件缓存。随后原样构建，再改最后一个库中私有函数的常数。每次启动独立进程，计时结束后运行程序，核对输出确实改变。
- 预热一轮，正式测量十轮，轮换工具链顺序。表中为每组中位数，单位 ms。另跑五轮带分阶段计时的对照。测试在共享工作站进行，后台任务会影响单轮数据。

| 工程 | 构建 | M12 | M13 | Rust |
|---|---|---:|---:|---:|
| A.debug | 首编 | 302.59 | 304.23 | 211.25 |
| A.debug | 无修改 | 28.16 | 30.34 | 17.70 |
| A.debug | 私有修改 | 231.03 | 232.89 | 138.13 |
| A.release | 首编 | 325.33 | 328.63 | 206.00 |
| A.release | 无修改 | 27.68 | 27.66 | 17.35 |
| A.release | 私有修改 | 238.59 | 236.90 | 138.34 |
| C.debug | 首编 | 783.13 | 788.22 | 291.21 |
| C.debug | 无修改 | 29.97 | 27.86 | 20.00 |
| C.debug | 私有修改 | 637.19 | 640.61 | 150.58 |
| C.release | 首编 | 910.38 | 907.48 | 402.65 |
| C.release | 无修改 | 28.05 | 27.57 | 18.36 |
| C.release | 私有修改 | 731.75 | 744.12 | 238.38 |

首编的中位数变化在 −0.3% 到 +1.0% 之间。C Release 修改后主测慢 1.7%，12 轮独立复测 M12 为 732.75 ms，M13 为 732.73 ms。A Debug 无修改主测慢 2.18 ms，12 轮复测从 31.92 ms 到 32.44 ms，仍高 0.52 ms。没有观察到跨场景的大幅退化，也没有证据表明 M13 整体提速。小差值受调度和采样粒度影响，不能承诺零退化。

## 泛型 Release 差距

首编 M13 用时为 Cargo 的 2.25 倍，修改后为 3.12 倍。语法是否方便书写，与编译器每次要重做多少工作是两个问题。在这组无外部依赖的样例里，编译器实现和项目拆分已能解释相当一部分差距。不能据此断言哪种语言天生编译更快。

**首编的并行覆盖。** 主测中 M13 首编消耗 1826 ms CPU，Cargo 消耗 1954 ms。分别除以墙钟时间，得到约 2.0 和 4.9 个核心的平均工作量。这个比值来自进程树 CPU，不能当作峰值线程数。下面是另跑的 5 轮对照，每列单位 ms。

| 配置 | 首编 | 私有修改 |
|---|---:|---:|
| M13 默认 | 898.17 | 727.87 |
| M13 单 CGU worker | 1807.98 | 729.40 |
| Cargo 默认 | 372.33 | 238.45 |
| Cargo -j8 | 430.62 | 238.71 |
| Cargo -j1 | 1644.28 | 236.52 |
| Rust 单 crate 12 个模块 | 356.32 | 354.55 |

Kova 的 CGU 并行已把这个样例的首编用时约减半。Cargo 可以同时推进 12 个互不依赖的库，限制到一个 job 后首编显著放慢。但单 crate 也能很快完成首编，且总 CPU 降到约 983 ms。合并编译单元改变了跨模块优化和重复工作。两个单 worker 选项控制的层次不同，不能把全部差距归因于线程数。可参阅 [Cargo 计时说明](https://doc.rust-lang.org/cargo/reference/timings.html)。

**私有修改的失效范围。** 5 次 Cargo 记录都只重建 pkg11 和 app，其余 11 个库复用。Cargo 的 [Release 默认配置](https://doc.rust-lang.org/cargo/reference/profiles.html#release) 关闭 rustc 函数级增量编译，仍可按 crate 复用。Kova 每次命中 7/8 个 CGU，主测 CPU 时间仍达 700 ms，而 Rust 约 285 ms。单 worker 对该路径几乎没有影响。

在 `compiler/kova_s1_codegen.kova`，`stage1_compile_pir_in` 进入前端后才走到目标生成。打开 `KOVA_PIR_TIMINGS=1` 获得如下阶段中位数。它们不是完整的墙钟分解，另有启动、清理及最终发布等耗时。

| 阶段 | 首编 ms | 私有修改 ms |
|---|---:|---:|
| 查找与准备 | 30.0 | 13.0 |
| 前端，包含 PIR 捕获与验证 | 187.2 | 185.2 |
| 其中 capture，不能重复加总 | 112.2 | 111.7 |
| 后端投影 | 17.9 | 17.9 |
| 读取旧 PIR 并计算失效 | 0.2 | 90.1 |
| 函数体缓存键 | 3.0 | 3.0 |
| LLVM 兼容形式 | 4.2 | 4.2 |
| 目标生成与链接 | 539.4 | 299.3 |
| 编码并暂存新 PIR | 74.2 | 72.6 |

下一步优先测三处。

1. 把 `kpir_previous_readers` 需要的声明读取关系独立存储，验证版本和摘要后直接定位受影响的 pod。对比 90.1 ms 的整份读取成本，损坏或缺失时仍做完整验证。
2. 在 `kpir_stage_readers` 只编码变更分片。所有分片就绪再发布清单。保留失败重试、跨包契约变化、撤销注解、诊断位置变化和无缓存结果一致性的测试。
3. 给独立包划分可并发的前端工作，在只读声明快照上检查函数体。先测依赖图和调度等待，再决定粒度。保持诊断顺序和可重现链接。不根据源文本未变直接跳过借用、泛型实例或回调能力检查。

## 可复现验收

使用同一主机构建的 Release 编译器。先留存 M12 的 Stage‑3 为 `build/kova-m12`，M13 自举完成后使用 `build/kova-stage3`。各目录必须是新的。脚本记录平台、工具版本、文件摘要、逐轮数据与中位数。

```sh
python3 scripts/bench_m13_compare.py build/m13/run --rounds 10 --versions m12,m13,rust
python3 scripts/bench_m13_compare.py build/m13/trace-run --cases C --profiles release --trace --versions m13,m13j1,rust,mod,rust1,rust8 --rounds 5
python3 scripts/bench_m13_compare.py build/m13/repeat-c --cases C --profiles release --versions m13,m12 --rounds 12
python3 scripts/bench_m13_compare.py build/m13/repeat-a --cases A --profiles debug --versions m13,m12 --rounds 12
```

- `bash scripts/verify_bootstrap.sh build` 通过。Stage‑2 和 Stage‑3 的 KIR、对象归档与可执行文件逐字节一致，二进制 SHA‑256 为 `7817d79e93598a76d49a48c2b1773d44c61fc78af2204788b218569fed4c780b`。Stage‑0 依赖审计、可移植 seed 源码检查、热缓存命中和恢复通过。首次过渡使用旧 SDK 构建识别新增注解的编译器，直接拿旧 prebuilt 解析新标准库会报 E0800。
- 变更涉及的 CLI 测试加线程能力、借用、效果和缓存回归共 311 项、90 个子用例通过。另跑 46 项原生测试，覆盖结果槽、取消和部分启动、PIR 往返及作用域许可。1、2、4、8 worker 独立冷编的 C Release 可执行文件相同。
- `scripts/verify_closure_ownership.sh` 两组分别通过 248 项和 15 项，包含运行时与原生编译路径。各套件有重叠，也在不同构建阶段执行，不合计为独立用例数。
- 外部 keel-ui 工程的 `scripts/verify_ui_inbox.py` 通过。两个优化级别均核对终端输出和拥有资源的任务清理顺序，lint 有 27 条警告。该验证范围不涵盖所有平台和所有 UI 场景。
