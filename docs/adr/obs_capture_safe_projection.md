# ADR：在线条件捕获安全类型化值投影合同（KOV-388）

- **状态**：Proposed（封闭值合同验证完成；真实编译器代码生成与生命周期接入留待 `KOV-398`）
- **关联工单**：`KOV-388`（对齐 `KOV-386` 公共查询信封 `kov.runtime-result.v1` 与 `KOV-389` `minimal / production + inspectable` 构建档位）
- **适用版本**：`v0.5.1`（不依赖正式 TypedHIR 改动，不创建新编译器 IR，不作为 `v0.4.x` 收尾条件）

## 1. 背景与核心风险

Agent 在线上定位业务故障时，除了需要 Tier-0 调度/锁/I/O 标量外，往往还需要观察窄范围的业务上下文（例如订单不透明 ID、重试计数、容器头部长度或返回枚举标签）。然而，如果在缺少 `owner`、代数（`generation`）、有效阶段（`entry / result / completion`）和有界复制预算的情况下开放“按字段读取对象”，极易滑向两类灾难：
1. **安全与内存破坏**：将 DWARF / debug-info 当作通用运行期内存读取器，直接解引用已移动（Moved）、已析构（Destroyed）或跨线程悬垂槽位，甚至泄露嵌套/派生 `@sensitive` 凭据；
2. **重入与尾延迟失控**：在探针内调用用户定义的 getter、`Display`/formatter 或遍历链表迭代器，引发副作用、重入锁死或无界停顿。

本 ADR 通过封闭结构值原型（`experiments/obs_capture/c3_projection_contract/`）确立安全值投影的窄子集边界、拒绝准则、预算账本及与编译器接入的交接清单。

## 2. 三类技术路线对比与裁定（`selected / rejected / needs-research`）

| 候选路线 | 裁定结论 | 能力与成本特征 | 裁定原因与剩余反例 |
| --- | --- | --- | --- |
| 既有 Tier-0 按值标量事件复用（`by_value_scalar_event`） | **`selected`（`production` 默认基础路径）** | 固定 `3 × i64` 标量槽按值传入 `keel_obs_emit`，零额外指针读取、零 sidecar 膨胀（C1 实测未命中 `p99 ~ 34 ns`） | 最简单且零生命周期悬垂风险；反例是仅覆盖运行期预埋的 28 个系统级站点，无法表达用户函数业务标量 |
| 编译期密封固定偏移有界投影（`compile_time_fixed_projection`） | **`selected`（仅 `production + inspectable` 可选窄子集）** | 编译器在 allowlist 站点静态验证 MVS 存活期、`@sensitive` 传递闭包与固定字节偏移，运行期仅按密封表做 `O(1)` 标量值复制，不增加任何 VM 指针解引用指令 | 兼顾所有权安全与有界开销；剩余反例为 `-O2` 下死寄存器/已消费入参会出现 `OptimizedOut / NotAtPhase`，需诚实暴露而非强行保活 |
| 运行期 debug-info / DWARF 通用读取（`runtime_debug_info_reader`） | **`rejected`** | 依赖运行期解析 DWARF 位置表达式并读取任意栈/堆地址 | **坚决否决作为运行期读取入口**：DWARF 不携带 Kovar MVS 移动后失效语义、`owner/generation` 租约与 `@sensitive` 派生污点，极易绕过生命周期演变为任意内存读取器；DWARF 仅限离线栈帧符号反解 |
| 调用用户 getter / formatter / 迭代器或追对象图 | **`rejected`** | 在探针命中时执行计算属性、字符串格式化或遍历指针链 | 引入任意用户代码副作用、锁重入与 `O(N)` 无界停顿，破坏生产探针确定性预算 |
| 跨异步挂起点完整调用树配对（Full Call-Tree Pairing） | **`needs-research`** | 跨多次 `suspend/resume` 保存完整入参帧并与任意取消路径配对 | 挂起帧生命周期与组合暂存内存开销尚未在真实调度器验证，不在首批窄子集承诺 |

