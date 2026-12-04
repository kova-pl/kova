# C3 类型化安全值投影封闭原型与拒绝语料（KOV-388）

本目录包含 `KOV-388` 的封闭结构值可执行原型、正向夹具与 12 项对抗拒绝语料，用于在不修改编译器 IR 或生产运行时的前提下验证安全窄类型投影合同。

## 目录结构

- `prototype.py`：封闭结构（`48 B` 固定布局 `OrderCheckoutCtx`）投影校验器、非填零五态输出器（对齐 `KOV-386` `kov.runtime-result.v1`）、毒丸 Getter 哨兵（`GetterSentinel`）与 3 种 `entry / result / completion` 暂存配对策略基准。
- `fixtures.json`：密封字段描述符表、预算限额（`max_fields=8, max_depth=1, max_steps=16, max_copy_bytes_per_hit=64`）及完整/部分可用正向用例。
- `rejections.json`：覆盖已移动/销毁值、错误 `owner`、过期 `generation`、跨阶段谓词、嵌套敏感别名、敏感派生长度泄露、伪造 `offset`、无界容器、缺失字段、长度溢出、Getter 哨兵与 `OptimizedOut` 谓词依赖的 12 项负例语料。

## 运行与验证

```bash
python3 experiments/obs_capture/c3_projection_contract/prototype.py
```

脚本内置强断言：
1. 正向 `complete` 与 `partial` 用例精确匹配，所有非 `Available` 字段绝不填零且必带 `reason_code`；
2. 全部 12 项负例 100% 返回 `completeness = "rejected"` 且对应预期错误码，`copied_bytes == 0`；
3. `getter_sentinel_invocations == 0`（任何触碰用户计算属性的企图在准入阶段即被拦截）。

> **诚实边界说明**：通过本封闭值原型仅证明协议、状态机与拒绝规则自洽，**不代表生产安全类型化投影已可用**；LLVM 优化后栈槽/寄存器真实存活期、并发内存序与析构语义证明留待 `KOV-398` 验收。
