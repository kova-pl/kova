# 0.5.1 迁移实测记录

按[验收计划](compiler-v051-rollout.md)记录集成树结果。实验开关、默认链路、业务观测分别计数。开发机为 macOS arm64、SDK 26.5、LLVM 23.1.6，CMake Debug，4 CGU。未切换默认管线。

最新结果见[M7、M8 与 M10 第二轮合流](#m7m8-与-m10-第二轮合流)。下文按时间顺序保留历史限制。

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

## M7 至 M9 合流与使用边界

首轮 dd755b05e 通过自举固定点和 48 项业务基线，但 O2 暴露出 `unknown PIR frame owner`。动态 ABI 指纹已在物理符号中，转换时却只保留了逻辑名。修复后指纹参与 PIR 身份、ABI 镜像、CGU 输入和帧归属核对。不能在找不到帧时直接删掉符号后缀。另一个失败来自 C99 恢复用例。设置错误策略还需要显式的 isolate 恢复边界，保留原有错误计数、消息和回退断言。

a8d028f01 通过正式固定点与 Stage-0 排除检查。17 组实验、7 个捕获边界、48 个业务案例、两个工具签名及控制器缓存检查通过。O0 与 O2 共 30 次载体程序执行，2,560 次计时器恢复中 1,130 次跨线程。local 和单载体对照均为零。迁移次数随调度变化，验收要求各多载体组观察到同一帧和 PC 跨系统线程恢复。此轮之后追加显式 move 投影检查，最终数据另记。

### 给调用者的约定

1. 泛型实现用到的能力写在签名中，私有函数也一样。比如 `fn duplicate[T: Clone](x: T) -> T { return x.clone() }`。Copy 支持显式克隆，Clone 不授权隐式复制。Send 允许移交，Sync 允许共享读取，都不能代替排空。具体正反例见[能力测试](../../tests/cli/test_v051_capabilities.py)。
2. [作用域读借用](../../tests/cli/test_scoped_task_loans.py)要求作用域外具名不可变固定数组，直接取得一个不可变切片，再用 scope 回调收到的原始 group 提交子任务。改成 pool.spawn、别名接收者、可变数组、混合来源或含内层引用的切片均不获授权。复杂数据先显式取得所有权。超时或发起取消本身都不能解除借用。
3. TaskMgr.spawn 的 move 提交在调用时移交。拒收路径负责清理，未启动的任务不执行任务体及其 defer。需要保留所有权时先取得许可，销毁前由调用方解决未消费许可。TaskScope 和 LimitMgr 对无法证明的独占移交仍拒绝。工作线程不能等待自身排空，管理器由外部所有者收尾。
4. 普通 `dyn Reader` 形参借用，`move` 形参消费。拥有型值要先命名再投影或解构，动态析构须证明不会挂起。无析构的共享接口可显式声明 NoDrop，不能凭当前可见的提供者推导。见[所有权用例](../../tests/v051_baseline/dyn_ownership.py)和[跨包客户端](../../tests/cli/test_v051_dyn_clients.py)。
5. [UI Controller](../../x/ui/owner/owner.kova) 按业务 key 单写，挂载身份由 EntityStore 分配。同步段内借用，后台只接收允许移交的工作、版本和回包通道。关闭时拒绝新请求，泵推进排空及延迟回收。回调返回后再次比对版本，旧回包、半条消息与失败重绑不能覆盖新状态。见[原生与变异测试](../../tests/v051_owner/run.py)。

### 不能由这批证据推出的结论

- [载体矩阵](../../tests/v051_carriers/README.md)中的 timer 和 cancel 有无栈帧证据。三层满载、屏蔽取消后的最后读取及 defer 顺序允许有栈回退。尚无纯无栈 defer 路径的验收结论。
- 直接 dyn 参数和返回值覆盖不同布局的提供者替换、槽位与关联输出变化、析构变化和缓存失效。任意嵌套容器的 ABI 未穷尽。客户端和提供者各自将同一 std.mem 编入独立对象时会发生重复符号。此组合只验证源码联合构建和独立元数据客户端发射。
- Controller 使用可复制的快照。真实 UI 全工程、跨平台发布包、任意复杂泛型、所有并发交错与跨进程 Verified PIR 复用均不在本次通过记录内。M10 与 M11 仍需按计划单独验收。

## 最终合流验收

2026-12-16 在 macOS arm64 使用 ee59477c5 源码和匹配的标准库及运行库完成。基点 fbb141900，设计文档来自 813e4326b。对照源为 813560b77。最后两项变更检查 `match move item` 与 `(move x).read()` 中已移交的拥有型动态值，命名后借用、容器移除和容器析构分别实测。下表记录各脚本实际覆盖，有重复用例，不跨组求和。

|入口|实测结果|
|---|---|
|accept-m1.sh 与捕获回归|依赖图单测 5 项，440 个模块、2,607 条本地导入、0 条禁止依赖。CLI 5 项、实验 17 组和捕获 7 项通过|
|accept-m23.sh|97 项和 24 个子例通过，泛型定义 38 项、实例 3 项、trait 证据 11 项、标准库 9 项通过|
|accept-m456.sh|123 项和 15 个子例通过。另有两个 HIR 可执行样本、29 项原生 conformance 和 16 个回调业务案例通过|
|accept-m789.sh|96 项和 25 个子例通过。动态所有权 7 组，任务与泵 8 项，帧合同程序返回 42。业务 48/48，标量及重叠工具签名、控制器缓存检查通过|
|Owner|7 个内存检查正例、2 个拒绝例、100 次 O2 工作线程运行通过。删除回调后版本核对会触发陈旧覆写，变异体按预期退出 9|
|accept-runtime.sh|3 类自等待与 216 次许可关闭竞态，原生调度、C99 编译器协程矩阵、回退及嵌套清理检查通过|
|Stage-2 补验|增量一致性 1 项通过。动态 ABI 与种子标准库准备合计 15 项、57 个子例通过|

真实计时器每组 32 个任务各等待 8 次。下表为同一叶帧及 PC 在另一个系统线程恢复的次数。全部 10 组共恢复 2,560 次，跨线程 1,074 次。另有各 10 次独立取消和满载排空程序运行，不计入该分母。

|优化|local|1|2|4|8|
|---|---:|---:|---:|---:|---:|
|O0|0|0|140|198|235|
|O2|0|0|131|197|173|

两代均为 4 CGU、0 对象缓存命中。逐字节比较与 Stage-0 链接排除检查通过。

|产物|SHA-256|
|---|---|
|Stage-1|2fe7d9ea25173ab1520f776f714e831af614a5b96831734fc18adefee3df3e0f|
|Stage-2/3 KIR|f26711d1ad2eb545dfc921df37101bdc2f895ee6c72ed407d4a15b33c3f24372|
|Stage-2/3 归档|1b13eb10568ce7ad4dab88d3f99efd6427c0d2f79cd48b4a5b84b01bfecd1192|
|Stage-2/3 可执行文件|4beca6bb0b57d2363b5bc06044ad797e86cf0ff9dbb839411f00b264a50ce646|

本机原始日志在 build/final9，脚本首行或输出内列出独立报告目录。原始帧地址和线程号保留在本机。以下在仓库根目录用 Bash 复跑，要求本地含对照提交。重建使用独立工作树的 build 目录，回退时保留当前目录，以原工作树及其匹配工具链为准。

```bash
set -euo pipefail
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Debug \
  -DLLVM_DIR=/opt/homebrew/opt/llvm/lib/cmake/llvm -DKOVA_BOOTSTRAP_CGU_COUNT=4
cmake --build build --target kova --parallel 5
bash scripts/verify_bootstrap.sh "$PWD/build"
python3 scripts/verify_stage2_no_stage0.py --rsp build/keel_backend_libs.rsp \
  --build-dir build build/kova-stage2 build/kova-stage3
ref=$(mktemp -d "$PWD/build/reference.XXXXXXXX")
git archive 813560b77 compiler | tar -x -C "$ref"
export KOVA_REFERENCE="$ref/compiler" KOVA_BIN="$PWD/build/kova" PYTHONPATH="$PWD/tests/cli:$PWD"
for group in m1 m23 m456 m789 runtime; do
    uv run --no-project --with pytest bash "experiments/compiler-rewrite/accept-$group.sh"
done
uv run --no-project --with pytest python -m pytest -q tests/cli/test_v051_capture.py
export KOVA_BIN="$PWD/build/kova-stage2" KOVA="$PWD/build/kova-stage2"
uv run --no-project --with pytest python -m pytest -q tests/cli/test_hir_facts_7d_bmeta_kov1442.py -k clean_incremental
uv run --no-project --with pytest python -m pytest -q tests/cli/test_v047_p0_dyn_abi_fixes.py tests/tooling/test_prepare_stage0_std.py
```

本记录只覆盖所列本机用例。Reactor 仍给出 W0113 实验接口警告。未执行发布包、全平台、远程 CI 或切换默认管线。上节所列回退和独立链接限制继续适用。

## M7、M8 与 M10 第二轮合流

2026-12-16，分支 `rewrite/v051-m78`，对照基线 `321ac5f9c`。本节更新前一轮对挂起清理、跨包独立对象、结构化任务和持久化复用的结论。编译器源码固定在 `5a348a5ee`，验收用例更新至 `376bb90d2`。开发版本输出仍为 0.5.0。此处没有发布新版本。参见[任务与链接语义](compiler-v051-task-and-link.md)、[KPIR 恢复](compiler-v051-kpir-replay.md)和[对照方法](compiler-v051-bench.md)。

### 自举和验证

macOS arm64，CMake Debug。Stage-2 与 Stage-3 各生成四个 CGU，均为零对象命中。逐字节比较、排除 Stage-0 和 Stage-2 独立的 clean_incremental 回归通过。

|产物|两代相同的 SHA-256|
|---|---|
|KIR|`7f35f1125a39110e8fafcc71fa22e17a9cee4aff39afdb3c57333406c0457a08`|
|对象归档|`3c9e4b4f169880fba38a82068dcf8b6bc181f3a4deb3051d4de2fb2fd9e0570a`|
|可执行文件|`03cb32342f63e53a7ec086f20d6f1967dc87c5238dcf3fd53ae3a56ce7736dd8`|

验收脚本全部成功。各组有交叉用例，不累加为独立测试总量。

|范围|观测|
|---|---|
|M1–M6|445 个模块、2652 条本地导入、零越界依赖。M1 全部脚本、捕获 7 项、M2–3 的 97 项和 24 个子例、M4–6 的 123 项和 15 个子例通过。默认和 Release 各对照 114688 个位置范围及 480 个输入决策|
|M7–M9|246 项和 102 个子例、48 个业务用例、100 次优化版 UI 工作任务、重入变异检查和拒绝例通过。原生许可、排空、线程亲和性、协程 C99 与编译器联合测试通过|
|清理和多载体|O0/O2 各跑本地与 1、2、4、8 载体，共 30 个常规场景，计时器恢复 2560 次，其中 1051 次更换系统线程。清理矩阵首轮 20 例通过，未观察到迁移。另重复三轮，四轮共 80 例全部通过。先取消路径按同帧、同 PC 对比 pending 和 enter 的线程 ID，业务挂起点迁移 9 次，清理挂起点迁移 8 次。迁移次数与调度有关|
|M8|固定客户端、替换提供者、方法槽、嵌套容器、关联输出、泛型实例、取消后读取再析构及 ABI 反例通过。独立对象同时带入 std.mem 的重复定义问题已在本机 O0/O2 验证。保留对冲突公开定义的拒绝|
|M10|工具 6 项，缓存与增量 59 项和 36 个子例通过。Linux x86-64 热补丁执行跳过。原子 CAS/回收 16 项全部通过，包含中断并发写入、读写与清理竞争、损坏修复和 APFS 回退。UNC 只检查词法。无 Windows 网络盘实测|
|额外回归|Drop 与代码生成迁移 39 项、原生独立对象与动态帧复验 31 项和 45 个子例通过|

### 失效范围和修复依据

1. 插入任务导致全局临时序号、遮蔽变量位置及闭包类型序号变化。固定任务用例从 39 个单元中重编 8 个降至 1 个。最初仅按函数归零导致全局清理环境冲突，已将声明身份纳入生成名。错误边界和多函数清理反例以及完整 C99 回归均已通过。
2. 相同源码迁移到另一工作树，三单元用例从零复用提高至全部命中。函数返回来源、实现删除、ABI 变化、诊断位置变化、目标切换仍受检查。不同层级的命中分开统计。
3. 跨包元数据改用 IMPORT 后，原有局部更新只识别 EXT，私有编辑会回退到全量前端。新版只将签名匹配的语言导入关联到已有定义，新增 C 外部声明不能按同名 Kova 函数处理。三包回归检查局部命中一次、零失效、只重编一个单元，并执行产物核对返回值。
4. 未启用跳过未变包全部语义检查的策略。KPIR 实验保留语义重放，缓存损坏或依赖改变时继续走正确构建路径。没有引入 ComptimeVM，也没有切换默认编译器。

### 性能对照

同机两套 Debug 自举工具分别编译相同的四库一入口工作负载。Debug 和 Release 指应用产物的构建配置。每端预热后交替采样 10 组，单 CGU 作业，每组缓存隔离。表中时间为墙钟中位数，内存为每次进程峰值的中位数。所有自动评审阈值通过。小幅差异不作显著性推断。

|场景|基线 ms|候选 ms|变化|基线 MiB|候选 MiB|
|---|---:|---:|---:|---:|---:|
|check.cold|392.46|393.82|+0.3%|74.1|75.4|
|check.warm|77.59|77.35|-0.3%|30.6|31.4|
|debug.cold|1064.87|1051.42|-1.3%|157.3|157.7|
|debug.warm|202.40|203.50|+0.5%|45.2|46.1|
|debug.private|457.80|465.14|+1.6%|89.7|91.5|
|debug.export|776.56|774.31|-0.3%|165.1|165.2|
|debug.relocated|481.13|478.66|-0.5%|55.3|56.1|
|debug.disabled|404.04|407.58|+0.9%|62.3|62.5|
|release.cold|1072.83|1085.55|+1.2%|170.1|172.2|
|release.warm|178.53|180.74|+1.2%|42.5|43.4|
|release.private|529.20|528.58|-0.1%|104.3|103.9|
|release.export|862.38|868.94|+0.8%|176.9|179.3|
|release.relocated|460.30|452.17|-1.8%|49.6|50.5|
|release.disabled|423.73|426.29|+0.6%|73.4|73.5|
|lsp|1.66|1.68|+1.3%|28.9|28.9|

每端 300 次 LSP 编辑，p95 从 1.93 ms 变为 2.03 ms。合成项目的两端每轮私有编辑均命中一次前端局部更新，Debug 对象命中 4/5，Release 命中 3/4。跨目录分别命中 5/5 和 4/4。这一组与上面的三单元和 39 单元任务场景不同。没有观察到编译时间普遍下降。

原生 O2 路径每端 30 组。单位为每批均摊纳秒，p95 也以批次为样本。运行库计数窗口未记录堆分配或域迁移字节。任务帧峰值两端均为 120 字节。

|场景|基线中位数|候选中位数|基线 p95|候选 p95|
|---|---:|---:|---:|---:|
|动态调用|0.90|0.90|1.55|1.40|
|Controller 更新|17.58|17.58|41.02|31.25|
|本地任务提交与恢复|1195.31|1218.75|2210.94|1843.75|

这些测量覆盖本机合成项目与受控事件路径。整套 UI 的交互延迟、发布版编译器、任意复杂类型及跨平台表现仍需独立评估。未运行远程 CI。复跑时沿用前节自举命令，并按[任务与链接语义](compiler-v051-task-and-link.md)补跑 M10 和运行时验收。原始报告在构建目录的 `m10.json` 和 `m10-events.json` 中。

## M11 本机阶段验收

本节记录 macOS arm64 阶段证据，未切换默认路径。用冻结源码 `f123e22f4` 以 Debug、4 个 CGU、CMake 目标 `kova` 构建 Stage-1。二进制 SHA-256 为 `2545f22d897fe9ef38680a82aeff7689fadbf3b35aaf8453513ed065e01c68c1`。下列常规构建未设置 `KOVA_PIR_PIPELINE=1`，不能据此认定实验 PIR 路径具备完整自举能力。

- SDK 门禁记录 71 条命令，33 个标准库根包、原生 EntityStore 和 Bytes、8 项 ABI 检查通过。六个桌面目标检查对象格式，仅本机执行。三个 Wasm 目标共 24 次 Node 调用通过，WASI 只运行核心模块。此范围不含完整 Wasm 陷阱清理套件。
- 在 UI 仓库使用控制器修订 `f11ca8d` 和异步组件 `099b533`，分别对 `tests/pure_kova/test_controller_entity_store.kova` 与 `tests/pure_kova/test_async_badge.kova` 运行 `kova run --verify-llvm`，依次加 `--opt=0`、`--opt=2`、`--sanitize=mem`。六次均退出 0。异步用例带 Reactor 实验接口警告。未证明平台事件循环接线或所有任务均无栈。
- 独立 Agent 仅凭公开签名和契约，预测晚到的旧提交不能覆盖 42，卸载重建后旧票失效，验证拒绝不改变原值，外来取消不能降低新 Store 的在途数。前三项与状态断言一致，未单独统计通知次数。第四项新增同业务 epoch 不同实例反例，在旧控制器触发断言退出 101。修复后按实例和业务 epoch 结算，在同一 Store 中即使槽位已回收也要结算。原取消注释混淆业务值和计数，已明确区分。
- 三个长驻 LSP 各运行 4000 轮编辑、重开或不同路径关闭。九次存活进程扫描和独立关闭测试未发现泄漏。新路径组 RSS 起点、中点和终点为 22832、40288、42016 KiB。关闭后的备用 URI 拼写限制为 64 对，每对至多 8192 字节。这里没有证明长时间 RSS 恒定。
- 另用 M10 对象重链修复后的运行库，临时目录路径和批量读文件两个泄漏复现归零。11 个 CLI 场景未检出主进程退出泄漏。批量读文件修复 `2a9c60d46` 晚于上述冻结源码，需在合流构建重跑。退出扫描不覆盖子进程峰值、可达但无用的缓存或所有错误分支。

发布条件仍按[迁移方案](compiler-v051-rollout.md)逐项判断。上述记录不替代合流后的固定点、发布包和目标平台验收。
