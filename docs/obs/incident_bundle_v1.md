# Incident Bundle v1 格式、校验与离线查询规范（KOV-395）

## 1. 目标与职责边界

本文档定义 `stage1/diagnostics/incident_bundle.keel`（对应工单 `KOV-395`，里程碑 `v0.5.1 — 事故格式与窗口状态模型`）实现的离线事故包（`kov.incident-bundle.v1`）容器布局、版本协商、完整性校验与离线查询信封。

- **仅限离线编解码与校验**：本模块不录制运行时实时事件、不绑定 `KOV-295` 生产者 Ring、不改写 `rt_debug.c` 崩溃信号处理器，也不新增独立 CLI 二进制。
- **对齐共享结果信封**：离线摘要与分页查询统一返回 `kov.runtime-result.v1` 结构（`status`、`subject`、`build`、`capture`、`coverage`、`data`、`next`、`cost`），供后续 `KOV-396` / `KOV-399` 单一整合者接入 `obs_client` 语义查询层，不另造第二套身份或结果字段。
- **明确回放边界**：事故包默认仅是生产证据包，非精确重放胶囊（`KOV-296` 负责 `ReplayCapsule` 与受控复验）；启用脱敏（`redaction_applied = true`）或存在未授信组件时，自动将 `replay_material_sufficient` 置为 `false`。

## 2. 紧凑打包容器与逻辑命名空间

为避免按单条事件落盘海量小文件，`kov.incident-bundle.v1` 采用「单一版本化 `manifest` + 少量打包 `blobs` 容器 + 外部内容寻址构建工件引用」结构。组件 `logical_path` 仅为受限逻辑视图，严格限制在以下五个命名空间内：

- `events/chunks.*`（原始运行时语义事件分块，`claim_basis = observed`）
- `snapshots/*.json`（有界现场状态快照，`claim_basis = observed`）
- `capture_plans/*.json`（触发与采样计划快照）
- `diagnoses/*.json`（规则或模型诊断产物，`claim_basis = derived | model_hypothesis`）
- `artifacts/refs.json`（符号表与源码映射等外部构建工件引用）

`is_safe_logical_bundle_path` 在解码期强制拦截前导 `/`、反斜杠 `\`、盘符冒号 `:`、控制字符、空路径段以及 `.` / `..` 路径逃逸，确保恶意输入绝不能诱导读取包外宿主文件。

## 3. 校验分层：硬拒绝（`error`）与部分可读（`partial`）

### 3.1 硬拒绝条件（`BundleOpenStatus.Rejected`）

| 拒绝码（`reject_code`） | 触发条件 |
| :--- | :--- |
| `oversized_length` | 原始字节数、Manifest 字节数、单组件声明长度或总载荷长度超出 `BundleReaderLimits`（分配前拦截） |
| `truncated_input` | 空输入、JSON 尾部截断或语法损坏 |
| `unsupported_schema` | 未知 `schema` 版本或非法枚举字段（未知可选字段按前向兼容规则安全跳过） |
| `unknown_required_feature` | `required_features` 包含当前读取器不支持的必需特性位 |
| `missing_identity_field` | 缺失 `incident_id`、`process_incarnation`、`build_id` 或 `code_epochs` |
| `invalid_time_window` | 请求窗口或实际窗口起止时间戳为负或起止倒置 |
| `malicious_logical_path` | 组件 `logical_path` 含 `..`、绝对路径、驱动器号或越界前缀 |
| `duplicate_component_id` | 包内出现重复或空的 `component_id` |
| `count_overflow` | 组件 `record_count` 累加超出安全整数上界 `MAX_SAFE_RECORD_COUNT` |
| `component_limit_exceeded` | 组件或数据块数量超过 `max_components` |
| `reference_depth_exceeded` | 组件间 `fact_refs` 引用链超过 `max_reference_depth` 或存在自环/循环引用 |
| `budget_exhausted` | 解码与校验累计工作单元超出 `max_scan_work_units` |
| `component_missing` / `length_mismatch` / `digest_mismatch` | 标记为 `required = true` 的核心组件缺失、字节长度失配或 SHA-256 摘要不符 |

### 3.2 部分包隔离与零值反伪装（`BundleOpenStatus.Partial`）

当 Manifest 合法且核心必需组件完好，但可选组件存在以下情况时，读取器保持 `partial` 可查询状态并将问题组件隔离（`trusted = false`）：

1. **缺失组件不合成默认零值**：`storage_mode = missing` 或缺失可选 Blob 时，`read_trusted_component_payload` 返回 `None`，并在 `coverage.missing` 与 `untrusted_or_missing_components` 中列出精确缺失原因。
2. **构建/Epoch 严格绑定与符号化降级**：若组件或外部 `build_artifact` 的 `build_id` / `code_epoch` 与 Manifest 不一致，或外部工件不可达，读取器将其标为 `build_or_epoch_mismatch` / `external_ref_mismatch`，同时将 `symbolization_available` 设为 `false`，绝不套用最新源码或错误版本符号。
3. **观测事实与模型假说物理分仓**：`query_observed_evidence_index` 仅索引已验证的观测证据组件；`Diagnosis` 组件若违规声明 `claim_basis = observed` 会被立即隔离并记录 `claim_basis_violation`；合法诊断结论仅通过 `query_diagnoses_envelope` 输出且恒带 `is_observed_fact: false`。

## 4. 独立一致性验证说明

写集保持 100% 独立，不改动全局 `CMakeLists.txt` 或在途文件。在具备 `keelc` 的宿主环境中执行：

```bash
tmpdir="$(mktemp -d)"
ln -s "$PWD/stage1" "$tmpdir/stage1"
cp tests/conformance/runtime_diag/incident_bundle.keel "$tmpdir/run_bundle_conformance.keel"
keelc test "$tmpdir/run_bundle_conformance.keel"
rm -rf "$tmpdir"
```
