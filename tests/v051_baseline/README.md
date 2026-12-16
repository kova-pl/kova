# M0d 业务基线

对应[迁移计划](../../docs/architecture/compiler-v051-rollout.md)的五问。在仓库根目录用 Python 3.10+ 执行，编译器默认配套其上两级目录内的 std 和 build。使用自定义布局时传入 `--root` 指向源码树。

```sh
python3 tests/v051_baseline/run.py build/kova --report /tmp/m0d.json
python3 tests/v051_baseline/run.py build/kova --report /tmp/controller.json \
  --case controller --case controller_escape --case controller_remount
```

默认严格模式会在任一判据不满足时写出报告并返回 1。采样期间可加 `--observe` 收集缺口，此模式不能作为验收。每个案例使用独立目录，分别运行 check 和 build。正例要求默认原生 LLVM 后端返回 42，带输出的还核对完整顺序。反例要求两条命令都在预期文件和语句给出匹配诊断。即使误放也不执行反例。报告保留输入、预期、命令输出、诊断位置、实际退出码、阶段计时和环境指纹。遇到工具崩溃、超时或协议解析异常时应先排查运行环境。

## 2026-12-16 初始对照

来源是独立导出的 `rewrite/compiler-v2@fbb141900`，无本地六文件补丁。macOS 27.0.1 arm64，SDK 26.5，LLVM 23.1.6，CMake Debug、KOVA_BOOTSTRAP_CGU_COUNT=4，Stage-1 自报 0.5.0。案例以 --opt=0 编译。除控制器缓存对照外关闭前端和 CGU 缓存。尚未恢复正式自举，修复后须用新编译器重新采样。

|输入|SHA-256|
|---|---|
|cases.py|8adf0ec26100aa998eff62f0f1115dbf855b2469dccd48ea45d9d92d8520921d|
|Stage-1 kova|012ca290c65f07e4ab4ee15a29fc1cd73567f9191cf680eb4a1bb933e5d331fe|
|portable verified-seed.bc|528a9fda1d58a5b4bb7515a04f3b94af1bb5309d3b0da44d946c95ebde6110b6|
|bootstrap.lock|8381ab6cc33365a3af4dc7a4946a94f9fcbdcde68d49ffc4576de2d79b9242a2|
|std 路径与内容摘要|d8f4509b12dee0d5b562e96d3df313f1630d822f61559d15fef846c72cbeb7b8|
|libkeel_rt.a|cc733321a16187f221ecfa10e41069c63a5141b739a37b6ebf69a05aae5c3ce9|
|libkova_rt_core.a|b38d49968072a733e943d61a32d8f2e031ccda87bfc10e7766688c9fe22e5d7e|

严格运行返回 1。36 项核心结果中 21 项符合，9 项误放，6 项误拒。两项独立工具签名检查有缺口。下表位置均为 main.kova 的 1 起始行、列。

|问题与原型参照|符合预期|缺口或有意差异|
|---|---|---|
|1 容器，verify-ui-methods|vec_signal 从容量 1 增长至 64 后逐项弹出。vec_nested_drop 依次打印 drop 22 与 drop 20，移出项和保留项各释放一次。vec_after_move 报 E0208 (8,5)|正式实现支持 Vec[Signal[i64]]，保留此能力。未测分配失败或所有布局|
|2 写回，verify-ui-callback|scalar、field、callback、write_before_error、write_before_cancel 均返回 42。直接与回调重叠分别报 E0909 (8,17)、(4,22)|主动 cancel_current 用例只检查取消前写入与取消标志|
|3 泛型，verify-ui-capability-review|跨包 Read 约束正例和条件 impl 正例均返回 42。跨包未调用缺界限报 E0913 (3,46)。关联类型绑定正例返回 42，错配报 E0883 (12,35)|未调用的公私 relay 分别向要求 Copy、Clone、Send、Sync 的函数转发，共 8 例均误放。conditional_impl_missing 也误放。显式约束的 4 项 i64 实例化均报 E0210 (3,27)|
|4 任务，verify-ui-dyn-cancel|timer_owned 的 Reactor 定时等待后读取成功，先 defer 再排空。cancel_owned 通过局部执行器与 Completion 同步，严格观察 cancel requested → last read 42 → child released → drained。未受 scope 保护的 timer_escape 报 E0712 (16,26)|timer_borrow 与 cancel_borrow 同样被 E0712 拒绝，分别位于 (19,31)、(17,35)，没有给出最后访问和排空证据。不能据此判定借用跨挂起安全、实际线程迁移或 Future 帧布局|
|5 查询，verify-agent-signature|scalar 无错误。overlap 的 check、build、LSP 发布和 check --format=agent 同报 E0909 (8,17)|两例中 LSP hover 与 inspect ai-context --slim 都显示 fn edit(left: i64, right: i64)，两个 mut 均丢失。每例 check、build 各观察到一次 parse_declarations 标记。LSP、Agent 与 inspect 无此标记，记为 null。还无法统计内部重复扫描次数|
|UI 控制器，manager_forwarding 和 verify-ui-reentry|controller 更新独立 Signal 字段，跨包返回视图与独立聚合值。禁缓存、空 CGU 缓存 (0/2)、暖缓存 (2/2) 均返回 42。controller_escape 拒绝整体逃逸 E0712 (5,12)。controller_remount 的旧任务在重挂后才发送回复，旧值被拒，新值写入成功|此处使用合成控制器、手写代际和消息通道。没有覆盖真实 UI 事件循环、自动 Owner 取消或完整原型行为|

原型名称仅用于定位对应行为。当前 `query` 面向离线符号索引，因此项目内的 Agent 接口采用 `inspect ai-context` 和 `check --format=agent`。构建编译器本身与完整标准库、自举固定点和真实 UI 工程验证按迁移计划单列。