## 3. 首批窄类型子集与五态字段语义

### 3.1 允许与禁止的类型边界

- **唯一允许的首批窄类型（6 类）**：`i64`、`u64`、`bool`、`enum_tag`、`precomputed_len`（非敏感容器头部已存在的 `O(1)` 长度字段）、`opaque_id`（实体/请求不透明句柄）。
- **硬性禁止**：
  - 禁止原始 `String` / `Bytes` 内容复制；
  - 禁止无 `O(1)` 头部长度的链表/流式迭代器容器；
  - 禁止直接 `@sensitive`、嵌套/别名 `@sensitive`（`sensitive_nested`）以及从敏感值派生的长度或哈希（`sensitive_derived`，防止侧信道泄露密码长度或摘要）；
  - 禁止任何 `getter_callback` / `iterator_traverse` 访问模式；
  - 禁止向字节码谓词 VM 增加任何宿主内存指针算术或解引用操作码。

### 3.2 字段五态模型与非填零铁律

每个投影字段描述符包含：`field_id`、`name`、`type`、`owner_kind`、`expected_generation`、`valid_phases`（`entry | result | completion`）、`byte_offset`、`byte_size` 与运行期状态：

- `Available`：当前阶段存活、通过 `owner + generation` 核验，输出精确按值复制结果；
- `OptimizedOut`：槽位在该优化级别/程序点已被寄存器重用或死代码消除；
- `NotAtPhase`：字段不属于当前采集阶段（例如在 `result` 阶段请求仅 `entry` 有效的已消费入参，或在 `entry` 请求返回值 `outcome_tag`）；
- `Redacted`：策略脱敏字段；
- `Unsupported`：当前构建档位（如未开启 `inspectable`）不支持该投影。

**三条硬性语义不变量（已在 `prototype.py` 强校验）**：
1. **严禁不可用填零**：非 `Available` 字段绝不输出 `0 / false / ""` 伪装值，必须省略 `value` 并附带 `state` 与 `reason_code`；
2. **谓词依赖不可用字段立即拒绝**：若过滤谓词引用了 `OptimizedOut / NotAtPhase / Redacted / Unsupported` 或未知/敏感字段，整次会话准入或求值直接返回 `rejected`（`ERR_PREDICATE_DEPENDS_ON_UNAVAILABLE_FIELD`）；
3. **部分可用显式标记 `partial`**：当谓词仅依赖 `Available` 字段且命中，而投影列表含不可用字段时，顶层信封 `completeness = "partial"` 并逐字段给出原因码。

### 3.3 与 `KOV-386` 公共信封及 `KOV-389` 构建档位对齐

- **零新公共协议**：原型输出直接采用 `KOV-386` `kov.runtime-result.v1` 顶层字段（`schema_version`、`identity`、`coverage`、`completeness`、`diagnostics`、`payload`），局部实验账本仅挂在扩展键 `budget_ledger` 下，正式接入时折叠进标准覆盖度计数。
- **零新增第三套构建 Profile**：严格沿用 `KOV-389` 的 `minimal` 与 `production` 两档构建档位；安全类型化投影仅在 `production` 叠加可选编译能力 `inspectable`（`--obs-inspectable`）时对 allowlist 目标生成密封描述符表。

## 4. 负例语料验收、完整预算账本与配对策略对照

### 4.1 12 项对抗负例语料全部精确拦截（`rejections.json`）

`prototype.py` 对全部 12 项负例完成自动化验证（拒绝率 `12 / 12`，错误复制字节数 `0 B`，毒丸 `getter_sentinel` 调用次数 `0`）：
- 生命周期与身份类：`neg_01_moved_or_destroyed_value`、`neg_02_wrong_owner`、`neg_03_stale_generation`；
- 阶段与优化不可用类：`neg_04_cross_phase_predicate_field`、`neg_12_predicate_on_optimized_out_field`；
- 敏感信息与派生侧信道类：`neg_05_sensitive_nested_or_aliased`、`neg_06_sensitive_derived_len_or_hash`；
- 布局伪造、无界容器、未知字段、长度溢出与 Getter 哨兵类：`neg_07_forged_offset`、`neg_08_unbounded_container`、`neg_09_missing_field`、`neg_10_overflow_length_or_budget`、`neg_11_getter_sentinel_never_invoked`。

