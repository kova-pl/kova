# 0.5.1 迁移实测记录

按[验收计划](compiler-v051-rollout.md)记录集成树结果。实验开关、默认链路、业务观测分别计数。开发机为 macOS arm64、SDK 26.5、LLVM 23.1.6，CMake Debug，4 CGU。未切换默认管线。

## M0a–M0b 共同故障与固定点

初始四树结果见验收计划第 0 节。V2 从 fbb141900 的正式 Stage-2 共 26,116 条诊断开始。公共集合继续遵守唯一所有权，工作区 reader 在同步借用期间读取，再冻结为独立记录。编译器内部使用域持有的稳定表头，只复制经检查的行。普通应用不得借此复制唯一资源。种子适配仅用于引导 Stage-1。正式两代读取仓库自身源码和标准库。

e9d4f0452 的两代 KIR、归档、可执行文件分别逐字节相同。KIR SHA-256 为 8111c8dcb3d7c6a9f2450a069ac965d45d2c8484001b8569abb5046dd25ce38b。portable seed 与 Stage-1 的集合用例共四个原生正例、两个拒绝例。

## M0c 捕获与 M0d 业务基准

e7d4770bb，种子 SHA-256 为 528a9fda1d58a5b4bb7515a04f3b94af1bb5309d3b0da44d946c95ebde6110b6。正式两代各 4 CGU、0 命中，均通过功能检查及 Stage-0 排除检查。两代 SHA-256 如下。

|产物|Stage-2 与 Stage-3 相同|
|---|---|
|KIR|0d214f2dc6b2f3c7ac24082d8b9a34370a1169f89a7dfbb951806776c1812581|
|对象归档|a05ad2b312d8b2b057fe5f2244e4ff5751e36e4183e7898b45d1d3f72038e9cd|
|可执行文件|97451593318188cec51beabd01da17cc6791e87c7761e8e21d12b899056724ef|

- PIR 实验路径的 63、64、65、127、128、129、512 项程序都在释放前端后经 LLVM 生成并返回 42。17 组实验验收通过，导入表在默认与 Release 各检查 514 行。表达式动态扩容已覆盖，语句、参数和匹配辅助表仍有 128 项限制，未注入分配失败。
- 标准库和编译器域的 22 项回归通过。另跑原生域容器测试、两种模式的 20 项工作区测试，manifest_snapshot 返回 42，fetch_reader 返回 0。
- [业务样本](../../tests/v051_baseline/README.md)的 36 项核心检查有 21 项通过、9 项漏拒、6 项误拒。两个工具签名均遗漏 mut。控制器三例含缓存复跑通过。此处冻结的是可复现的缺口。通用约束、跨挂起借用和完整 UI 工程仍需后续证明。

复测时以 813560b77 的 compiler 目录作为 KOVA_REFERENCE，构建目录为 build。业务命令使用严格判据，以上基准会非零退出。报告自行保存当次编译器、标准库、SDK、运行库和输入指纹。

```sh
cmake --build build --target kova
bash scripts/verify_bootstrap.sh "$PWD/build"
python3 scripts/verify_stage2_no_stage0.py --rsp build/keel_backend_libs.rsp --build-dir build build/kova-stage2 build/kova-stage3
python3 tests/tooling/test_v051_bootstrap_api.py build
KOVA_BIN="$PWD/build/kova" python3 -m pytest -q tests/cli/test_v051_capture.py
bash experiments/compiler-rewrite/accept.sh
python3 tests/v051_baseline/run.py build/kova --report build/m0d.json
```

## M1 会话与事实

fe2e31e16 的正式两代逐字节相同，Stage-0 链接排除检查通过。KIR 为 1180e6d8e74a86e37ac32c4e147d27f8dbec2a80430358102271363b6082325e，归档为 3aed3bae60346b7bc9320f787578183ab3e8989fb2cdcbce65b468a415976a4a，可执行文件为 e9a159957a5092601b8f244ea22053f03f40b2c18945bf4ec80152fe3f4b7eea。

