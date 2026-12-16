# M9 UI Owner 原生验收

```sh
python3 tests/v051_owner/run.py build/kova --report build/v051-owner.json
```

用同一版本的编译器、标准库和运行库运行。需要 `TaskScope.poll` 和 `TaskMgr.pump`。驱动为七个正例执行 `check` 和 `run --sanitize=mem`，核对两组负例的 `check` 与 `build` 诊断，用 `--opt=2` 编译双 worker 案例并运行 100 次，再在临时发行目录编译重入对照与变异程序。两个变体仅差一次回调返回后的版本检查。

## 使用约定

- 每个业务 key 在 UI 线程独占一个 [Controller[T]](../../x/ui/owner/owner.kova)。`T: Copy` 是短小的状态快照。宿主保留任务管理器直到所有挂载排空。将旧挂载关闭后可以立即在同一个控制器上再次挂载。
- 传给 `dispatch` 的回调接收控制器和输入快照，可以同步重入和关闭。返回时重新获取槽位。内层更新优先，失效的外层返回值会被丢弃。
- `request` 产生一个本地票据。同步请求通过 `finish` 提交完整值或失败。异步请求使用 `submit`，要求 `T: Copy + Send`，任务满足 `Load + Send` 且输出类型为 `T`。工作线程只携带任务、标量版本和挂载独有的回复通道。每次请求只允许提交一次。
- 开始重绑后，在槽位访问之外准备新订阅。用 `finish_rebind` 移交候选订阅或传入 `None`。安装成功才撤销旧注册，失败或被超越时释放候选。事件投递使用成功注册对应的 `Rebind`。监听函数须同步完成，监听和解除函数依赖的数据应存活到解绑结束。
- 关闭立即封锁新请求并触发取消。每个主循环 tick 先给本地执行器 `TaskMgr.pump` 分配步数，再给控制器 `pump` 分配槽位访问次数。每次访问消费至多一个包，或尝试一次清理。清理回调返回 `false` 表示需要稍后再试，返回 `true` 才能撤销订阅并回收。两个预算都不限制用户代码的墙钟耗时，宿主回调应及时返回。
- 关闭当前挂载后，宿主继续推进事件循环，直到 `retained() == 0` 再释放控制器。控制器析构检查此条件。业务代码无需同步等待子任务，禁止在等待事件循环时阻塞 UI 线程。

## 对应原型场景

| 原型 | 验证内容 |
| --- | --- |
| `scripts/verify-ui-callback`、`scripts/verify-ui-reentry` | [owner](owner.kova) 覆盖嵌套更新、重入关闭和同 key 重挂。[reentry](reentry.kova) 在失去版本检查时输出 `stale overwrite` 并返回 9 |
| `scripts/model-ui-owner` | [binding](binding.kova) 核对旧订阅保留、失效回调拒绝和每个解绑钩子的执行顺序。[local](local.kova) 覆盖半条消息与取消后仍须推进执行器的情形 |
| `scripts/verify-ui-owner-race` | [worker](worker.kova) 用双 worker 和取消屏蔽区建立确定顺序，验证卸载、旧代回复、过期请求、defer 与回收。[reject](reject.kova) 填满本地任务配额后验证拒收清理和重试 |
| 传递限制 | [invalid](invalid.kova) 捕获本地实体身份，[lent](lent.kova) 携带短生命周期视图。两个程序都必须在编译期拒绝 |

这里验证 Kova 业务库与真实任务运行时。平台 UI 的事件循环接线和实际组件迁移仍属于 M11。
