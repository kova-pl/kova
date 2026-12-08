# 正式语言合同 C7：语法与局部可读性八项实验裁决（`S01`–`S08` · v1.0）

- **合同编号**：`kova.contract.t1-syntax-ergonomics.v1`
- **关联专题与工单**：PSC 02 `T1` · `P-KOV-136`（`KOV-1196`, `KOV-1203`–`KOV-1210`）
- **核心原则**：**零冗余语法膨胀**——凡可由 `.bmeta` 签名卡片 + LSP Inlay + 主线已合入正交语法（带默认值结构体、`while let Some(x) = try ...`、`builtin.truncate/bitcast/try_to`）解决的问题，绝不引入第二套表面语法；仅在会引发静默错编译或吞错误的交接边界施加确定性编译检查（`E0971`–`E0977`、`W0970`、`W0974`）。

## 八项语法子专题逐项正式裁决

| 编号与工单 | 语法决策问题 | 正式裁决状态 | 精确语言/工具链规范与诊断码 |
| :--- | :--- | :--- | :--- |
| **S01**（`KOV-1203`） | 方法调用点要不要标出借用、`mut self` 和 `move self` | **Reject 调用点强制语法 / Adopt 工具与签名卡投影（`W0970`）** | 保持 `builder.try_push(x)` 与 `builder.finish()` 简洁语法；由 `.bmeta` + `tools/lsp/inlay` 与 Agent 签名卡展示 `[mut self]` / `[move self]`，丢弃状态型纯返回值报 `W0970` |
| **S02**（`KOV-1204`） | 闭合错误并集演化时，何处允许 `catch` 统一兜底 | **Adopt 受限边界兜底（`E0971`）** | 中间层对闭合错误并集 `A \| B` 禁止匿名 `catch { default }` 或通配 `_ =>` 吞掉新增错误变体与重试载荷（报 **`E0971`**）；仅显式标注 `@error_boundary` 的顶层/展示入口允许统一兜底 |
| **S03**（`KOV-1205`） | 必需上下文与可选上下文怎样在签名表达 | **Adopt 双轨分离（`E0972`）** | 可选观测键（`TRACE_SPAN`）保留 `context.get(KEY) -> Option[T]`；必需业务键（`TENANT`）须在签名声明 `uses(TENANT)`（或显式传参），未绑定调用静态报 **`E0972`** |
| **S04**（`KOV-1206`） | 数值转换怎样区分检查、截断与位重解释 | **Adopt 四分显式转换（`E0973`）** | 禁止有损或跨符号 `(x as T)`（报 **`E0973`**）；统一为无损拓宽 `builtin.to[T](x)`、受检窄化 `x.try_to[T]()`、截断低位 `builtin.truncate[T](x)`、等宽位重解释 `builtin.bitcast[T](x)` |
| **S05**（`KOV-1207`） | 同类型参数防误传要具名实参还是配置结构体 | **Reject 通用函数具名实参 / Adopt 默认值配置结构体（`W0974`）** | 复用主线结构体字段默认值（`RetryPolicy { max_attempts: 3, base_ms: 100, max_ms: 5000 }`），避免形参改名破坏 SemVer；连续 `>=3` 个同原始类型参数的 `pub fn` 发 **`W0974`** |
| **S06**（`KOV-1208`） | 无 `await` 直接式异步在哪里显示可能挂起 | **Reject `await` 染色 / Adopt `.bmeta` 三态挂起事实 + 临界区门禁（`E0975`）** | `.bmeta` 导出 `{NoSuspendProven \| MaySuspend \| UnknownDynSuspend}`；持同步锁或 `EntityStore` 活跃槽位租约跨越非 `NoSuspendProven` 调用点直接报 **`E0975`** |
| **S07**（`KOV-1209`） | `Result[Option[T], E]` 哪种解构写法最可靠 | **Reject 新语法糖 / Adopt `while let Some(x) = try next()`（`E0976`）** | 主线既有 `while let` + `try` 组合完美分离 `Err` 传播、`Ok(None)` 结束与 `Ok(Some)` 取值；跳过错误用三分支 `match`；静默折叠为 `None` 吞错误报 **`E0976`** |
| **S08**（`KOV-1210`） | 泛型类型参数应在哪些交接边界显式写出 | **Adopt 三类交接边界显式锚点（`E0977`）** | 内部保留推导；仅在 ① 仅靠返回类型决定的编解码/列挂载、② 位宽敏感数值转换、③ 无值实参约束的跨包 `pub` 回调三处强制显式 `[T]`（缺失报 **`E0977`**） |
