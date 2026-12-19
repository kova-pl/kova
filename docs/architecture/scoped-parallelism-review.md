# Kova 作用域并行接口与自举迁移

最初的提案基于 #418 合并版本 `4d9f064a6`。下文保留当时的复现和迁移计划。M13 的调用方式以本节和标准库声明为准。

## M13 接口与迁移

- `std.task.par`、`par3`、`par_settled` 删除了末尾的 discard 回调。旧代码改为 `par[A, B, E](manager, first, second)`。分支回调需要满足 `@scoped`、`@callback_send` 和 `@callback_sync`。父任务在 join 后释放未移交的结果，包含失败和取消路径。资源类型应实现确定性 Drop。原先依赖 discard 回调执行的业务操作要移到分支或父任务的显式错误处理里。
- `std.task.scope_workers(manager, count, worker)` 启动可挂起的作用域任务。count 为 0 直接成功，负数返回 `SpawnErr.Other`。部分提交失败时取消已提交的任务，等全部退出后返回原始提交错误。取消可能先于回调入口。
- `std.iter.par` 的切片回调必须同步完成。共享闭包需要 Sync，写入范围由不重复的队列编号划分。`par_for_each_chunk` 和 `par_map_into` 取消时可能保留部分写入。非空工作只接受有并发分配保证的原生 Arena。自定义管理器暂时返回 `ParErr.UnsharedManager`，不执行回调。

```kova
import std.iter.par.{ParOptions, parallel_map}
fn main() -> i64 {
    let source: []i64 = [1, 2, 3]
    let opts = ParOptions { workers: 2, chunk_size: 1, scratch_bytes: 65536 }
    let batch = parallel_map[i64, i64, i64](source, opts, |x| {
        if x < 0 { return Err(x) }
        return Ok(x * 2)
    }) catch { return 1 }
    let values = batch catch { return 2 }
    assert_eq(values.index_get(2), 6)
    return 0
}
```

`parallel_map[T: Sync + Copy, U: Send, E: Send]` 的外层错误表示调度、选项、结果槽分配或管理器问题。内层返回有序的完整 Vec 或最小失败输入下标对应的错误。每个 worker 在自己的 scratch 中计算，把成功和错误载荷迁出后才写入专属槽位。借用视图和不可迁出的独占对象会在特化时被拒绝。遇到业务错误时停止领取新工作，等待已领取的任务结束。调度错误优先。已经执行的回调副作用不会回滚。

`tests/cli/test_thread_capability.py` 会把完整实现复制到普通包，替换包名并移除仅发行包可用的 `@experimental` 提示，保留全部契约和执行语句。可结合 `tests/issues/082_sync_iter/parallel_drop.kova` 与 `tests/conformance/task_par_and_perf004_p0.kova` 核对自动释放与取消。

## M13 实现与验证边界

父任务持有源数据、目标域和槽位至所有子任务退出。每次领取的编号唯一。成功交付后由接收者析构，未交付的已初始化槽由父任务清理。取消不回滚已经发生的副作用。失败时先排空已领取的工作，禁止把一个尚未填满的集合交给调用者。

| 验证项 | 实现 | 可以复查的证据 |
| --- | --- | --- |
| 调用后读回切片 | PIR 检查入口固定和配对的 defer，以及本地描述符的来源。只把证据传给原样转发所有实参的包装函数 | `test_scoped_slice_pins.py` |
| 回调能力 | 按参数绑定与捕获逐层检查。Send 允许移交，Sync 允许并发共享。重复调用的句柄由子任务共享时仅有 Send 不够 | `test_callback_evidence.py`、`test_callback_contract_erasure.py` |
| 非逃逸与任务借用 | `@scoped` 检查直接调用或向已验证的形参转发。借用还需证实作用域创建、清理登记和退出，检查转发循环 | `test_scoped_callback_contract.py`、`test_task_guard_roles.py` |
| 原生工作组 | `std.task.native` 管理原子队列、原生线程、部分启动失败时的同步回退和 join。嵌套批次在父 worker 内执行 | `test_native_worker_scope.py` |
| 结果与跨域迁移 | `parallel_map` 使用预初始化的 Option 槽。每块在 scratch 销毁前迁出结果，按源顺序收集。成功值和业务错误都走现有 evacuate 检查 | `parallel_map.kova`、`parallel_drop.kova`、`test_thread_capability.py` |
| PIR 验证 | 独立结果槽，按原始挂起函数顺序选首错，避免完成顺序决定诊断 | `test_pir_local_reuse.py` |
| LLVM CGU | 独立上下文，跳过命中项，按负载派发，失败时排空并拒绝发布不完整批次。串行使用 `KEEL_CGU_JOBS=1` | `test_v051_incremental.py` |
| 跨包一致性 | bmeta 记录回调契约并要求读者支持扩展，变更使调用方重新检查。移除 par 名称授信。普通包可重编整个迭代实现 | `test_worker_contract_metadata.py`、`test_thread_capability.py` |

