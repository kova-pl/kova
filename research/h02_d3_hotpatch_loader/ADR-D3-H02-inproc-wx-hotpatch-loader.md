# ADR-D3/H-02：同 ABI 原生 ELF64 进程内 `W^X` 热补丁装载与 `dlopen` 延迟对照（`KOV-345`）

- **状态**：`Adopted`（研究层采纳「原生 ELF64 `.o` 直出 + 宿主进程内 `W^X` 14B 跳转岛重定位装载」方案：单函数热更新生效延迟压至 `0.27 ms`，较 `clang -shared + dlopen` 提速 `-99.65%`；不自动开启 `v0.5.1` 默认热重载开关）
- **关联工单**：`KOV-345`（`D3` / 关联 `KOV-370` `H-02`）
- **关联设计文档**：`02`、`03`（函数级热更新、UI 状态保持与有界回收设计）、`05 §7`、`07`、`08`
- **基线源码修订**：`jihuayu/keel @ 8bea5cd6179acd7510cce291e7e3dad055606f1b`

## 1. 背景与阶段 A 状态连续性及 ABI 防护门禁（`abi_guard_and_patch_report.json`）

`research/h02_d3_hotpatch_loader/run_h02_d3_experiment.py` 将 `N-06`（`KOV-362`）产出的零依赖标准 ELF64 `.o` 与 C++20 常驻有状态宿主连接成端到端闭环，通过全部阶段 A 正确性门禁：

1. **内存态 `UiStateRoot` 无损跨越热更新纪元**：初始 `counter = 1000` $\rightarrow$ 加载第 1 代补丁（倍率 `2`）更新为 `1110` $\rightarrow$ 原地热替换第 2 代补丁（倍率 `10`）在保留 `1110` 基础上更新为 **`1260`**，旧 `CodeUnit` 页经 `munmap` 干净回收。
2. **严格 `W^X` 页权限与 `±2 GiB` 远跳重定位岛**：先映射 `PROT_READ | PROT_WRITE` 写入 `.text` 并在同页生成 14 字节 `FF 25 00 00 00 00 <abs64>` 间接跳转桩消化 `R_X86_64_PLT32`/`PC32`，随后 `mprotect(PROT_READ | PROT_EXEC)` 封口，全生命周期不存在 `PROT_WRITE | PROT_EXEC` 共存页。
3. **不兼容 ABI 变更确定性拦截**：注入参数/返回布局变化的 `abi_signature_hash`，装载器立即返回 `ABI_SIGNATURE_MISMATCH_REQUIRES_FULL_REBUILD`，当前活跃纪元与 `counter = 1260` 毫发无损。

## 2. `confirm-20261204-r1` 单函数热更新生效延迟实测（`n=30` 配对事件）

| 候选方案 | 中位生效延迟 (`edit -> active`) | 相对 `A` (`dlopen`) 变化 (`95% CI`) | 补丁写出字节 `os_write_bytes` |
| :--- | :---: | :---: | :---: |
| `A_clang_dlopen_shared_lib`（`clang++ -shared -fPIC` + `dlopen`） | `77.15 ms` | 基线 | `15,360 B` |
| **`B_native_elf64_inproc_wx_loader`**（原生 ELF64 `.o` + 进程内 `W^X` 装载） | **`0.2712 ms`**（**`271 µs`**） | **`-99.65%`** (`[-99.66%, -99.63%]`, **`-76.88 ms`**) | **`792 B`** (**`-94.84%`**) |
| `C_full_relink_restart_snapshot`（重编 + 可执行重链 + 快照恢复） | `79.08 ms` | `+2.52%` (`[+1.49%, +3.36%]`) | `15,960 B` (`+3.91%`) |

## 3. 裁决结论

**采纳 `B_native_elf64_inproc_wx_loader`**：省去外部编译器进程与动态链接器建 `.so` 的固定税后，单函数 UI 热重载从约 `77 ms` 骤降至 **`0.27 ms`（快 `284` 倍）**，与 `H-01`（显式 `DevCtx` 分派）和 `H-04`（两层寿命分离 + `CodeUnit`/SCC 回收）完整拼齐了亚毫秒级有状态热更新底座。
