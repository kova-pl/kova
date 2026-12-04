# 研究结论回填与产品交接标准流程（05 §11/§16 · 07 §4/§10 · 08 §5/§7）

本流程规定每张研究卡在完成有界实验或达到停止条件后，如何标准化回填结论、链接证据、登记未覆盖条件，并与产品实施任务衔接。

## 1. 四态裁决定义与准入条件

任何研究工单关闭前，必须且只能从以下四种结论中选择一项写入 `experiment_record.json`（`decision.four_state_verdict`）与对应 ADR：

| 四态结论 | 判定条件 | 是否允许开启产品默认 | 必须附带的交付件 |
| :--- | :--- | :--- | :--- |
| **`adopted`（采用）** | 阶段 A 正确性/故障硬门禁全过；阶段 C `confirm` 留出集主指标跨过预登记门槛（95% 分块置信区间排除无改善），非目标组 guardrail 未超退化上限，且生命周期维护成本可接受 | **否**（采用仅授权立项实施切片，默认启用仍须独立完成产品实现并通过 `07 §4 CapabilityReceipt` 验收） | 冻结 `manifest.json`、原始样本、重算脚本、ADR、选定默认参数、`07 §10 TaskSpec`、`CapabilityReceipt` 草案 |
| **`rejected`（否决）** | 证实核心假设不成立、净收益落入门槛以下、小工程/非目标组退化超标，或维护/GC/写放大成本高于收益 | **否**（保留既有默认基线） | 失败/反例原始数据、成本拆解、ADR、保留的基线方案、未来重新打开触发条件（`revisit_trigger`） |
| **`inconclusive`（证据不足）** | 在预登记预算与最多 2 轮调参上限内，噪声区间过宽、样本规模不足或关键故障矩阵未闭合 | **否**（停止无限扩张实验） | 已采集样本、方差/瓶颈分析、未覆盖行清单、下一次最小必要实验前置条件 |
| **`unsupported`（不支持）** | 当前目标平台、OS/SDK、ABI 或既有语义接口无法实现该候选（例如缺少内核特性、LLVM/工具链硬约束冲突） | **否** | 具体平台/接口约束证明、显式拒绝诊断约定、解除约束所需的外部或上游条件 |

## 2. 六步回填执行清单

1. **落盘并校验机器可读产物**：
   - 将本次实验的 `manifest.json`、`experiment_record.json`、`analysis_summary.json` 及 `ADR-<ID>.md` 归档至 `research/runs/<ID>/<phase>-<YYYYMMDD>-r<N>/`。
   - 运行 `python3 research/harness/schema_validator.py --manifest ... --record ...` 与 `python3 research/harness/analyze_runs.py --record ... --verify-existing ...`，确保统计结果可由原始样本逐字节重算。
2. **显式列出未覆盖条件（`uncovered_conditions`）**：
   - 逐条写明本次实验未覆盖的 `target_tuple`（如仅测 Linux x86_64 ELF，未测 macOS arm64 / Windows COFF）、未覆盖的语言特性（如 stackful/stackless 协程、FFI 回调、DWARF 变量位置）、未覆盖的语料层级（如 `C5` 真实 UI 长会话或 `C6` 跨地域远程缓存）。
   - 未覆盖组合在 `CapabilityReceipt` 中必须保持 `unimplemented` 或 `unsupported`，不得外推为全平台支持。
3. **更新研究文档与索引（仅在默认方案变更时）**：
   - 若结论为 `adopted` 且改变 `01–04` 中的拟议默认方案，或结论为 `rejected` 否决了原默认假设，在 PR 或 Linear 文档更新说明中同步修订：
     1. 所属技术设计文档（`01` / `02` / `03` / `04`）对应研究卡结论段；
     2. `05｜研究参考、证据边界与实验登记` 索引状态；
     3. `08｜编译研究开工索引` 对应行状态与证据链接。
   - 维护单一现行有效正文，禁止使用“顶部覆盖旧要求”保留冲突规格。
4. **通用测量缺口回馈原主责任务**：
   - 若实验过程中发现通用基准或缓存诊断能力缺失（例如编译器内部细粒度阶段内存或 miss reason 字段），将该需求作为反馈补充至 `KOV-320` / `KOV-333` 等原主责工单，不在研究目录内另建第二套长期基准平台。
5. **生成下一产品实施任务草案（仅 `adopted` 执行）**：
   - 严格按 `07 §10 TaskSpec` 模板写出：具体写集（`write_set_and_explicit_non_goals`）、上游契约版本、默认参数、失败/取消语义、故障注入用例、灰度开关（`rollout_flag`）与一键回滚方案。
   - 新实施任务归回 `Kovar 编译基础` / `Kovar Debug` / `Kovar Release` 等实施项目排期，并经过版本范围评审（不自动挤入已冻结的 `v0.5.1` 11 项清单）。
6. **提交 Draft PR 并移交审核**：
   - 研究代码/夹具/证据以 Draft PR 提交，Linear 工单更新进度卡并切至 `In Review` 交由 Antigravity / Swarm 复核；**研究工单标记 `Done` 仅代表“有界研究问题已回答且证据已归档”，绝不触发生产代码默认切换。**
