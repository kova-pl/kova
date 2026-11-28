# RFC-0012：面向 AI Agent 长周期纠偏的线上可观测不变量归纳、Why3 模块化外推与并发轨迹预测猎虫规范

- **RFC 编号**：0012
- **状态**：Active Draft（设计定稿 · 原型已验算 · Opt-in 工具链扩展 `keelc hunt` / `keelc verify`）
- **归属模块**：`stage1/`（`annotations.keel`、`bmeta.keel`、新增 `hir_verify_gate.keel`、`hir_why3.keel`）、`std/verify/`（`keel_prelude.mlw`）、`keel_driver`（`src/driver/driver.cpp`、新增 `src/driver/hunt_tool.cpp`）、`keel_build`（`src/build/step_dag.cpp` 新增 `VerifyFnAction`）、`keel_obs`（`src/obs/obs_client.cpp`、`obsd_server.cpp` 离线反刍任务）及参考验证套件 `scripts/obs_hunt/`
- **前置与关联文档**：[`docs/DESIGN_GOALS.md`](../DESIGN_GOALS.md)（§一.2 亚秒级 Early Cutoff、§一.3 面向 AI Agent 渐进式静态深度与人工逐条确认闭环）、[`docs/design/v1-modal-kernel.md`](../design/v1-modal-kernel.md)（公理 1–5 与 R1–R7 模态法则）、[RFC-0006（`rt_obs_stub` 定宽探针、本地 Flight Recorder 与 mTLS `keel-obsd`）](0006-agent-first-debug-perf-observability.md)、[RFC-0007（运行时轨迹反哺编译期静态决策范式）](0007-ai-guided-wasm-code-splitting.md)

---

## 1. 背景与第一性原理：为什么 AI Agent 时代需要“延伸到线上的形式化反馈环”

在 AI Coding Agent 成为第一代码作者的工程现实中，传统“上线前一次性全量形式化证明”与“纯靠随机测试/线上报错被动救火”均存在根本性失灵：

1. **前置全量证明违背敏捷与低心智负担原则**：
   - 写代码的第一天，不仅 AI Agent 难以凭空枚举复杂业务的所有极端边界，人类需求方往往也尚未意识到全部隐式守恒律（例如“单品免单券叠加跨店满减并发生单件部分退货时，尾差兜底不得将另一件可退金额顶超整单实付”）；
   - 强制要求在日常 `keelc build / check` 阶段手写全量形式化规约、循环不变量与并发分离逻辑权限（如 Viper `acc(p, 1/2)`），会导致 3:1 以上的“证明税”并引入 SMT 求解耗时抖动，直接击穿 Keel `< 1s` Debug 增量编译红线。
2. **Agent 代码的典型缺陷集中在“常规流量全绿、极端角落或特定交错爆雷”**：
   - AI Agent 极擅长写出通过常规单测与人工 Code Review 的主干逻辑，但在**多优惠叠加整除舍入、状态机异常分支漏回滚、跨无染色协程挂起点（`TASK_SUSPEND`）共享状态重入（TOCTOU）以及跨服务锁序反转**等角落极易留下潜伏资损或死锁炸弹；
   - 传统线上监控只能等黑产或偶发峰值**真实撞上事故后**才告警，此时资损或服务雪崩已经发生。
3. **Keel 独有的破局支点（模态内核 + `RFC-0006` 零抖动观测 + 同源 `Stage-1 HIR`）**：
   - Keel v1.0 模态内核（R1–R7）已在编译期静态清零了悬垂裸指针（`with_mut` 闭世界定理）、线性句柄泄漏（`move_flow.keel` `using`）与跨核内存数据竞争（`native_spawn.keel` `ModeCrossing`），使业务逻辑在 `Stage-1 Typed HIR / HirCfg` 层天然等价于无指针别名干扰的值变换；
   - [RFC-0006](0006-agent-first-debug-perf-observability.md) 已实装 `<= 6 KiB` 零 STW 的 `rt_obs_stub`（`include/keel/runtime/rt_obs_stub.h`），天然采集携带 `entity_id + generation` 的函数标量采样、锁 `LOCK_ACQUIRE/RELEASE` 与协程 `TASK_SUSPEND/RESUME` 因果事件流。

