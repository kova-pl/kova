# ADR-R-28：CI 缓存信任域、隔离暂存与两阶段故障安全推广协议（`KOV-385`）

- **状态**：`Adopted`（研究层采纳双路径三角色隔离 + HMAC 来源证明 + 两阶段原子指针提升协议；显式排除远程执行 RBE 与分布式 ThinLTO，不自动扩大 `v0.5.1` 产品范围）
- **关联工单**：`KOV-385`（`R-28`）
- **关联设计文档**：`04`（LLVM 层加速、远程缓存与安全治理设计）、`05`、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 背景与当前 CI 信任边界审计

审计 `.github/workflows/ci.yml` 与 `src/build/manifest.cpp`（见 `ci_trust_audit.json`）：

1. **`.github/workflows/ci.yml:3-11, 24-27, 70-81`**：当前工作流同时监听 `push: [main]` 与 `pull_request: [main]`，权限收紧为 `contents: read` 且 `persist-credentials: false`；`KEEL_GLOBAL_CACHE_DIR="$work/cache"` 指向单次 Job 内 `mktemp -d` 临时目录，因此**当前生产 CI 不存在不可信 PR 跨任务缓存投毒暴露**，但代价是每次 PR 与合入 `main` 后均需从头冷编译。
2. **`src/build/manifest.cpp:475-484`**：`remote_cache { url, mode }` 尚未绑定租户 `namespace`、角色能力令牌与来源证明（Provenance Attestation）。

一旦开启跨 Job 远程共享缓存，必须同时防止三类风险：① 外部不可信 Fork PR 向可信域写入恶意目标文件；② 跨私有租户缓存命中探测（侧信道泄露）；③ 推广中途崩溃或签名密钥失陷导致半成品/伪造产物污染主干。

## 2. 多租户三角色模型与 Stage A 八项对抗与故障注入证明

`research/r28_ci_trust_promotion/trust_broker_harness.py` 在双私有租户（`tenant_alpha`、`tenant_beta`）+ 共享公共依赖层（`pub_std`）上实现了三角色能力令牌与两阶段推广协议，并通过 `S1`–`S8` 全部对抗验证（详见 `security_and_fault_report.json`）：

1. **角色与写隔离（`S1`, `S2`）**：
   - `pr_untrusted`：仅可读本租户 `<tenant>/trusted` 与 `pub_std/trusted`，写入被严格限制在 `<tenant>/quarantine/<run_id>`；直写 `trusted` 返回 `ACL_DENIED_UNTRUSTED_PR`（`S1`），且 `promotion_supervisor` 严禁将任何 `quarantine` 产物直接提升进 `trusted`（`QUARANTINE_PROMOTION_FORBIDDEN`，`S2`）。
2. **多租户与公共依赖层 ACL（`S3`, `S4`）**：
   - 跨私有租户读取或探测一律返回常量错误 `ACL_CROSS_TENANT_FORBIDDEN`（`S3`）；
   - 双私有租户均可只读命中 `pub_std/trusted`，但私有租户 Builder 试图写 `pub_std` 立即被拒（仅持 `pub-supervisor-k1` 的推广监督器可发布公共层，`S4`）。
3. **令牌防伪、中途崩溃原子回滚与密钥吊销（`S5`, `S6`, `S7`）**：
   - 过期令牌或篡改 `role`/`branch_ref` 的伪造令牌均被 HMAC-SHA256 拦截（`S5`）；
   - 两阶段发布先落盘校验全部 CAS Blob 再原子替换 `trusted/head.json`：在复制 2/4 个 Blob 后注入进程崩溃，`head.json` 严格停留在 `generation = 1`（`dangling_actions = 0`），重试后幂等推进至 `generation = 2`（`S6`）；
   - 吊销失陷签名密钥 `builder-k1` 后，持旧签名的待推广批次立即被阻断（`SIGNING_KEY_REVOKED`，`S7`）。
4. **局部抽检提升反例否决（`S8`）**：对不可信 PR 的 4 个隔离产物若仅抽检重编 1 个 Canary CGU，攻击者污染非抽检 CGU 即可按 `75%` 概率绕过检测，因此对不可信输入**否决局部抽检提升**与共享可写缓存。

## 3. `confirm-20261204-r1` 配对性能实测（`15` 会话块，`n=30` 配对事件）

在 6 个预热可信 CGU + 2 个变更 CGU（真实 `clang-23 -O1` 编译 + HMAC 签名验签 + 两阶段 `head.json` 原子提升）的「PR 校验 + 合入主干缓存发布」全生命周期下对比三种合规策略：

| 对照对（相对基线 `A_post_merge_double_compile`） | `wall_ms` 中位相对变化 (`95% CI`) | `wall_ms` 绝对变化 | `os_write_bytes` 相对变化 | 适用流量 |
| :--- | :---: | :---: | :---: | :--- |
| **`C_attested_staging_atomic_promote` vs `A`** | **`-48.76%`** (`[-49.63%, -48.20%]`) | **`-47.81 ms`** | **`-50.00%`** (`-5,152 B`) | 同仓受控可信 Runner 分支（暂存 `staging/<run_id>`，合流零重编原子提升） |
| **`D_fork_quarantine_clean_merge_rebuild` vs `A`** | **`+1.60%`** (`[+0.49%, +2.26%]`) | `+1.59 ms` | `0.00%` | 外部不可信 Fork PR（PR 内享独立 `quarantine/<run_id>`，合流强制干净重编） |

## 4. 裁决结论与边界声明

1. **采纳「受控分支暂存原子提升（`C`）+ 外部 Fork 隔离重编（`D`）」双路径信任协议**：同时满足 `untrusted_writes_in_trusted_domain == 0`、`dangling_actions == 0` 全部安全门禁，并将同仓可信 CI 合流全链路编译成本降低 **`-48.76%`**（跨过 `-35.0%` 预注册门禁）。
2. **明确排除边界**：遵循 `04` 与 `KOV-385`，本研究显式排除远程构建执行（RBE）与分布式 ThinLTO，且不自动扩大 `v0.5.1` 产品范围。

## 5. r2 零 C++ (`trust_domain_kernel.keel`) 与 CAS 代际防脑裂栅栏（`S9`）增量夹具验证

在 `r2` 增量夹具中，本单新增纯 Kovar 内核 `research/r28_ci_trust_promotion/trust_domain_kernel.keel`，将 CGU 编译统一迁移为零 C++ `/home/spark/.local/llvm-23/bin/clang-23 -x ir -O1`，并新增第 9 项对抗门禁 **`S9_concurrent_supervisor_cas_generation_fence`**（在 `promote_staged_run` 的两阶段指针切换中引入 `expected_prev_generation` CAS 条件栅栏，当并发或失联的旧监督器持过期代际 `generation=1` 试图覆盖已推进至 `generation=2` 的 `head.json` 时，确定性抛出 `CAS_GENERATION_CONFLICT` 阻断回退污染），完成 `pilot-20261206-r2`（`n=8` 配对事件）与 `confirm-20261206-r2`（`n=30` 配对事件）：

- **`C_attested_staging_atomic_promote vs A_post_merge_double_compile`**：
  - `wall_ms` 中位相对变化：**`-49.25%`**（95% CI `[-49.5885%, -48.8904%]`，满足 `<= -35.0%` 门禁）；
- **`D_fork_quarantine_clean_merge_rebuild vs A_post_merge_double_compile`**：
  - `wall_ms` 中位相对变化：**`+0.85%`**（95% CI `[-0.2628%, +1.4631%]`，满足 `<= +10.0%` 护栏）。
