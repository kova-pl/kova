# ADR-R5：不相交区间权限拆分、`std.iter.par` 零撤离原地并行与取消静默屏障

- **关联项目 / 工单**：`P-KOV-129`（`KOV-1153`–`1158`）+ `PSC S2`
- **固定基线 SHA**：`91d0b9b`（`main`）
- **独立实验分支**：`exp/r5-disjoint-parallel-mutation`（隔离缓存命名空间 `0.4.5-exp-r5-disjoint`，零 C/Cxx 新增）
- **核心裁决**：**Adopt（常量索引/区间 $O(1)$ 静态放行 + 动态受检 `partition_mut` 线性许可 + `TaskScope` 取消静默屏障 + 零撤离原地 `par_for_each_inplace`）**；**Reject** 默认引入 SMT 求解器。

## 1. 对现有 `stage1/hir_cfg.keel` 与 `std/iter/par.keel` 的源码级审计发现

1. **编译器误拒基线（`KOV-1153`）**：`stage1/hir_cfg.keel:666` 在 `hir_cfg_places_overlap` 遇到任何 `HIR_EXPR_INDEX` 直接 `break` 返回 `overlap = true`，导致即便是编译期常量 `arr[0]` 与 `arr[1]` 也被误拒；实验分支在 `hir_cfg.keel` 中加入常量字面量索引判不等快路径（`O(1)` 零求解开销），同时对符号变量索引严格保持保守 `Unknown`（绝不盲目放行）。
2. **`std/iter/par.keel` 的隐藏重分配与拷贝瓶颈**：`std/iter/par.keel:56-68` 的 `par_for_each_chunk` 对**每一个分块**都会新建 `ArenaMgr.create(scratch_bytes)` 并在回调结束后执行 `for index in 0..chunk.len { write_element(chunk, index, scratch.evacuate(chunk[index])) }` 逐元素回拷！对 GooseDB 的 `i64`/`f64`/`StringView16` 预分配连续列缓冲而言，这种逐块建 Arena + 逐元素自拷贝是不必要的性能损耗；实验分支新增 `validate_disjoint_ranges` 与 `par_for_each_inplace` 消除该开销。

## 2. 四项安全不变量（`E0950`–`E0953`）

1. **`E0950`（防重叠写）**：`validate_disjoint_ranges` / `partition_mut` 在签发子区间写许可时一次性验证 `0 <= lo <= hi <= len` 与两两不重叠；
2. **`E0951`（防运行期父容器扩容悬垂）**：子许可存活期间父 `Vec`/`Bytes`/`Block` 处于借用锁定态，任何 `push`/`reserve`/`destroy` 均被静态拒绝；
3. **`E0952`（防分区引用逃逸）**：分区写许可绑定 `task.scope` 词法寿命，禁止返回或存入外部状态；
4. **`E0953`（防取消竞态提前恢复父写权）**：复用 `__scope_workers` 的强制 join 屏障——即使发生取消（`children.cancel()`），父作用域也必须等待全部 worker 真正退出内存访问达到静默（quiescent）后，才恢复父缓冲写权限。