### 4.2 硬性预算上界与失败路径记账

每次候选求值（含失败拒绝路径）均记录 `prep_ns`、`verify_ns`、`copy_ns`、`fail_path_ns`、`copied_bytes`、`entry_stage_bytes` 与 `output_bytes`，并强制执行：
`max_fields = 8`、`max_depth = 1`（零指针追逐）、`max_steps = 16`、`max_copy_bytes_per_hit = 64 B`、`max_staged_entries = 16`、`max_result_bytes = 4096 B`。

### 4.3 `entry / result / completion` 三种配对暂存策略实测权衡（1,000 次调用轨迹，36 次真实出口故障）

| 配对策略 | 入口暂存次数 | 累计暂存字节 | 模拟单次耗时 (`ns`) | 捕获出口故障数 | 意外出口故障漏捕率 | 命中时入口字段不可用率 | 适用建议 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `stage_all_at_entry`（入口全量有界暂存） | `1000` | `25000 B` | `56.8` | `36 / 36` | `0.0%` | `0.0%` | 仅限极低频函数单租约短时开启，禁止作为高频热路径默认 |
| `early_scalar_filter`（入口标量预筛后暂存） | `20` | `500 B`（降幅 `98.0%`） | `22.27` | `20 / 36` | `44.44%` | `0.0%` | **推荐用于已知入口条件（如 `retry_count >= 3`）的定向 `watch-next`** |
| `exit_only_projection`（零入口暂存，仅出口投影） | `0` | `0 B` | `25.56` | `36 / 36` | `0.0%` | `100.0%` | **推荐作为 `result == Err` 异常捕获默认模式**，已消解入参诚实标 `NotAtPhase / OptimizedOut` |

## 5. 编译器有限投影接入前置清单（移交 `KOV-398`）与原型未证明义务

### 5.1 `KOV-398` 编译器接入窄子集要求

1. **编译器必须产出的密封事实**：
   - 按 `build_id + site_id` 索引的只读投影描述符表（`.rodata` 或受 SHA-256 绑定的密封节），禁止运行期接受外部调用方传入裸 `byte_offset`；
   - 字段类型、ABI 固定偏移与字节宽度（编译器静态断言 `offset + size <= sizeof(T)`）；
   - `@sensitive` 传递污点闭包（含字段嵌套、type alias、以及从敏感字段直接派生的 `.len()` / hash 标记）；
   - MVS 所有权状态位点（在 `move` 或 `.destroy()` 之后的程序点禁止把槽位标为 `Available`）。
2. **编译器必须在编译期或准入期直接拒绝的输入**：
   - 任何跨指针解引用（`depth > 1`）、切片内容读取、动态 trait 对象、联合体未判别载荷与自定义计算属性。

### 5.2 封闭值原型明确**无法证明**的真实系统义务（禁止宣称生产安全投影已就绪）

本实验使用 Python 字节缓冲模拟封闭结构布局，**不能代替真实编译器与并发运行时证明以下三项核心安全义务**（必须作为 `KOV-398` 的硬性验收条件）：
1. **后端优化后的真实物理存活期（Post-Optimization Liveness）**：LLVM `-O2/-O3` 寄存器重分配、栈槽着色复用（stack slot coloring）与指令重排后，描述符标注 `Available` 的栈槽/寄存器是否真正在该 PC 持有原值而非复用的无关值；
2. **多核并发内存序与无锁快照竞态（Concurrent Reader vs Mutator）**：工作线程在自身安全点复制槽位与控制线程读取环形缓冲之间的真实 C11/LLVM 原子内存序证明；
3. **语言析构、栈展开与有栈协程切换语义（Destructor & Coroutine ABI）**：`destroy()` 执行中途、错误传播提前返回或 `stackful fallback` 栈切换期间的帧指针稳定性。
