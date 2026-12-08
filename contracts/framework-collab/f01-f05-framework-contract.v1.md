# C10：五项框架协同实验（F01–F05）与 SWM 四格采纳边界正式合同（KOV-1197–KOV-1202）

- **关联工单**：`KOV-1197`（`F01`）、`KOV-1198`（`F02`）、`KOV-1199`（`F03`）、`KOV-1200`（`F04`）、`KOV-1201`（`F05`）、`KOV-1202`（四格综合裁决）、`KOV-1196`（共用协议）
- **固定基线 SHA**：`ad43a1fac8a3c14cd6da97e3c22d12a809aa9e7a`
- **隔离构建命名空间**：`.keel-cache/exp-r10-framework-collab`
- **对齐真实框架仓**：`kova-pl/ui`、`kova-pl/data`、`kova-pl/examples`（`02-admin-service`、`03-ai-gateway`、`05-ops-console-ui`）

## 1. 五项框架实验逐项对照裁决（F01–F05）

| 实验编号 | 研究问题 | 拒绝方案（高 C 类非局部推理税） | 正式采用合同（0 跳签名局部可判定） | 诊断码（D3 级） |
| :--- | :--- | :--- | :--- | :--- |
| **F01 依赖与请求上下文** (`KOV-1197`) | 服务依赖与请求级租户/追踪如何传递 | 全局单例连接池 / 动态无签名隐式 `context.get` | 长生命周期能力走显式 `App` 结构体字段；请求必需身份走词法静态 `= @context`（`E0972`）；横切追踪走 `task.Local`；禁止处理器访问环境全局 I/O | **`E0990`** |
| **F02 事务与资源提交边界** (`KOV-1198`) | 数据库事务与文件原子写如何防悬挂副作用 | 手写 `begin/commit/rollback` 或在未提交事务内异步派发外部副作用 | 统一采用非逃逸闭包 `db.in_tx(\|mut tx: DbTx\| -> Result[T, E])`（复用 `C4` `E0943`）；`Err` 自动回滚，且**严禁在 `in_tx` 闭包内调用 `spawn_detached` 派发不可回滚外部动作** | **`E0991`** |
| **F03 协议解码与错误出口** (`KOV-1199`) | HTTP/RPC 入参解码、校验与闭合错误映射 | 无上限反序列化 + 内部层随意 `catch` 吞错 | 入参解码必须显式带 `max_bytes` 预算与泛型锚点 `req.decode_json[T](max_bytes: ...)`；内部保持闭合错误并集，仅 `@error_boundary` 出口统一映射 HTTP/gRPC 状态码 | **`E0992`**（联动 `E0971`/`E0977`） |
| **F04 结构化并发与对冲取消** (`KOV-1200`) | `task.race` / `TaskScope` 与后台脱钩任务边界 | 默认无主协程或捕获请求栈借用的后台任务 | 默认使用 `TaskScope` / `task.race`（享受 `C5` 取消静默屏障）；`Supervisor.spawn_detached` 必须显式传入 `Supervisor` 能力且**只允许捕获 `Owned` / `SharedBuffer` 值** | **`E0993`** |
| **F05 响应式 UI 与 AgentBridge** (`KOV-1201`) | UI 组件树投影、局部状态修改与 Agent 操控策略 | 双向可变 Widget 引用 / 无安全分级的符号桥接 | 视图函数固定为只读 `bind[ViewProps]` -> `ViewNode` 单向投影；状态修改统一经 `EntityStore.modify` 触发 `Rx.selected` O(1) 刷新；敏感字段与破坏性按钮强制声明 `AgentPolicy` | **`E0994`** |

## 2. KOV-1202 四格采纳边界（语言 × 框架 × 诊断 × SWM 分工）

结合已独立验签的 `KOV-1159`（`MVS-E01`）、`KOV-1162`（`MVS-E04`）、`KOV-1165`（`MVS-E07`）、`KOV-1166`（`MVS-E08`）、`KOV-1167`（`MVS-E09`）Codex CLI 双模型实测轨迹，冻结四层分工边界：
1. **进语言核心（`C0`–`C9`）**：仅保留无法由库表达的安全不变量（只读 `bind[T]`、受封内存模态与 `SharedBuffer`、非逃逸可变闭包 `E0943`、跨挂起持锁拦截 `E0975`、`.bmeta` 借用/分配/挂起摘要）。
2. **留框架标准库（`C10` `F01`–`F05`）**：`db.in_tx`、`req.decode_json[T](max_bytes)`、`Supervisor.spawn_detached`、`AgentBridge` + `AgentPolicy` 全部通过普通标准库类型 + 上述 5 条边界检查实现，**不增加任何框架专用关键字或宏魔法**。
3. **进编译器诊断协议（`D3` 强制标准）**：所有 `E0930`–`E0994` 诊断必须携带「违反的 HIR 事实 + 反例 + 单一预核验最小修复建议」（`KOV-1162` 实测可将推理模型思维链税降低 `92.3x`、小模型首轮修复率提升至 `100%`）。
4. **留 SWM 宿主调度（`PSC-04`）**：由架构模型（Sol）在 `L1` 0-跳完备签名层冻结接口契约，由快速执行模型（Flash/Luna）在单模块内按局部机械契约填空，外部挂载 `kova-validation` 留出集黑盒验收。
