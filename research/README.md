# Kovar 编译研究：实验登记、共同语料与证据入口（E0 · KOV-348）

本目录是 [Kovar 编译研究 — 实验、验证与技术选型](https://linear.app/jihuayu/project/kovar-编译研究-实验验证与技术选型-04fa13d20ae9) 项目的统一输入登记、语料索引与证据归档入口（由 `KOV-348` 建立）。

> **定位与边界声明**：
> 1. 本目录复用 `KOV-320`（`include/keel/build/build_timings.hpp`、`scripts/bench_incremental_monorepo.py`）与 `jihuayu/kovar-benchmarks` 的测量约定，**不是第二个基准测试平台**；缺少的编译器原生统计字段已反馈回 `KOV-320`。
> 2. 各研究卡（`F-01..F-10`、`N-01..N-12`、`H-01..H-08`、`R-20..R-28`）无需等待其他实验完成即可基于本目录模板先行搭建隔离夹具。
> 3. **研究工单完成（`Done`）绝不自动启用任何产品默认开关，也不自动扩大 `v0.5.1` 交付范围**；本单（`KOV-348`）及 `E0-BASELINE-PILOT` 仅验证登记与采集闭环，**不声称任何性能提升**。

## 1. 目录结构与每单数据命名约定

每张研究工单的输入清单、原始样本、重算摘要与决策 ADR 统一按以下目录与文件名规范存放（大型二进制工件存本地 scratch 或私有基准桶，仓库内仅提交摘要 JSON 与 SHA-256 指纹）：

```text
research/
├── README.md                                  # 本入口说明、目录约定与复跑指南
├── schemas/                                   # 机器可读 JSON Schema（05 §2/§3/§11, 07 §4）
│   ├── experiment_manifest.schema.json        # ExperimentManifest 预登记结构与预算约束
│   ├── experiment_record.schema.json          # ExperimentRecord 原始样本、资源口径与失败台账
│   ├── capability_receipt.schema.json         # CapabilityReceipt 产品能力完成凭证
│   └── reference_record.schema.json           # ReferenceRecord 一手文献与代码引用记录
├── templates/                                 # 各研究卡开工直接复制填写的模板
│   ├── kickoff_checklist.md                   # 研究开工 16 项标准检查表
│   ├── experiment_manifest.template.json      # 未执行预登记示例（以 F-05 为例，无虚构数据）
│   ├── experiment_record.template.json        # 未执行记录示例（raw_samples = null）
│   ├── capability_receipt.template.json       # 能力收据草案模板
│   ├── adr.template.md                        # 中文结果 ADR 与后续产品 TaskSpec 模板
│   └── decision_backfill_workflow.md          # 四态决定（采用/否决/证据不足/不支持）回填流程
├── registry/                                  # 锁定的基线环境、上游证据核验与 C0–C7 语料表
│   ├── baseline_environment.json              # 固定源码 SHA、构建方式、LLVM 23 契约与支持缺口
│   ├── evidence_audit_kov320_334.json         # KOV-320/321/322/333/334 三态核验机器可读台账
│   ├── evidence_audit_kov320_334.md           # KOV-320..334 “可直接复用/待合流/仅设计”核验报告
│   ├── corpus_c0_c7.json                      # C0–C7 真实/生成、训练/验证/留出语料与 14 类编辑轨迹
│   └── corpus_c0_c7.md                        # C0–C7 语料映射中文说明表
├── harness/                                   # 纯 Python 3.11 标准库零依赖校验、采集与统计脚本
│   ├── schema_validator.py                    # 预登记无 TBD、预算、支持分母与失败分类不变量校验
│   ├── e0_pilot_runner.py                     # 时间、进程树同时 RSS/PSS、物理磁盘/inode、/proc IO 采集器
│   └── analyze_runs.py                        # pilot/confirm 隔离、会话分块 Bootstrap 与低样本 p95 保护
└── runs/                                      # 按 <研究卡ID>/<phase>-<YYYYMMDD>-r<修订号>/ 归档
    └── E0-BASELINE-PILOT/
        └── pilot-20261204-r1/                 # E0 真实执行的独立 Pilot 基线记录（可从模板重放）
            ├── manifest.json
            ├── toolchain_probe.json
            ├── experiment_record.json
            └── analysis_summary.json
```

### 每单命名与版本冻结规则

- **研究卡目录名**：严格使用 `05` / `08` 中的稳定编号（如 `F-01`、`F-05`、`N-04`、`H-01`、`R-21`）。
- **运行批次目录名**：`<phase>-<YYYYMMDD>-r<experiment_revision>`，其中 `<phase>` 取 `sanity`、`pilot` 或 `confirm`：
  - `pilot-*` 仅用于校准方差、每次运行真实成本与冻结正式样本量，**严禁与 `confirm-*` 合并统计，且不能直接产出 `adopted` 结论**。
  - 一旦进入 `confirm-*`，`resource_budget.budget_basis` 必须设为 `"calibrated_from_pilot_frozen"`；若中途修改参数、候选关键逻辑或门槛，必须递增 `r<N+1>` 并完整保留旧版目录。

## 2. 固定的首版基线事实与已知缺口摘要

完整机器可读记录见 `research/registry/baseline_environment.json`：

- **固定源码版本**：
  - GitHub 远端可读基线：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`（`main`）
  - Swarm 局域已合入纯 Kovar L2 构建/CLI 泳道（待推送远端）：`v0.4.2-decpp @ 8340c9a477cd4677f52cea698d7989adfbfb1b83`（含 `KOV-169 @ d390c465378c`、`KOV-317`、`KOV-318`）
  - 多包示例语料仓：`jihuayu/kovar-example @ c06d8561a1b30e87775d617b941832b4d37f116f`
  - 云端基准编排仓：`jihuayu/kovar-benchmarks @ 2277df8d6811fe5481ecbaa08ba149b5092ecb17`
- **编译器构建与自举方式**：
  - 默认启用 `KEEL_BOOTSTRAP_FROM_SEED=ON`：先编译 `keelc-seed-boot` 将 `bootstrap/stage1_seed.kir` 物化为种子编译器，再自举编译 `stage1/keelc_s1.keel --self-link` 产出 `keelc`。
  - **工具链硬约束与实测缺口记录**：`CMakeLists.txt:75-77` 强制要求 **LLVM 23+ 与 LLD 23**。在仅装有 LLVM `22.1.8` 的容器环境中，`e0_pilot_runner.py` 实测捕获并登记了精确缺口（`GAP-E0-01`：`LLVM 23+ is required, found 22.1.8`）以及 `kovar-example` 对 `KOV-18` `mod.kova` 合流的前置依赖（`GAP-E0-03`），绝不在报告中假定未就绪环境已跑通全链路代码生成。

## 3. 复跑、校验与单测命令

在仓库根目录下使用系统 Python 3.11+ 直接执行（无需安装任何第三方包）：

```bash
# 1. 校验语料表、未执行模板与 E0 Pilot 产物的全部 Schema 不变量
python3 research/harness/schema_validator.py \
  --corpus research/registry/corpus_c0_c7.json \
  --manifest research/templates/experiment_manifest.template.json \
  --record research/templates/experiment_record.template.json \
  --receipt research/templates/capability_receipt.template.json

python3 research/harness/schema_validator.py \
  --manifest research/runs/E0-BASELINE-PILOT/pilot-20261204-r1/manifest.json \
  --record research/runs/E0-BASELINE-PILOT/pilot-20261204-r1/experiment_record.json

# 2. 从已有 ExperimentRecord 确定性重算统计摘要并逐字段比对
python3 research/harness/analyze_runs.py \
  --manifest research/runs/E0-BASELINE-PILOT/pilot-20261204-r1/manifest.json \
  --record research/runs/E0-BASELINE-PILOT/pilot-20261204-r1/experiment_record.json \
  --verify-existing research/runs/E0-BASELINE-PILOT/pilot-20261204-r1/analysis_summary.json

# 3. 从冻结 manifest 重新跑一次完整独立 Pilot（在已装 LLVM 23 的宿主可额外传 --keelc build/linux-x64-release/keelc）
python3 research/harness/e0_pilot_runner.py \
  --manifest research/runs/E0-BASELINE-PILOT/pilot-20261204-r1/manifest.json \
  --out-dir /tmp/e0-replay-run

# 4. 运行 E0 采集器、失败分类与统计规则全套单元测试
python3 -m unittest discover -s tests -p 'test_research_e0.py' -v
```

## 4. 新研究卡快速开工 4 步

1. 阅读 `research/templates/kickoff_checklist.md` 与 `research/registry/evidence_audit_kov320_334.md`。
2. 复制 `research/templates/experiment_manifest.template.json` 到 `research/runs/<ID>/pilot-<YYYYMMDD>-r1/manifest.json`，填入真实 commit、单主指标、有界 Pilot 预算与预登记 `ENV_*` 条件，运行 `schema_validator.py` 校验通过。
3. 执行阶段 A 正确性夹具与阶段 B 有界 Pilot，根据实测成本冻结阶段 C（`confirm`）样本规模与选型阈值。
4. 实验结束后按 `research/templates/decision_backfill_workflow.md` 产出 `ADR-<ID>.md` 与四态裁决，更新对应研究工单。
