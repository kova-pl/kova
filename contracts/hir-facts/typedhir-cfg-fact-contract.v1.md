# 最小 TypedHIR / CFG 事实消费契约与覆盖清单（KOV-324）

## 1. 定位与边界

- **唯一生产者**：直接只读消费 `compiler/hir.keel` 与 `compiler/hir_cfg.keel` 的强类型表示，绝不新建第二套平行 IR，绝不修改 `KOV-190` 正在收尾的词法/语法文件，且 **0 C/C++ 改动**。
- **跨包 CAS / `bmeta` 稳定身份铁律**：所有持久化或跨包查询键必须使用逻辑身份 `StableItemIdentity(package_path, item_kind, canonical_name, signature_digest_hex, ir_schema_version)` 与 `StableLocalIdentity(owner_item_key, scope_ordinal, decl_ordinal)`，**严禁将进程内 Arena 地址或临时数组槽号写入缓存指纹**（`KFCT0003`）。
- **双门分离**：
  - `consumer_can_start = true`：授权 `KOV-696`（Web C2 原生 ESM 发射）、`KOV-92/97/283/284/289` 对清单内精确覆盖子集开工；
  - `capability_ready_for_release = false`：未列入清单的 `dyn Trait`、`UnsafeCell`、未知间接回调统一返回 `UnknownConservative` 并保守拒绝（`KFCT0001`），严禁回退扫描源码 token 猜测语义，且一旦产生外部可观测副作用严禁中途切换执行路径重跑（`KFCT0005`）。
