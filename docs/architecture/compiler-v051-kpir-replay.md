# M10 跨进程 KPIR 恢复

## 使用范围

默认关闭。设置 `KOVA_KPIR_REPLAY=1` 可在现有 `stage1_pir_build_eligible` 路径试用。设置 `KOVA_KPIR_TRACE=1` 输出本次恢复结果。以下命令在同一目录中使用相同的输入、不同的输出，每次启动独立的编译器进程。

```sh
export KOVA_KPIR_REPLAY=1 KOVA_KPIR_TRACE=1
export KEEL_NOOP_FASTPATH=0 KEEL_FRONTEND_CACHE=0 KEEL_CGU_CACHE=1
export KEEL_GLOBAL_CACHE_DIR="$(mktemp -d)"
export KOVA_CACHE_GC_INTERVAL_SECONDS=disabled
build/kova build main.kova --opt=0 -o first
build/kova build main.kova --opt=0 -o second
KEEL_NO_CACHE=1 build/kova build main.kova --opt=0 -o uncached
```

| 诊断 | 含义 |
| --- | --- |
| `kova kpir replay disabled` | 缓存被关闭，或当前请求没有可靠的编译器、ABI 或输入身份 |
| `kova kpir replay miss` | 没有可读候选，包括缓存暂不可用 |
| `kova kpir replay rejected` | 发现候选，但解码、比对或本进程证明恢复失败，使用当前新建的 PIR |
| `kova kpir replay restored pods=N` | 已恢复完整模块，含 N 个函数体 |
| `kova kpir backend restored pods=N` | LLVM 的 `lkp_from_pir` 已接受恢复模块并完成 ABI 校验与投影 |

Direct x86 对象走独立发射路径。没有 LLVM 投影日志时，可用恢复日志和对象字节对照确认该路径。已被更早的整包缓存满足的请求不会经过这里。显式 `KOVA_PIR_PIPELINE=1` 的闭合整数实验驱动、显式 KIR 导出、传统前端缓存及不符合上述资格的目标均不在覆盖范围。

## 恢复与失效

1. 延用 KPIR v2 文件和请求成功后的原子发布。按编译器二进制摘要、运行库 ABI、命令、目标、后端、优化、构建选项及相关环境定位候选。单文件入口另取入口名和内容摘要，目录入口取 `mod.kova` 摘要，无法取摘要时退回规范路径。这只确定查询位置。相同入口、不同依赖的工程可能相互替换缓存。
2. 从当次前端重新生成当前模块，检查类型化来源、关系证明、借用、效果和函数体大小。任何语义错误直接拒绝，禁止回退到上一版可用产物。
3. 候选最多读取 128 MiB。解码检验版本、布局、资源预算、校验和及每个函数体的 BLAKE3。逐项比对指令、操作数、边、作用域、源位置、文件及数据池、函数结构、已解出的效果掩码和声明读取记录。有效但属于其他程序的镜像也必须通过这些比较。绝对源位置不同可能导致安全未命中。
4. 比对成功才把当次关系证明和借用类型表复制到解码模块，创建进程内发布凭证，释放临时新建的模块。后端继续检查发布凭证和 ABI。命中可省去新建模块的发布哈希、历史读取索引的二次解码以及 KPIR 重编码与写入。失败时按原流程发布新建模块，损坏的文件只在请求成功后替换。
5. 恢复单位为整个模块。CGU 复用有自己的键和命中判定，不能用 CGU 命中数量代替恢复证据。仍然会运行前端、lowering 和语义验证。只要候选需要完整重放，就要计入临时模块与解码模块同时存活的峰值内存。

## 回归与成本

```sh
KOVA_BIN="$PWD/build/kova" python3 -m pytest -q tests/cli/test_kpir_replay.py
```

六组测试覆盖新进程、跨目录、禁用对照、文件损坏、旧版本、合法异体替换、跨包常量、原本同步的调用改为挂起后触发 E0912、优化级别、Linux 与 Windows x86-64 对象，以及四份同入口不同常量的并发构建和损坏修复。跨目标仅比较生成的对象，未在目标系统执行。

macOS arm64 开发机使用自链接候选进行探索性测量。每格取 7 次独立进程的墙钟中位数，单位 ms。使用 `--opt=0 --timings --format=json`，禁用整包前端和 no-op 快速路径，单个 CGU，逐次执行并验证返回值 42。冷构建使用独立缓存目录，恢复紧接相应冷构建，原缓存暖构建使用另一份已预热的目录并关闭恢复开关。机器同时有其他编译任务。

| 输入 | 冷构建 | 恢复 | 原缓存暖构建 | 全禁用 |
| --- | ---: | ---: | ---: | ---: |
| 仅 main | 399.7 | 249.6 | 230.8 | 134.9 |
| main 加 100 个整数加法函数 | 385.0 | 267.5 | 325.4 | 183.8 |

小样本中恢复相对原缓存有快有慢，两个样本中全禁用均更快。冷暖差值还包含其他缓存收益。这组数据仅用于决定继续显式启用，不能据此承诺提速或判定正式性能预算通过。
