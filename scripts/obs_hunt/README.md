# Keel RFC-0012 v2 Verification Suite (`scripts/obs_hunt/`)

本目录实现 **[RFC-0012 v2：可观测证据驱动的双后端验证与并发预测猎虫](../../docs/rfcs/0012-observability-guided-why3-hunting.md)**。统一契约见 [`rfc12_contract.schema.json`](rfc12_contract.schema.json)（JSON Schema Draft 2020-12）；纯 Python 验证与缓存逻辑见 [`proof_artifacts.py`](proof_artifacts.py)。

## 核心边界

- **双后端**：本地直接执行 Z3 SMT-LIB2 CLI；CI 生成并验证 Why3 `.mlw`（`Rfc12Bounds`）。两条路径消费同一份 `VCV1`。
- **双范围**：`program` 只能产生 `proved` / `countermodel`；`trace` 只在显式 `bound` 内产生 `witness` / `no_witness_within_bound`。
- **失败关闭**：空 VC 集合、SMT `(error ...)`、`unknown`、`unsupported`、timeout、`error`、以及 `origin.complete=false` 的 trace 结论不得成为证明或缓存命中。
- **缓存健全性**：cache key 覆盖类型化 premises/goal、scope/bound、profile、`origin.input_digest`、传递 proof artifact/digest、prelude/emitter digest、solver binary/version/options/effective timeout、Why3 driver identity，以及 trace 的 `build_id`/`complete`；查找要求 artifact key 等于期望 key，`payload_digest` 绑定 verdict 与 evidence。
- **零 Python 求解器绑定**：不得 `import z3`；只调用 `RFC12_Z3` 指定的 CLI。

## 模块

- **`trace_ingest.py`**：将 `keel-obsd` causal-slice、Flight Recorder `KOBS` capture 与结构化 JSONL 归一化为 `TraceV1`，保留 lifetime-qualified object、peer、task-local seq 与 loss marker。
- **`invariant_templates.py`**：从正常样本提名 trace-scope 不变量候选；观测事实只能标为 `basis: "observation"`，不得自证或升级为全程序上界。
- **`predictive_concurrency_hunter.py`**：基于 task-local order、spawn 与已证实 synchronization 做 bounded 并发重排，区分 lock-order candidate、deadlock witness 与 inconclusive。
- **`kir_vc.py`**：读取真实 `emit-analysis`/KIR，降低 `Slice`、`Overflow`、`Variant/ErrorUnion`、`Owned`/contracts 为 `program` scope `VCV1`；缺失语义事实时报告 `unsupported`。
- **`vc_backends.py`**：严格校验 `VCV1`，发射 QF_LIA SMT-LIB2 与 Why3 goal，执行两阶段 Z3 检查、核心最小化与 model/core 解析。
- **`solver_runner.py`**：单 VC / 批 VC CLI；退出码 `0/1/2/3`，批优先级 `1 > 2 > 3 > 0`（反例 > invalid/schema error > unknown，且保留每条失败记录）。
- **`proof_artifacts.py`**：`TraceV1` / `VCV1` / `ResultV1` / `ProofArtifactV1` 校验，Track C 兼容 unsat-core 对象，内嵌 proof dependency 解析，内容寻址 proof cache，payload digest，原子发布，源跨度重映射，minimization/replay provenance 与 batch 聚合。
- **`run_all_demos.py`**：独立执行 guarded slice、`i=len` 反例、bounded no-witness 与 witness；同时自检空集合/unknown/SMT error。Track B/C 存在时，使用 live compiler analysis 降低完整 VC 集合；直接 Z3 校验 guarded/weak pair 的 boundary model，Track C backend 对每个 lowered VC 连跑两遍验证确定性并发射 Why3 goal，CLI 再按同一 verdict map 复算完整集合。
- **`../../std/verify/keel_prelude.mlw`**：Why3 预置库，含半开区间 `Rfc12Bounds.in_bounds` / `in_slice` 定义。

## 本地运行

本地只需要 Z3 CLI（Apple Silicon Homebrew 默认 `/opt/homebrew/bin/z3`）；不需要 Python `z3` wheel，也不需要本地安装 Why3。

```bash
RFC12_Z3=/opt/homebrew/bin/z3 \
python3 -m unittest discover -s tests/obs_hunt -p 'test_proof_artifacts.py'

RFC12_Z3=/opt/homebrew/bin/z3 \
python3 -m scripts.obs_hunt.run_all_demos
```

保留查询、transcript 与集成产物：

```bash
RFC12_Z3=/opt/homebrew/bin/z3 \
python3 -m scripts.obs_hunt.run_all_demos --out artifacts/rfc12
```

单 VC：

```bash
RFC12_Z3=/opt/homebrew/bin/z3 \
python3 -m scripts.obs_hunt.solver_runner --vc vc.json --out artifacts/vc
```

## CI Why3 门禁

本地 Z3 成功只证明 SMT 结果。CI 必须固定 Why3 1.x 与 prover/driver 版本，解析/类型检查所有生成的 `.mlw`，并对正例运行 driver。Why3 driver identity 会进入 proof cache key；后端分歧必须作为 `error` 失败，不能降级为 `unknown` 放行。
