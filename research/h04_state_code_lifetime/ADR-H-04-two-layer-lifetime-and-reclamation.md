# ADR-H-04：状态与代码两层寿命形式化证明及 `CodeUnit` 回收粒度裁决

- **关联工单**：`KOV-372`（`https://linear.app/jihuayu/issue/KOV-372`）
- **实验编号与阶段**：`H-04`（Stage A 错误自保活反例重现 + 修正两层状态机全可达状态 BFS 证明 + Stage B `pilot` + Stage C `confirm`）
- **关联设计依据**：`03｜函数级热更新、UI 状态保持与有界回收设计`（第 8 节）、`05｜研究参考、证据边界与实验登记`
- **固定源码审计基线**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`
- **边界声明**：本单证明热重载双层生命周期不变量并量化回收粒度，**不以性能替代寿命安全，亦不自动扩张 `v0.5.1` 产品承诺**。

## 1. 错误自保活反例与两层寿命分离穷举证明

在 `research/h04_state_code_lifetime/two_layer_lifetime_verifier.py` 中对 `03 §8` 七类实体（`ProgramView`、`StateRoot`、`CodeView`、`ViewRef`、`EventViewGuard`、`CodeEpochGuard`、`OwnedTaskContext`）及三条退役队列建模：

1. **反例复现（`H04-CYCLIC-VIEW-STATE-KEEPALIVE`）**：若 `StateRoot` 内闭包或 `TypeOps` 持有 `ViewRef(ProgramView)`，当 `current` 切至 `v2` 后 `ProgramView@v1` 引用计数停在 `1`，`StateRoot@s1` 永远无法进入 `retired_states_q` 开始析构（自保活泄漏）。
2. **修正协议穷举 BFS 证明**：强制 `StateRoot`、`OwnedTaskContext` 与迁移至新代 `StateRoot@s2` 的旧闭包**仅持有单向 `CodeEpochGuard`（严禁回指 `ProgramView`）**。遍历全部 `26` 个可达状态与 `62` 条状态转移（含并发事件读者、后台任务、跨代迁移闭包保留、以及 `StateRoot::drop` 析构中途异常展开）：
   - **活性 L1**：`ProgramView@v1` 外部 `ViewRef == 0` 瞬间，`StateRoot@s1` 立即解耦入队析构（`safety_violations = 0, liveness_violations = 0`）；
   - **安全性 S1**：只要 `StateRoot@s1` 仍在执行 `TypeOps::drop`、或新状态内迁移闭包 / 异步任务仍持 `CodeEpochGuard@v1`，底层 `CodeUnit` 绝不提前卸载；
   - **活性 L2**：全部守卫释放后，`CodeUnit` 100% 归零卸载。

## 2. Stage C (`confirm-20261204-r1`) 回收粒度配对实测（`n=30` 配对事件）

在保持完全相同状态释放顺序的前提下，对比 `120` 次连续 UI 热刷新会话：

| 工作负载 | 对比候选 vs `A_epoch_bundle_rc` | 主指标 `simultaneous_tree_peak_rss_kib`（峰值滞留代码内存） | 护栏 `wall_ms`（引用计数簿记耗时） |
| :--- | :--- | :--- | :--- |
| `H04-pure-ui-120reloads`（无跨代后台长任务） | `B_scc_code_unit_rc` | `0.00%`（每代立即归零） | `-1.10%` |
| `H04-pure-ui-120reloads`（无跨代后台长任务） | `C_global_quiescent_gc_only` | `0.00%` | `-2.32%` |
| **`H04-bg-tasks-plus-120reloads`（重叠后台流任务）** | **`B_scc_code_unit_rc`（按 `CodeUnit`/SCC 计数）** | **`-60.98%` (`[-62.07%, -60.54%]`，少滞留 `2,016 KiB`)** | **`-0.93%` (`< 0.01 ms`)** |
| **`H04-bg-tasks-plus-120reloads`（重叠后台流任务）** | `C_global_quiescent_gc_only`（全局静默回收） | **`+19.73%` (`[+18.55%, +19.73%]`)** | `-4.98%` |

## 3. 四态裁决结论

- **两层寿命分离 + `B_scc_code_unit_rc`（按 `CodeUnit`/SCC 引用计数）：`adopted`（采纳）**——在重叠后台任务场景下，任务仅钉住其调用的单个 worker SCC，避免把同一历史代际中已被替换的数十个 UI `@view` 代码块连带滞留（峰值代码驻留降低 `-60.98%`，超过 `-30%` 预注册门槛，且簿记开销亚毫秒级）。
- **`C_global_quiescent_gc_only`：`rejected`（否决）**——只要存在常驻流式后台任务就无法触发全局静默，导致旧代代码持续堆积。

## 4. r2 零 C++ (`lifetime_scc_kernel.keel`) 与菱形 SCC 传递保活增量夹具验证

在 `r2` 增量夹具中，我们新增纯 Kovar 内核 `research/h04_state_code_lifetime/lifetime_scc_kernel.keel`，并在 `two_layer_lifetime_verifier.py` 中补充 **4 节点菱形 SCC 依赖图（`SCC_0 -> {SCC_1, SCC_2} -> SCC_3`）跨代闭包迁移与异常析构展开证明**（`r2_diamond_scc_closure_chain_proof.proof_passed = true`：当迁移闭包持有 `SCC_1` 时，共享叶节点 `SCC_3` 被传递钉住防止 UAF，而未被引用的根 `SCC_0` 与旁路分支 `SCC_2` 在旧视图归零后立即卸载），并完成 `pilot-20261206-r2`（`n=8` 配对事件/负载）与 `confirm-20261206-r2`（`n=30` 配对事件/负载）：

- **`H04-bg-tasks-plus-120reloads`（`B_scc_code_unit_rc vs A_epoch_bundle_rc`）**：
  - `simultaneous_tree_peak_rss_kib` 中位相对变化：**`-61.31%`**（95% CI `[-61.9253%, -61.0902%]`）；
  - `wall_ms` 中位相对变化：**`-1.90%`**（亚毫秒级引用计数簿记）。
