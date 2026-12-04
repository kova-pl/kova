# ADR-N-03：函数与泛型实例产物粒度、稳定逻辑身份与 ABI 形态泛型等价合并裁决（KOV-360）

- **状态**：`Adopted`（确认实验通过：`B_logical_fn_pack_abi_gec_cas` 采纳为默认粒度与身份协议；`C_loose_per_fn_object` 与 `D_bounded_extractable_region` 否决）
- **关联工单**：Linear `KOV-360`（`N-03`） · 联动 `KOV-24`（RFC-0015 `#104`）、`KOV-362`（`N-06`）
- **基线快照**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 核心架构裁决

1. **稳定逻辑身份（`LogicalFunctionId`）与内容哈希物理正交**：
   - `LogicalFunctionId = H(pkg_id, nominal_symbol_path, role_tag, abi_shape_fp)`，完全剥离源码行号与函数体内容哈希，插入注释或上下移动声明时逻辑身份 `100%` 稳定。
   - 匿名闭包采用 `(parent_logical_id, ast_preorder_ordinal, capture_layout_fp)` 编码；一旦同作用域复制产生歧义立即保守降级强制重编，实现 `0` 误命中。
   - 相互递归泛型函数组通过 **Tarjan SCC** 提取强连通分量并以逻辑符号 + ABI 指纹打破内容哈希死循环；任一成员函数体变动均使整个 SCC 动作键确定性失效。
2. **ABI 形态泛型等价合并（GEC）+ 取地址安全 Thunk + 跨包单态化 CAS**：
   - 基于 `(size, align, reg_class, niche_mask, drop_glue_sym, surface_nominal_if_reflected)` 计算形态指纹：`24` 个泛型实例收敛为 `9` 个唯一代码生成单元（缩减 **`62.5%`**）。
   - 包含 `type_name[T]()` 表面反射或异构 `drop_glue` 的特化 `100%` 自动隔离；已取函数指针的同构泛型通过零栈帧安全 Thunk 严格保持 `&fn_a != &fn_b`（x86_64 实测退出码 `0`）。
3. **物理容器选型：采纳 `B`（逻辑函数动作 + 物理 Pack），否决 `C`（散装 `.o`）与 `D`（局部 Region）**：
   - 确认实验（`confirm-20261204-r1`，每负载 `15` 会话 × `2` 配对事件 = `30` 对样本）：
     - **单包私有函数编辑（`N03-private-fn-edit-16pkg`）**：`B` 相对整包 `A` 墙钟耗时下降 **`-43.56%`**（95% CI `[-43.86%, -41.54%]`），写入字节下降 **`-97.33%`**，峰值 RSS 下降 **`-57.14%`**。
     - **跨包 24 泛型实例复用（`N03-cross-pkg-generic-cas-24inst`）**：`B` 相对 `A` 墙钟耗时下降 **`-20.64%`**（95% CI `[-23.26%, -17.29%]`），写入字节下降 **`-90.00%`**。
     - **16 包全冷构建护栏（`N03-cold-build-inode-guardrail`）**：`B` 不仅未退化，反而因跨包泛型合并减少重复编译提速 **`-19.93%`** 且仅占 `17` 个 Pack inode；而散装每函数 `.o`（`C`）暴涨至 `384` 个 inode、冷构建退化 **`+50.14%`**，局部 Region（`D`）冷构建退化 **`+4598.43%`**。