**本提案确立“可观测驱动的长周期形式化反刍闭环（Continuous Production-to-Solver Feedback Loop）”**：不求 Agent 在上线第一秒找齐所有 Bug，而是让线上平稳跑过的正常流量持续沉淀经验规律与因果轨迹，由进程外守护进程或离线 CLI 调动 **Why3 + Z3** 在全数学空间内做**“故障外推猎虫（Dreaming / Offline Hunting）”**，经原生二进制实跑验真实现 **0% 误报**后，自动生成最小复现单测回流给 Agent 修复并固化为永久 `@ensures` 棘轮。

---

## 2. 设计目标与克制边界

### 2.1 设计目标

1. **零新语法产生式与日常开发循环 0 毫秒损耗**：
   - `stage1/lexer.keel` 与 `stage1/parser.keel` **0 新增语法关键字**；可选契约统一复用 `stage1/annotations.keel` 前缀注解（`@requires`、`@ensures`、`@loop_invariant`、`@variant`、`@ghost_fn`）；
   - `keelc build / check / test / run / dev` **绝不调用外部 `why3` 或 `z3` 进程**，100% 守护大型多包工程 `< 1s` Debug 增量编译与 `.bmeta` Level-1 Early Cutoff。
2. **免手写规约起步（Zero-Annotation Bootstrap）**：
   - 即使源码中**一行形式化注解都没写**，系统亦可直接消费单测、压测或线上 `rt_obs_stub` / `--probe` 采样的正常请求样本，通过**四大领域 12 类候选不变量模板库 + 四道反噪声门禁**自动提炼隐式业务守恒式与合法值域包络。
