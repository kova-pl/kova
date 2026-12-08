# 正式语言合同 C9：源码能力基线（PSC-01）、三级可执行架构契约（PSC-03）、局部效应屏蔽与形式化契约收口（v1.0）

- **合同编号**：`kova.contract.effects-arch-fv.v1`
- **关联专题与工单**：PSC 02 `G0 / G1 / T2 / T8` · `KOV-1246`（PSC-01）、`KOV-1259`（PSC-03，解除 `KOV-1307` 前置设计阻塞）、`KOV-308`（局部效应屏蔽）、`KOV-905`（RFC-0022 收口）
- **裁决状态**：**Adopt**

## 1. PSC-01 真实主线能力盘点（`KOV-1246` @ `ad43a1f`）

完整 12 项源码实测映射冻结于 `psc01-capability-audit.kov1246.v1.json`，逐项区分 `Supported`、`Partial` 与 `Unsupported_Suspended_E0800`，不将历史设计卡当作已实现。

## 2. PSC-03 三级契约分类与可执行架构门禁（`KOV-1259` · `E0985`–`E0986`）

- **第一级：强制语义效应**（`@pure`、`@no_alloc`、`@no_suspend`、`uses(KEY)`）——`.bmeta` 跨包传递检查，`Unknown` 一律报错闭合；
- **第二级：可验证优化事实**（范围、对齐、不相交、位有效、冻结保活）——须持有静态证明或受检运行期 Witness 方可授权 `LiaMvsContract`；
- **第三级：可忽略优化提示**（`@inline`、`@cold`、`@likely`）——**剥离后程序语义与安全边界必须 100% 不变**，严禁凭第三级提示生成免验界或无别名假设（违反报 **`E0985`**）；受限纯核心层违规调用隐藏 FFI / 宿主回调报 **`E0986`**。

## 3. T8 局部 Scratch 效应屏蔽最小可证明子集（`KOV-308` · `E0987`）

- 仅当函数在内部新建私有 `ScratchArena` 或局部栈缓冲且无任何引用/闭包逃逸、无析构 I/O、无时钟/可变上下文读取时，可将局部写屏蔽为外部 `NoExternalWrite`。
- **硬安全红线（`E0987`）**：`NoExternalWrite` **绝不等同于 `@no_alloc`、`@no_trap`、`@no_suspend`，也绝不授权跨内存配额/trap 边界的任意 CSE 外提**！

## 4. RFC-0022 两项遗留问题拍板与错误码冲突修正（`KOV-905` · `E0988`）

1. **错误码跨专项防撞修正**：主线源码扫描发现原草案候选码 `E0890` 已被 `stage1/bmeta_decode.keel:660`（`.bmeta` 版本/扩展不兼容）占用；现正式将契约子句（`@requires`/`@ensures`/`@loop_invariant`/`@decreases`/`@modifies`）内非 `@pure` 或可挂起调用定为**硬编译错误 `E0988`**。
2. **`@trusted` 边界 32 指令 `rt.obs` 探针策略**：未由 Lean 4 `kernel_checked` 核销的外部 FFI 假设生成 `<= 32` 条无回边标量探针（`fv3_obs_probe_bridge.keel`），在 `Debug/Test/Canary` 默认全开，在 `Release` 保留零分配异常环闩锁。
3. **三类 `view` 永久正交**：契约数学模型 `x.view()`、语言只读投影 `bind[T]`（`C1`）与 UI 组件 `@view fn` 互不替代。
