# ADR-F-10：函数级跨 Worktree 缓存、归一化 CFG Early Cutoff 与索引粒度权衡（`KOV-357`）

- **状态**：`Inconclusive`（`G1`–`G6` 全部缓存不变量零误命中通过；`C` 紧凑包级函数表实现 `-69.69%` 耗时下降，距预注册 `-70.0%` 仅差 `0.31` 个百分点，严守 `05 §7` 登记为 `inconclusive` 并揭示全表重写写放大问题，推荐结合 `F-04` 增量追加日志落盘）
- **关联工单**：`KOV-357`（`F-10`）
- **关联设计文档**：`01`（共享语义、缓存身份与编译资源基础设计）、`02`、`05 §7`、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 六项缓存正确性与 Early Cutoff 门禁（`function_cache_oracle_report.json`）

`research/f10_function_cache_cutoff/run_f10_experiment.py` 在 128 函数模块上验证了路径虚拟化 `LogicalItemId`（`/keel-ws/<rel>::<fn>`）与三层分离摘要（`abi_hash` / `callee_deps_hash` / `normalized_cfg_hash` 独立于行号 `line_base`）：

1. **`G1` 跨 Worktree 零重编**：不同物理目录 `/worktree_beta_different_dir` 命中 `128 / 128`，重编数为 `0`。
2. **`G2` 私有函数体单点隔离**：修改 `fn_007` 正文仅触发 `1` 次 `MISS_BODY_CFG_CHANGED`，其余 `127` 函数零重编。
3. **`G3` 导出 ABI 变更精确传播**：修改 `fn_000` 返回类型为 `Triple24_sret`，精确重编自身与 `4` 个直接调用方（共 `5` 个），其余 `123` 个无关函数免重编。
4. **`G4` 注释/空行偏移 Early Cutoff**：文件头部插入 25 行注释导致全文件行号平移，归一化 CFG 摘要命中 `HIT_CFG_EARLY_CUTOFF_LINE_SHIFT_ONLY`，机器码重编数为 **`0`**。
5. **`G5` 编译开关切换零误命中**与 **`G6` CAS 损坏自愈**：均 100% 准确分类并恢复，`false_cache_hits == 0`。

## 2. `r1` 与 `r2` 配对实测发现：索引系统调用与写放大对偶瓶颈

| 候选方案（相对 8 分片 LLVM CGU 缓存 `A`） | `confirm-r2` `wall_ms` 变化 (`95% CI`) | `os_write_bytes` 变化 | 核心瓶颈诊断 |
| :--- | :---: | :---: | :--- |
| `B_loose_per_fn_index_cutoff`（每函数 1 个索引小文件） | **`-59.46%`** (`[-60.77%, -56.70%]`) | **`-72.60%`** (`-1,696 B`) | 读盘受限于 128 次独立 `open/read` 系统调用开销 |
| **`C_package_compact_fn_table_cutoff`**（单包紧凑索引表） | **`-69.69%`** (`[-70.13%, -68.26%]`) | **`+2306.21%`** (`+53,873 B`) | 1 次读取将耗时压低近 70%，但单函数改动重写整张 `54 KiB` JSON 表产生写放大 |

## 3. 架构结论

严守 `05 §7` 将 `-69.69%`（差 `0.31%` 达 `-70.0%`）如实记为 `inconclusive`。实验揭示了关键工程铁律：**函数级缓存绝不能按每函数一个松散索引文件存放（`B` 慢于系统调用），也绝不能每次改单函数就全量重写整包 JSON 表（`C` 写放大 `+53 KiB`），必须采用「内存常驻/单包紧凑二进制表 + `F-04` 追加式单条目 delta 日志」组合**。
