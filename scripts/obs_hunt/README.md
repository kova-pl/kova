# Keel RFC-0012 Reference Prototype Suite (`scripts/obs_hunt/`)

本目录包含 **[RFC-0012（面向 AI Agent 长周期纠偏的线上可观测不变量归纳、Why3 模块化外推与并发轨迹预测猎虫规范）](../../docs/rfcs/0012-observability-guided-why3-bug-hunting.md)** 的可运行参考实现与端到端自动化验算套件。

## 模块组成

- **`invariant_templates.py`**：面向后端业务的动态不变量归纳器与四级反噪声过滤器（涵盖金额账本守恒、状态迁移白名单与错误回滚原子性、集合与句柄边界、配额与单调水位等模板族，内置 `SemanticDim.OPAQUE_ID` 量纲隔离门禁）。
- **`predictive_concurrency_hunter.py`**：直接对齐 `include/keel/runtime/rt_obs_stub.h`（`keel_obs_event_rec_t`）事件模型，基于 Z3 因果偏序重排从**单条零竞争、零报错的正常运行轨迹**中毫秒级预测潜在锁序反转死锁与跨无染色协程挂起点（`TASK_SUSPEND`）异步 TOCTOU 漏洞。
- **`../../std/verify/keel_prelude.mlw`**：Keel 标准类型（有界 64 位整数、零拷贝切片 `keel_slice`、代际槽位池 `SlotMap` + `Handle[Tag]`）对应的 Why3 标准验证预置理论库。
- **`run_all_demos.py`**：一键串联执行三大核心实测套件（含 Concrete Replay Oracle 防误报校验与加锁健全性 `UNSAT` 对照测试）。

## 本地运行方式

需宿主机已安装 `why3`、`z3` 及 Python `z3-solver` 包：

```bash
why3 prove -P z3 std/verify/keel_prelude.mlw
python3 scripts/obs_hunt/run_all_demos.py
```
