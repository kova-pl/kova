# ADR-R-24：远程小对象聚合、Range 读取与放大成本裁决

- **关联工单**：`KOV-381`（对应研究卡：`R-24`）
- **绑定设计版本**：`04-release-llvm-cache#R-24` / `05-research-protocol#7 @ 2026-12-06`
- **实验修订号**：`r1`
- **四态裁决**：`adopted`（小对象传输采用 `C_locality_grouped_bundle_range`：按包局部性排序不可变传输 bundle + HTTP 206 Range 稀疏读取，放大比 > 4x 自动回退散装 `A`）
- **证据目录**：`research/runs/R-24/confirm-20261206-r1/`

## 1. 放大率与成员故障隔离实测

- **稀疏读取字节放大率**：局部性 10% 成员读取实测线上传输/有效载荷比值为 **`0.0368x`**（远低于 `<= 4.0x` 硬上限）；单成员位翻转损坏仅触发该成员散装回退，兄弟成员 100% 正常校验通过。
- **Confirm 30 配对样本（真实 HTTP/1.1 206 Range 服务）**：
  - `C_locality_grouped_bundle_range` vs `A_loose_blobs_http_get`：HTTP 请求数从 8 次降至 2 次（`-75%`），含摊销打包全账 `wall_ms` 中位变化 **`-72.4797%`**（95% CI `[-74.2967, -71.3683]`）。
  - 无局部性随机排列 `B_random_order_bundle_range` 因跨度超过 4x 触发散装回退保护，中位变化 `-72.1684%`，证明**局部性分组是传输 bundle 成立的关键前提**。