泛型包装可以如下声明。调用者可在成功返回后读取直接初始化的输出切片。

```kova
import std.iter.par.{ParErr, ParOptions, par_map_into}

@scoped(transform)
@callback_sync(transform)
fn wrap[T: Sync + Send + Copy](source: []T, output: []mut T, opts: ParOptions,
                               transform: @no_suspend fn(T) -> T) -> Result[void, ParErr] {
    return par_map_into[T, T](source, output, opts, transform)
}
```

参数重排、重新绑定切片、额外挂起或缺少可见函数体时，不传播上述固定证据。普通 fn 类型不能擦除参数契约，trait 方法还不能声明这些契约。泛型函数体在实例化时检查。跨包可读的回调元数据本身不授权子任务借用。未引入新的 Evacuable trait 语法。

原生入口需要 unsafe。调用方必须保证传入的地址有效、单个槽只有一个写者、回调不依赖其他线程同时启动。PIR 和 LLVM 使用这层接口，以保留按阶段管理的存储和阻塞式原生调用。`std.iter.par` 复用队列，在 TaskMgr 上运行，承诺不同的取消行为。运行时 ABI 仍有专用 lowering，方法名相同不足以触发。没有给编译器或标准库增加回调能力豁免。普通包复测去掉了发行版专用的 `@experimental` 提示标记。

## 基线问题与原始计划

以下记录保留 #418 的旧行为，供对比复现。

### 先确定资源边界

父调用持有输入、共享上下文和结果槽，直到子任务全部完成清理。每项工作独占一个逻辑编号和临时 Arena。工作结果在销毁 Arena 前必须具有独立所有权或已迁出。父调用在 join 后按输入编号取走结果。调度顺序可以不同，CGU 可按负载排序，但必须保留原始编号。

需要分别证明以下事实。

- **共享与转移**。并发调用同一个闭包需要捕获环境支持 Sync，交给单个任务独占调用需要 Send。共享输入按只读视图传递。按值传入独占元素时需要分拆所有权，不能从共享切片复制非 Copy 元素。输出和错误跨线程移交都需要 Send。
- **不逃逸与挂起**。回调执行期间不能挂起。发起并行工作的父函数可以等待 join。父任务在此期间必须保持源数据和栈地址有效，禁止重分配、销毁和别名修改。成功、错误、取消及展开路径都要等到子任务及其 defer 完成，才能恢复父调用的访问权。
- **跨域存活**。Send 不能证明值在 scratch 销毁后仍有效。先支持按值结果、独立拥有的资源以及已验证可迁出的结果。禁止返回指向 scratch 的视图和通过裸地址绕过检查。优先采用每个 worker 独立拥有的结果存储，join 后由调用者归并。不要假定调用者的 Arena 支持并发写入。

## #418 基线问题

将下列代码放在普通工程中运行 `kova run direct.kova`。

