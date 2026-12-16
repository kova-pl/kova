# M11.7 闭包所有权和任务清理

目标是在普通包中用相同的规则编写 UI 作业和编译器回调。检查移交、清理和调用次数后再讨论 M12。沿用无显式生命周期的写法，不给编译器包放宽检查。

## 先确定谁拥有资源

```kova
fn invoke[J](move job: J) { job() }
fn main() {
    let t = Ticket { id: 1 }
    let f = move || { println(f"run {t.id}") }
    invoke(move f)
}
```

这里 Ticket 是带同步 Drop 的 @unique 类型。构造 f 时资源离开 t，即使函数体只打印 id，f 也最多调用一次。若 invoke 没有调用 job，函数退出仍要释放 job。若参数求值通过 ? 提前退出，尚未调用的闭包仍由原所有者清理。只移入可复制数据的闭包仍可重复调用。见 [可执行例子](../../tests/cli/test_consuming_closure.py)。

区分闭包捕获和调用参数。读者 `fn(T) -> R` 借用独占参数，不能将它移出、析构或交给 defer 析构。借用覆盖后续参数求值。需要接管资源时使用显式 move 形参。一次性闭包保持具体类型通过泛型移交，不能擦除成可重复调用的普通函数。没有安全清理路径的捕获仍须拒绝。

## 失败和取消

| 边界 | 负责清理的一方 |
|---|---|
| 显式预约失败 | 尚未构造或提交的作业仍归调用者，可重试 |
| 直接提交已移交的作业后被拒绝 | 提交路径同步销毁环境，调用者不能再用。不要靠任务体里的 defer 处理拒绝 |
| 队列中取消且没有进入任务 | 运行时调用环境清理入口。任务体和其中的 defer 都没有执行 |
| 已进入任务再取消 | 在取消点退出，按已注册的清理顺序展开。进入清理时确定退出原因，清理期间的新取消不能把正常退出改成错误退出 |
| 正常退出、提前返回、错误传播 | 只析构仍持有的值，已经移交的字段由接收者负责 |
| UI 返回结果 | worker 将结果交给 Channel，UI 的 pump 取出后按代际和请求序号发布或丢弃。替换时先完成新值求值，再释放旧值。卸载释放当前值，仍需 pump 到没有未决作业 |

TaskScope 的显式预约尚未结算时 join 返回 UnresolvedPermit。提交或释放预约后重新 join，再 destroy。LimitMgr 在清理后归还限额，销毁前必须停止并发提交。调用方仍须为可能永久阻塞的清理配置外层时限。取消屏蔽不能保证无界等待会结束。

## API 迁移和边界

- UI 的 OwnerJob.run(move self) 可转交资源。TaskOwner[T] 要求 Send，value(id) 额外要求 Copy。对独占结果使用同步 read。统一走 commit_ticket。若配置验证器，它借用待提交的值并返回独立结果。通知回调在写入结束后借用新值。
- HTTP 的 serve_with_shutdown 将原来的函数和上下文合为实现 HttpPeerHandler + Send + Sync 的对象。已接受的连接在提交前包装成所有者，取消发生在任务体注册清理之前也能释放连接。handle 显式接管请求。路由中间件借用输入，需要返回独立修改版本时显式 snapshot，响应体复制的成本由调用处承担。
- dyn 可作为一次性包装器的字段，在消费包装器时借用动态接口。跨线程先传满足 Send 的具体对象，在工作线程擦除。没有给已擦除的 dyn 增加无条件 Send，也没有开放直接消费 dyn 接收者。
- 直接移交独占捕获的 Permit 入口仍走有栈调度。无栈用例在任务内部创建资源，并检查实际帧记录。两者都测试了挂起和清理过程再次挂起，不能据此断言所有闭包都能无栈化。

## 复验入口

使用同一源码生成的原生构建，Python 环境提供 pytest。下面以 macOS Debug、4 个 CGU 为例。先复验自举与 UI，再用同一构建的 Stage-1、Stage-3 和运行时库复验闭包。

```sh
ulimit -s 32768
bash scripts/verify_ui_compiler.sh build /path/to/keel-ui
bash scripts/verify_closure_ownership.sh build
KOVA_BIN="$PWD/build/kova" python3 -m pytest -q tests/cli/test_llvm_zero_ll_bootstrap.py -k debug_parallel_deep_left_operands
```

Debug 默认在调用线程生成各 CGU。并行回归显式请求 3 个工作线程。旧版本对 128 项混合运算链触发崩溃。新实现迭代处理二元表达式左侧链，检查求值顺序、短路和旋转优化。右侧任意深度、其他语法树及无限递归不在这项测试的保证范围。