3. **同源零漂移转译与实跑验真零误报（Zero Spec-Code Drift & Zero False Positives）**：
   - 由 `stage1/hir_why3.keel` 直接从内存中的 `HirModule + HirCfg` 导出 `.mlcfg` 喂给 [Why3](https://why3.org/)，线上机器码与验证模型 100% 同源；
   - 任何 SMT 吐出的候选反例必须通过 **原生函数微秒级重放核验器（Concrete Replay Oracle）** 或 **合法因果偏序调度验证** 实锤触发违约后才允许上报，彻底过滤非线性算术超时等半成品伪反例。
4. **单次正常并发轨迹预测死锁与异步 TOCTOU**：
   - 无需换用沉重的并发分离逻辑引擎，直接消费 `rt_obs_stub.h` 采集到的 **1 次零冲突、零报错正常运行轨迹**，利用 Z3 因果偏序重排在毫秒级推演出潜在锁序反转死锁与跨协程挂起点（`KEEL_OBS_TASK_SUSPEND`）共享状态超扣漏洞，并直接合成 `keelc test --sim` 可确定性回放的调度序列。

### 2.2 明确非目标（克制边界）

1. **不在生产目标进程内运行任何归纳或 SMT 求解逻辑**：线上服务仅维持 [RFC-0006](0006-agent-first-debug-perf-observability.md) 既定的定宽 SPSC Ring 采样与熔断保护，全部归纳、转译、求解与回放均在进程外离线工具（`keelc hunt` / `keel-obsd` 后台低优 Worker）中异步执行。
2. **不强求全程序 100% 完备数学证明**：允许复杂非线性循环或外部未建模 FFI 保持 `Unknown` 静默跳过，聚焦“抓出一个实锤可复现的潜在破坏点即创造正收益”的实用猎虫定位。
3. **不在编译器主二进制内静态捆绑 OCaml / Z3**：外部求解工具链按需通过 `keelc verify --setup` 隔离安装至 `~/.cache/keel/toolchains/why3-v1/`（SHA256 锁定），保持核心工具链轻量纯净。

---

## 3. 系统总体拓扑：跨上线长周期反刍闭环

```mermaid
flowchart LR
    subgraph Day0["Day 0 · 极速研发交付"]
        CODE["Agent 编写 .keel 业务代码<br/>(零强制形式化注解)"]
        HIR["Stage-1 Typed HIR + HirCfg<br/>(R1-R7 模态安全 + <1s 快检)"]
        BIN["生产机器码 + ObsManifest<br/>(@sensitive 脱敏掩码)"]
        CODE --> HIR --> BIN
    end

    subgraph Online["Day 1..N · 线上/测试静默观测 (RFC-0006)"]
        RING["rt_obs_stub 定宽事件环<br/>1. 函数入参/出参标量采样<br/>2. LOCK / TASK_SUSPEND 因果流"]
        BIN --> RING
    end

    subgraph Offline["后台离线反刍引擎 (keelc hunt / keel-obsd)"]
        MINER["支柱一：动态不变量归纳器<br/>(12 类业务模板 + 4 级反噪声门禁)"]
        WHY3["支柱二：hir_why3 (.mlcfg)<br/>+ Why3/Z3 全域边界外推"]
        PRED["支柱三：Z3 并发偏序重排器<br/>(预测潜在死锁 & 异步 TOCTOU)"]
        ORACLE["实跑复现裁判 (Replay Oracle)<br/>100% 过滤伪反例 · 合成回归单测"]

        RING -->|"标量输入输出样本"| MINER
        HIR -->|"同源 CFG"| WHY3
        MINER -->|"候选 @ensures + 值域包络"| WHY3
        RING -->|"正常无冲突因果轨迹"| PRED
        WHY3 --> ORACLE
        PRED --> ORACLE
    end

    ORACLE -->|"结构化 JSON 反例 + 回归 test<br/>(或人工 @allow / baseline 确认)"| CODE
```

---

## 4. 三大核心技术支柱详细设计

### 4.1 支柱一：面向后端业务的动态不变量归纳器与反噪声模板库（Dynamic Invariant Miner）

为避免通用机器学习或无约束 Daikon 产生海量无意义巧合公式（如 `user_id + retry_cnt >= item_qty`），归纳器严格结合 `Stage-1 HirType` 与标识符语义单位，限定在 **4 大后端领域、12 类正交模板（`T1`–`T12`）** 内提炼候选契约（参考实现见 `scripts/obs_hunt/invariant_templates.py`）：

| 领域分类 | 模板编号与名称 | 归纳的形式化模式（Keel 契约形态） | 典型捕获的 Agent 隐蔽缺陷 |
| :--- | :--- | :--- | :--- |
| **A. 金额与账本守恒** | `T1` 分项加总守恒 | `res.part_1 + ... + res.part_k == res.net_total` | 比例分摊整除舍入丢分钱、尾差漏兜底 |
| **A. 金额与账本守恒** | `T2` 双账户转移守恒 | `next.avail + next.frozen == old(avail) + old(frozen)` | 冻结/解冻/转账分支漏加减导致凭空造钱或吞钱 |
| **A. 金额与账本守恒** | `T3` 金额/配额非负底线 | `res.paid_i >= 0 && res.balance >= 0` | 单品神券叠加跨店满减算出负实付，引发部分退货套现 |
| **A. 金额与账本守恒** | `T4` 同维上界支配包络 | `res.paid_i <= res.net_total && res.paid_i <= price_i` | 尾差补偿把单品可退金额顶超整单实付或商品原价 |
| **B. 状态与错误原子性** | `T5` 枚举状态迁移白名单 | `(old(self.state), self.state) in ObservedDAG` | 异常重试分支发生 `Canceled -> Shipped` 非法跃迁 |
| **B. 状态与错误原子性** | `T6` `Err` 分支零脏写 | `res.is_err() => self == old(self)` | 先改内存字段后遇 `try` 提前返回，未写 `errdefer` 回滚 |
| **B. 状态与错误原子性** | `T7` 幂等键重放收敛 | `apply(apply(s, req), req) == apply(s, req)` | 消息队列重复投递导致二次扣款或累计膨胀 |
| **C. 集合与代际句柄** | `T8` 容器长度步进有界 | `res.len - old(s.len) in {0, 1, -1}` | 批量过滤/合并循环漏元素或重复 `push` |
| **C. 集合与代际句柄** | `T9` 切片索引安全裕度 | `0 <= idx && idx < buf.len` | 帧协议解析 `offset + 4` 差一越界触发运行期 `trap` |
| **C. 集合与代际句柄** | `T10` `Handle[Tag]` 代际活性 | `slot_map.is_live(h) && slot.gen == h.gen` | 缓存淘汰复用槽位后，旧句柄误读新租户数据 |
| **D. 配额与单调水位** | `T11` 复合配额硬上限 | `self.reserved + self.committed <= self.limit` | 并发预占转确认时漏扣 `reserved` 击穿总额度 |
| **D. 配额与单调水位** | `T12` 版本/时钟单调推进 | `self.version >= old(self.version)` | 状态快照合并回退覆盖更新版本；同时提取合法输入值域包络 |

#### 四道反噪声过滤门禁（Anti-Noise Pipeline）

1. **Gate 1 · 量纲与语义同构门禁（Dimensional Homogeneity）**：
   编译器在 `ObsManifest` 中为探针字段导出 `SemanticDim`（`MONEY_AMOUNT`、`QUOTA_COUNT`、`INDEX_LEN`、`STATE_ENUM`、`HANDLE_GEN`、`VERSION_EPOCH`、`OPAQUE_ID`）。**凡属 `OPAQUE_ID`（如 `user_id`、`order_id`、`trace_id`）严禁参与任何加减乘除或大小比较模板**；加总与上下界支配仅允许发生在同一 `SemanticDim` 内部，且跨输入输出比较要求词根同源（如 `a_paid` 对 `a_price`）或显式上限词根（`limit`/`cap`/`total`）。同时严格遵守 `@sensitive` 掩码，禁止采集脱敏隐私字段。
2. **Gate 2 · 最小样本支撑与信息熵门禁（Support & Entropy Gate）**：
   候选规律必须在至少 $N \ge 32$ 条正常样本上观测到，且参与字段在样本集中的不同取值数 `distinct_values >= 3`（枚举类型要求覆盖 $\ge 2$ 条迁移边），彻底杜绝测试固定常量（如 `fee == 0`）被误判为普遍业务定律。
3. **Gate 3 · 100% 经验满足率筛选**：
   仅保留在已采集正常成功样本上违例数为 `0` 的强规律送入 Why3 证伪；若线上已有极少数违例样本（如满足率 `99.5%`），不劳烦求解器，直接将线上违例样本作为异常离群点聚类展示。
4. **Gate 4 · 逻辑蕴含消冗与 Top-K 预算（Subsumption Pruning）**：
   若已确立恒等式 `a == b`，自动剪除被其蕴含的 `a <= b` 与 `a >= b`；每个函数最多挑选优先级最高的 `8` 条正交候选后置条件写入 `.mlcfg`，保障单函数求解壁钟时间稳定在百毫秒至秒级。

---

### 4.2 支柱二：`Stage-1 HIR/HirCfg → Why3 (.mlcfg)` 转译与实跑验真闭环

#### 1. 为什么采用 Why3 `MLCFG` + `mach.int.Int64`（来自沙箱实测的关键结论）

在 `scripts/obs_hunt/` 的基准对比中验证了两条核心工程事实：
- **拒绝裸 64 位硬件位向量（`BitVec(64)`）编码乘除业务**：将含 `(actual_sc * a_rem) / rem_total` 比例分摊的 64 位整数逻辑直接做 `BitVec(64)` 位爆破（Bit-blasting）时，Z3 会因 64 位除法布尔电路爆炸而挂死超时（`> 10 min`）；而走 Why3 的 **`mach.int.Int64`（数学整数理论 + 显式 `[-2^63, 2^63-1]` 溢出前置条件 VC）**，16 项算术防溢出、防除零与守恒子目标均在 **`0.01s–0.05s`** 内完成证明，并在 **`1.00s`** 内精准构造出触发负实付套现漏洞的整数反例！
- **`HirCfg` 1:1 直出 `.mlcfg`**：`stage1/hir_cfg.keel` 已将 `if`、`match`、`try`、`while`、`using`/`errdefer` 降级为带四类出口（`NORMAL` / `ERROR` / `TRAP` / `CANCEL`）的基本块图。新增 `stage1/hir_why3.keel` 直接遍历 `HirCfgBlock` 发射 `.mlcfg`：
  - MVS `mut self` / `mut` 参数映射为入口快照 `x_init` + 局部可变槽 `var x_cur` + 返回元组 `(x_cur, ret)`，**无需 Rust Creusot 复杂的借用预言（Prophecies）**；
  - `HIR_TERM_TRAP` 块直接翻译为 `MLCFG` 的 `absurd` 终结符，免费证明全路径无越界、无溢出崩溃；
  - 跨包调用仅读取被调函数 `.bmeta` 中的契约摘要生成 `val callee ... requires {...} ensures {...}`，**绝不展开外部包函数体**。

#### 2. 原生函数微秒级重放裁判（Concrete Replay Oracle —— 死守 0% 误报铁律）

当 SMT 求解器在非线性算术超时边界中断时，可能吐出尚未完成除法求值的半成品候选赋值（Why3 标记为 `counterexample model could not be verified`）。为确保绝不向人类与 AI Agent 输出假告警，闭环强制设立 **Concrete Replay Oracle**：

1. 解析 Why3 输出中带 `[@model_trace:<param>]` 标记的具体入参整数/枚举值；
2. 先校验该组入参满足观测值域包络（`@requires`）；
3. 直接将该组具体入参喂入**真实编译的原生业务函数（或 `-O0` 共享库快调入口）**微秒级实跑一次：
   - **实锤违约（Confirmed Bug）**：真实执行触发 `trap` 或违背候选不变量 → 立即升级为高置信度告警 `HUNT-E01`，附带精确输入、真实输出与违背的规则，并自动在 `*_hunt_regressions_test.keel` 合成永久回归单测；
   - **未触发违约（Spurious Model）**：直接静默丢弃并计入 `filtered_spurious_models` 遥测指标，用户侧完全零感知。

---

### 4.3 支柱三：基于正常并发轨迹的 Z3 预测性死锁与异步 TOCTOU 猎虫器

针对多线程锁与无染色协程异步挂起，无需强迫业务开发者手写并发分离逻辑权限，直接消费 `include/keel/runtime/rt_obs_stub.h` 已实装的 `keel_obs_event_rec_t` 事件流（参考实现见 `scripts/obs_hunt/predictive_concurrency_hunter.py`）：

1. **直接复用 `rt_obs_stub.h` Tier-0 事件与探针字段**：
   - 同步与调度事件：`KEEL_OBS_TASK_SPAWN (10)`、`KEEL_OBS_TASK_SUSPEND (13)`、`KEEL_OBS_TASK_RESUME (14)`、`KEEL_OBS_LOCK_ACQUIRE (22)`、`KEEL_OBS_LOCK_RELEASE (23)`；
   - 共享槽位读写探针：通过 `--probe` 在 `SlotMap` / `Sync` 共享容器读写点发射携带 `(target_id, target_gen)` 的标量事件。
2. **Z3 最大因果偏序编码（Maximal Causality SMT Encoding）**：
   给定 **1 次完全无冲突、无报错的正常运行轨迹**（例如协程 `F1` 在 `t=1ms` 执行完毕，协程 `F2` 在 `t=55ms` 才到达），为每个事件分配逻辑序整数变量 $t_e \in \mathbb{Z}^+$，添加三类硬约束：
   - **协程内程序序（Program Order）**：同一 `entity_id` 的相邻事件严格满足 $t_{e_i} < t_{e_{i+1}}$；
   - **父子派生因果序（Spawn Causality）**：父协程 `TASK_SPAWN` 事件严格早于子协程首事件 $t_{\text{spawn}} < t_{\text{child\_first}}$；
   - **已授予锁互斥律（Lock Mutual Exclusion）**：对同一 `lock_id` 的任意两个临界区 $[a_1, r_1]$ 与 $[a_2, r_2]$，强制 $t_{r_1} < t_{a_2} \lor t_{r_2} < t_{a_1}$（这保证了如果业务代码已正确持有门卫锁或每实体锁跨越挂起点，求解器严格返回 **`UNSAT`，零误报**！）。
3. **两类高危并发炸弹的毫秒级求解目标**：
   - **潜在锁序反转死锁（`HUNT-C01`）**：搜索是否存在合法事件前缀，使协程 A 持锁 $L_1$ 阻塞请求 $L_2$ 的同时，协程 B 持锁 $L_2$ 阻塞请求 $L_1$（沙箱实测求解耗时 **`11.3 ms`**）；
   - **跨异步挂起点重入超扣 / 丢失更新（`HUNT-C02` Async TOCTOU）**：搜索是否存在合法交错，使协程 A 对共享槽位 `(id, gen)` 执行 `Read` → `TASK_SUSPEND`（等网络 RPC）→ `Write` 期间，另一协程 B 的 `Write(id, gen)` 合法插入在 $t_{\text{suspend}} < t_{w_B} < t_{w_A}$ 窗口内（沙箱实测求解耗时 **`8.4 ms`**）。
4. **直接合成 `rt_sim` 重放调度表**：当 Z3 返回 `SAT` 时，按模型中 $t_e$ 的全序排列直接导出步进调度表，供 `keelc test --sim` 100% 确定性复现死锁或超扣现场。

---

## 5. CLI、全局 CAS 缓存与“人工/Agent 确认棘轮”工作流

### 5.1 统一命令行与守护进程接口

```bash
# 1. 本地开发/CI 灰盒猎虫：跑单测采集探针轨迹 -> 自动归纳不变量 -> Why3 外推 + Z3 并发预测 -> 实跑验真
keelc hunt [pkg_or_dir] [--samples=200] [--timeout=2s] [--emit-regression-test] [--format=json]

# 2. 对已显式标注 @requires / @ensures / @invariant 的核心模块执行确定性契约验证（命中全局 CAS）
keelc verify [pkg_or_dir] [--fn=PATTERN] [--check-ce] [--format=json]

# 3. 线上长周期闭环：从 mTLS keel-obsd 拉取脱敏采样环执行离线反刍
keelc obs hunt --endpoint grpcs://obsd.internal:9443 --instance order-svc-01 --format=json
```

### 5.2 确认闭环与棘轮升级（对齐 `DESIGN_GOALS.md` §一.3）

当 `keelc hunt` 报告一条经实跑验真的边界反例（如 `HUNT-E01`）或潜在并发交错（`HUNT-C01/C02`）时，团队或 Coding Agent 有且仅有两条清晰闭环路径：

1. **确认为真实缺陷（90%+ 场景）**：
   Agent 依据反例输入修复业务代码（例如将跨店满减改为按扣完单品券后的剩余应付基数分摊），保留自动生成的 `*_hunt_regressions_test.keel` 单测，并可一键将归纳出的规律提升（Promote）为函数头部的正式 `@ensures(...)` 契约，写入全局 CAS 永久守护。
2. **确认为刻意设计的业务特例（如 VIP 允许白条透支）**：
   在函数上添加带理由的声明 `@allow(hunt_non_negative, reason: "VIP 信用账户允许在授信额度内产生负余额")` 或记录至 `keel.baseline.json`，工具链后续对此特例静默放行，仅在新增未确认违约路径时告警。

---

## 6. 沙箱原型实测基线与四阶段工程落地路线图

### 6.1 本分支原型实测数据（`scripts/obs_hunt/run_all_demos.py`）

本分支已在 Linux x86_64 环境下基于 **Why3 `1.5.1` + Z3 `4.8.12`** 完成端到端自动化验算：

| 验证场景 | 输入数据（零手写契约） | 发现的隐蔽缺陷与实测耗时 | 健全性与防误报表现 |
| :--- | :--- | :--- | :--- |
| **Suite 1 · 电商单品券+跨店满减分摊** | 200 笔正常订单采样（混入 `user_id`/`order_id` 噪声字段） | 归纳 8 条守恒与边界律；**Why3+Z3 抓出 `(100, 9900, 100, 100) -> a_paid = -1, b_paid = 9801 > net_total` 套现漏洞** | Gate 1 拦截 100% ID 噪声；Replay Oracle 自动滤除 1 条非线性超时半成品模型（**0 误报**） |
| **Suite 2 · 双账户并发转账与调仓** | 1 条间隔 10ms、**0 锁竞争**的正常顺序完成轨迹 | **`11.30 ms`** 推演出 `Fiber 101` 与 `Fiber 102` 锁序反转死锁环及 4 步复现序列 | 外层加公共门卫锁后 Z3 严格返回 `UNSAT`（**0 误报**） |
| **Suite 3 · 无染色协程异步风控提现** | 1 条间隔 50ms、余额正确扣至 `5.00` 元的正常轨迹 | **`8.42 ms`** 推演出跨 `TASK_SUSPEND` 挂起点并发提现覆盖写（TOCTOU 超扣）及 8 步复现序列 | 持每钱包锁跨越挂起点后 Z3 严格返回 `UNSAT`（**0 误报**） |

### 6.2 四阶段工程落地门禁（Gates）

| 阶段 | 核心改造模块 | 交付能力 | 验收门禁（Gates） |
| :--- | :--- | :--- | :--- |
| **Phase 0 · 预置库与离线原型基线（本分支已交付）** | `std/verify/keel_prelude.mlw`、`scripts/obs_hunt/*` | 12 类动态不变量模板库、Why3 `.mlcfg` + Replay Oracle 闭环、Z3 死锁与异步 TOCTOU 预测引擎 | `why3 prove -P z3 std/verify/keel_prelude.mlw` 全绿；`run_all_demos.py` 三大套件全通过且健全性对照 0 误报 |
| **Phase 1 · Stage-1 契约注解与 `hir_why3.keel`** | `stage1/annotations.keel`、`stage1/bmeta.keel`、`stage1/hir_why3.keel`、`src/build/step_dag.cpp` | 原生支持 `@requires` / `@ensures` / `old()` / `@ghost_fn`；`HirCfg` 自动导出 `.mlcfg` 与函数级全局 CAS 缓存 | 1. 50 包日常 `keelc check` 0 毫秒性能回退；2. 修改函数私有体 100% 命中 `.bmeta` Early Cutoff；3. `stage2 == stage3` 自举固定点通过 |
| **Phase 2 · `keelc hunt` 与 `--probe` 联动** | `src/driver/hunt_tool.cpp`、`ObsManifest` 量纲导出 | 一键 `keelc hunt`：自动挂载 `-O0` 影子探针跑 `keel test` → 归纳不变量 → Why3 猎虫 → Replay 验真 → 生成回归单测 | 对预埋 10 类典型 Agent 算账/越界/漏回滚缺陷检出率 `>= 90%`，未经实跑确认的伪告警输出严格为 `0` |
| **Phase 3 · `keel-obsd` 线上持续反刍闭环** | `src/obs/obsd_server.cpp`、`keelc obs hunt`、`keel.baseline.json` | 接入生产 mTLS `keel-obsd` 采样环异步执行值域外推与并发轨迹预测，输出 Agent 可消费修复包 | 生产目标进程 CPU/尾延迟额外开销保持 `RFC-0006` 预算内（`< 1%`），`@sensitive` 字段 0 泄漏 |
