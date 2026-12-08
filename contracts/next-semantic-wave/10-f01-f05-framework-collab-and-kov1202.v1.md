# C10：五项框架协同实验（F01–F05）与 SWM 四格采纳边界正式合同（KOV-1197–KOV-1202）

- **实验分支**：`exp/r10-f01-f05-framework-collab` @ `31f2d3537390cad239ee14610ad4aea2d8748baf`
- **隔离缓存**：`.keel-cache/exp-r10-framework-collab`
- **正式裁决**：
  - `F01` (`KOV-1197`)：长生命周期依赖走显式 `App` 结构体，请求必需身份走词法静态 `= @context`（`E0972`），处理器禁访问环境全局 I/O（**`E0990`**）；
  - `F02` (`KOV-1198`)：数据库事务统一走非逃逸闭包 `db.in_tx(|mut tx| ...)`，未提交事务内禁派发 `spawn_detached` 外部不可回滚动作（**`E0991`**）；
  - `F03` (`KOV-1199`)：协议解码强制显式 `max_bytes` 预算与类型锚点 `req.decode_json[T](max_bytes: ...)`（**`E0992`**），仅 `@error_boundary` 出口统一折叠闭合错误；
  - `F04` (`KOV-1200`)：默认 `TaskScope` / `task.race` 结构化并发，`Supervisor.spawn_detached` 仅允许捕获 `Owned` / `SharedBuffer` 值（**`E0993`**）；
  - `F05` (`KOV-1201`)：UI 视图固定为只读 `bind[T] -> ViewNode` 单向投影 + `EntityStore.modify` 状态变更，敏感字段与破坏性动作强制标注 `AgentPolicy`（**`E0994`**）；
  - `KOV-1202` 综合边界：零框架专用关键字或宏魔法；所有 `E0930`–`E0997` 编译器错误强制采用 `D3_VERIFIED_MINIMAL_REPAIR_HINT` 三段结构。
