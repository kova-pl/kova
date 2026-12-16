# M11.6 UI 开发体验验收

本阶段位于 [M11.5](compiler-v051-manager.md) 与 M12 之间。沿用[自举同权原则](https://linear.app/jihuayu/document/kova-长期架构原则自举编译器与普通程序遵守同一套语言规则-603c0f2ae925)。两个仓库独立提交，UI 是普通的工具链消费者。原有发布版本和默认编译器不变。

## 要证明什么

以 keel-ui 的 `cmd/inbox/main.kova` 为例。输入 `7x4` 时提交旧值 7，卸载、重挂并请求新值 4。用户只能看到新页面初值 0 和最终值 4，旧页面的 7 不能出现在新页面。输入 `28` 时，同一挂载只发布最后成功接纳的 8。独立的竞争用例另行控制后台任务的挂起、完成与清理顺序，防止测试仅靠时序碰巧通过。

|问题|交给谁处理|调用方仍需知道什么|
|---|---|---|
|取消后消息仍在队列|TaskOwner 持有任务作用域、回复通道、提交票据，并核对 Store 实例、挂载代和请求版本|先卸载，再按帧 pump 到全部结算，最后释放任务管理器和共享句柄|
|回调内关闭|SubscriptionOwnerGroup.with_callback 核对绑定，退出最外层时清理|处理器同步，使用 request_close，拒绝旧绑定和兄弟组事件|
|异构节点|NoticeTree 用 dyn NoticeNode 接受独立类型实现|节点仅存 NoDrop 同步绘制快照。可释放的资源归 Owner，树内编号不能当作异步凭据|
|取出唯一值|沿用 [match 模式中的显式移交](compiler-v051-match-transfer.md)，E0713 在紧凑诊断中指出应该改哪里|写 `Ok(move nodes) => nodes`。对拥有多个资源的模式逐个写明移交，未放宽借用规则|
|按值状态和共享身份|用普通字段保存局部标量，长寿命的共享状态由单一对象拥有|TableSelectionState 复制为独立快照，select 和 clear 要求可变绑定。共享 Markdown 表面和各视图的高度缓存各有自己的生命周期|

AsyncBadge 的刷新函数现在只提交 CountLoad，业务类由 141 行降到 98 行。公共 TaskOwner 另有 149 行，包含可供多个组件复用的清理逻辑。结果要求 Copy + Send。作业须可由可失败的 TaskScope.spawn 按值捕获，尚不支持直接捕获 @unique 资源。当前示例在终端换行时等待专用工作池，图形事件循环应按帧处理，不能照搬阻塞等待。

## 编译器回归

- 保留字段投影对应的泛型约束。私有数据源能通过公有 trait 调用，同名私有方法仍不可见。
- `submit[J: OwnerJob[Output = T] + Send]` 能直接引用外层 impl 的 T。输出类型或线程能力不符，在提交处报告 E0210。嵌套符号等式如 `Output = Option[T]` 仍不支持，本轮没有扩展跨对象证明。
- 区分元组、Option、Result 的分支与字段来源。标量实参的容器不会被当作工厂新建的 Arena。销毁同源别名后访问仍报 E0707。V2 将验证结果迁出前端临时域再释放，继续独立释放 PIR 池。
- SDK 的分配与缓冲区操作效果不随导入顺序改变。普通包声明同名 extern 不继承 SDK 契约，保留 pure 和 no_alloc 反例。

## 复验

从配置了原生 CMake 构建、Python 环境包含 pytest 的编译器源码根执行。第二个参数指向含实验应用的 UI checkout。

```sh
ulimit -s 32768
bash scripts/verify_ui_compiler.sh build /path/to/keel-ui
```

UI 仓库的 `docs/inbox.md` 提供交互入口，`docs/m116-consumer.md` 记录独立 Agent 在运行前预测的结果。它发现 pump 返回值、discarded 统计、空回复和重复挂载四处歧义。已补充 public 注释，并用私有消费者复验。单个 Agent 的结果不能推断其他模型的成功率。