```kova
import std.iter.par.{ParErr, ParOptions, par_map_into}
fn main() -> i64 {
    let source: [4]i64 = [1, 2, 3, 4]
    let output: []mut i64 = [0, 0, 0, 0]
    let opts = ParOptions { workers: 2, chunk_size: 1, scratch_bytes: 65536 }
    let offset = 7
    par_map_into[i64, i64](source[..], output, opts, |n| { return n + offset }) catch { return 9 }
    for i in 0..4 { assert_eq(output[i], i + 8) }
    return 0
}
```

保留循环时报告 E0912。只删除循环即可运行并返回 0，后者没有核对输出内容。即使回调不捕获 offset，保留循环仍失败。不能因此直接关掉挂起点检查。需要证明借用只活到本次子作用域排空，并允许父任务随后读取输出。

再删除循环，把直接调用改为 `wrap[i64](source[..], output, opts, |n| { return n + offset })`，保留原来的 catch，加入以下定义。

```kova
fn wrap[T](source: []T, output: []mut T, opts: ParOptions,
            transform: @no_suspend fn(T) -> T) -> Result[void, ParErr] {
    return par_map_into[T, T](source, output, opts, transform)
}
```

转发处报 E0905，缺少捕获环境的 Sync 证明。把 T 换成 i64 并去掉泛型参数仍失败。基线的 `compiler/native_spawn.kova` 的 worker_callback_contract 识别内置包和函数名，worker_forwarder 按调用方名字接受内部转发。不能为 wrap 再加一条白名单。

`kova test tests/issues/082_sync_iter/parallel.kova` 在基线上未通过。Vec 的可变接收者、未证明无挂起的调用和回调内 select 都需要处理。应把会等待的握手测试移到任务作用域层，保留拒绝挂起变换的负例。禁止靠添加未经证明的注解使测试通过。

### 迁移顺序与验收

1. 在外部普通包保留直接调用、具名回调、非泛型转发、泛型转发和跨包转发。所有正例必须读回结果。验证闭包保存到全局、转交脱离作用域的任务、捕获非 Sync 值、重叠写入、挂起和返回失效视图均被拒绝。
2. 在 Typed HIR 函数签名中记录参数级调用约束，分别表示调用方式、环境能力、是否逃逸和是否挂起。公开接口显式声明，函数体证明，调用点逐级检查。将约束写入跨包元数据和缓存键。在 PIR 对正常和异常控制流验证子作用域排空，未知的动态调用必须提供接口保证。用第三方同名函数和多层包装测试后再删除名字特判。
3. 为有限批次提取内部原子索引与工作组。复用调度协议，保留 TaskMgr 和原生线程两个执行器。任务数为零时不开线程，批次大小受可用并行度与工作数共同约束。嵌套并行共享预算，耗尽则在当前线程执行。禁止每层重新申请满额线程。
4. 先迁移 PIR。按 suspend_indices 顺序存放小型值结果，全部 join 后选输入序最早的错误。比较单线程和多线程的诊断、位置、顺序。不能用第一个完成的错误代替。注入零个或部分 worker 启动失败，不能读取未写入的槽。
5. 再迁移 CGU。保留独立 LLVM 上下文、按负载领取、缓存命中跳过和原顺序链接。错误或取消时停止继续派发，等待在途任务，清理临时文件及已初始化结果。整批成功后才允许发布完整链接结果。验证 1、2、4、8 worker 的产物一致性、修改后失效、失败后重试和真实自举。
6. 最后公开可失败的有序 map。优先使用固定数量的独占槽，明确空、已写、已取走状态。Option 可以表示空槽，但不能证明并发写入互斥。只有全部成功才返回完整集合。任一错误均须销毁已写未取走的值且仅销毁一次。保留现有 map_into 作为调用者提供缓冲区的接口，明确其失败时可能已有部分写入。

在 #418 基线上，`std/iter/par.kova` 每个 chunk 创建一个 scratch，`std/task/task.kova` 的 __scope_workers 建立新作用域。两者都没有直接提供上述原生工作组接口。PIR 和 CGU 现有代码分别位于 `compiler/pir/pir_borrow_verify.kova` 和 `compiler/llvm_lower_cgu.kova`。迁移前继续使用现有原生执行器，避免把 LLVM 阻塞调用放到普通协程的载体上。