- 以 616bac5b7 的脚本执行 accept-m1.sh，5 个图单测、5 个 CLI 测试与 17 组验收通过。426 个模块、2,507 条本地导入、0 条禁止依赖。scalar 和 overlap 的核心及工具签名检查通过，PIR 原生 11 项通过。
- 请求打开前冻结调用配置，函数结束时从移动图投影源码锚点、闭包及显式清理边。缺失、错误正文和不一致的清理掩码不作为已知事实。此证据仅说明显式 defer，无法单独证明完整异常与取消清理。ca85f4546 又为 V2 单入口增加了发布前的身份与控制流核对，需以后续构建验收。
- 扩展回归首轮 49 项通过、3 项失败。KBM3 测试改用域字节和独立摘要后单测通过。另外两项涉及 ByteSize 与二、八进制预算，修复后复测单列。

## M2 与 M3 首轮合流

68f919066 在 Stage-1 上通过能力、线程、捕获及容器组合 73 项，定义体 30 项、实例化 3 项、trait 证据 11 项。11 处调用产生 7 个必要实例。标准库 lexer、bitpack、telemetry 共 9 项通过。前一轮扩展回归 45 项及 50 个子例通过。固定点 KIR、归档、可执行文件分别为 77f4dfab7a63c15089b745f2416c6bffb22cdc6504b61b5a2695857613b8f341、839c9f6c5f86ecd8ec4fb5003a8faead54f30a5b3cb7153c92c00db10d3d7bb4、b645928b992e6d1a7f8c1be870ffd1ca6adcd2bd5d3bbd5f4fab5d12c0ab5d32。两代字节一致，排除 Stage-0 通过。

业务基线 34/36，两个工具签名均通过。timer_borrow、cancel_borrow 仍被拒绝，timer_escape 按预期拒绝。使用实验验收目录的 accept-m23.sh 复跑能力及泛型组，业务基线另跑。后续新增 enum、引用、嵌套调用与资源覆盖修复需要另行验收。

迁移时需要同步两种格式变化。语义事实内层版本为 4，外层仍使用 KBM3。固定数组的编译期接口改用长度参数，如 compile_lexer[2]、bitpack_byte_width[3]。该变更解决无约束参数直接使用 len 的问题。当前关联等式要求具体类型，跨包摘要承载公开证明，不能代替未提供的泛型方法体。

## M4 至 M6 首轮合流

9bb8caa17 的 Stage-1 用 82399510b 的 accept-m456.sh 通过 115 项及 9 个子例。另过两个 HIR 可执行样本、3 个来源样本、1 个变换样本、8 个类型关系样本、16 个往返与校验样本，以及 16 个回调业务案例。此轮有 439 个模块、2,593 条导入，禁止依赖为零。

- M4 分开计算逐字段来源与域销毁。联合回归通过后，正式自举仍在 stage1_compiler_options 的 global_cache_dir 遇到 E0916。修正选择字段的赋值和调用别名后需重新自举。泛型或动态边界不能丢掉输入域，擦除具体字段后需保留所有可能来源。
- M5 覆盖排序、双实体访问、测量回调、重叠与不相交字段、错误和取消前的写入。效果按调用处实参传播。SDK 中有限的效果转发声明只适用于已检查的边界，不能据此声称任意高阶函数都支持效果多态。
- M6 独立验证类型化指令关系，验证阶段不回读 LKP。简单直接 SSA 投影与来源对照，复杂多语句来源仍依赖 M4 固化的事实。变换测试同时验证合法结构中的 42 改成 43 也不能沿用原有发布凭证。内存内的有序分块 SHA-256 用于检测验证后的改写，持久化 KPIR 的 BLAKE3 格式保持不变。摘要只绑定内容，无法单独证明任意变换等价。
