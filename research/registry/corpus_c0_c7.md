# Kovar 研究共同语料（C0–C7）与编辑轨迹登记表（E0 第 3 步）

本表将 Kovar 生态真实仓库与确定性生成器映射至 [05 研究协议 §4](https://linear.app/jihuayu/document/05研究参考证据边界与实验登记-a476af4e6353) 定义的 `C0–C7` 数据集分层，明确标记 **真实（`real`）/ 生成（`generated`）**、**训练（`train`）/ 验证（`validation`）/ 留出（`holdout`）/ 正确性基准（`correctness_oracle`）** 及当前可用状态。机器可读权威源见 `research/registry/corpus_c0_c7.json`。

## 1. C0–C7 语料映射总表

| 层级 | 语料 ID | 仓库与固定 SHA | 路径 / 组成规模 | 来源性质 | 划分角色 | 当前可用状态与前置说明 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **C0**<br>语义/ABI夹具 | `C0-real-abi-sema-fixtures` | `jihuayu/keel`<br>`8bea5cd6179a` | `examples/{comprehensive_feature_test,ffi_demo,dyn_trait_demo}.keel` + `tests/test_{llvm_ir_contracts,cgu_codegen,dwarf_debug}.cpp` | **`real`** | `correctness_oracle` | 源码就绪；完整运行依赖宿主安装 LLVM 23+ |
| **C1**<br>小工程 | `C1-real-multifile-app` | `jihuayu/keel`<br>`8bea5cd6179a` | `examples/multifile_app/{main,model,pricing}.keel`（3 文件，约 95 LOC） | **`real`** | **`train`** | **就绪（E0 首批真实小工程基线）** |
| **C1**<br>小工程 | `C1-real-backend-service` | `jihuayu/keel`<br>`8bea5cd6179a` | `examples/backend_service/main.keel`（8.3 KB） | **`real`** | **`validation`** | **就绪** |
| **C1**<br>小工程 | `C1-real-safe-pack-cli` | `jihuayu/kovar-example`<br>`c06d8561a1b3` | `04-safe-pack-cli/{mod.kova,src/*.kova,tests}`（约 11 KB） | **`real`** | **`holdout`** | 源码就绪；构建需合流 `KOV-18`（`mod.kova`）与 v0.4.2 语法 |
| **C2**<br>多模块工程 | `C2-real-kovar-example-ws` | `jihuayu/kovar-example`<br>`c06d8561a1b3` | 根 `mod.kova` + 5 成员工程（`01`..`05`，含共享依赖声明） | **`real`** | **`holdout`** | **E0 首批登记真实多包工程（留出集）**；需 `KOV-18` `mod.kova` 合流后直接跑 `keelc` |
| **C2**<br>多模块工程 | `C2-real-ecosystem-packages` | `keel-script@97190393`<br>`keel-text@eee3030b`<br>`keel-data@31b15ceb` | 三个真实生态多模块库（`keel-data` 固定为跨仓留出集） | **`real`** | `train` / `holdout` | 源码就绪；跨项目共享依赖（S-01 / S-02）输入 |
| **C2**<br>多模块工程 | `C2-gen-diamond-20pkg` | `jihuayu/keel`<br>`8bea5cd6179a` | `scripts/bench_incremental_monorepo.py --packages 20`（`keel.mod` 分层钻石依赖） | **`generated`** | **`train`** | **就绪（兼容 `main@8bea5cd6` 清单语法，单独归表不混入 `real`）** |
| **C3**<br>大型及压力 | `C3-real-stdlib-full` | `jihuayu/keel`<br>`8bea5cd6179a` | `std/**` 全量核心标准库模块树 | **`real`** | **`validation`** | **就绪**（与生成压力集分列报告） |
| **C3**<br>大型及压力 | `C3-gen-monorepo-50pkg` | `jihuayu/keel`<br>`8bea5cd6179a` | `benchmarks/b10_monorepo_incremental`（50–200 包，`seed=101` 训练 / `seed=202` 留出） | **`generated`** | `train` / `holdout` | **就绪**（仅测图规模/inode/内存边界，不替代真实工程） |
| **C4**<br>编译器自举 | `C4-real-stage1-selfhost` | `jihuayu/keel`<br>`8bea5cd6179a`（及 Swarm `8340c9a4`） | `stage1/*.keel`（47 文件，1.63 MB）+ `bootstrap/stage1_seed.kir` + `src/runtime/*.c` | **`real`** | **`holdout`** | **就绪**（远端可读 `8bea5cd6`；L2 扩展在 Swarm 泳道 `8340c9a4`） |
| **C5**<br>真实UI | `C5-real-ui-ops-console` | `kovar-example@c06d8561`<br>`keel-ui@b6f7b270` | `05-ops-console-ui`（训练）+ `keel-ui` `KOV-177/178` 组件库（留出） | **`real`** | `train` / `holdout` | **部分就绪**：静态组件/状态源码已齐备；热更新五时点采集待 `H0–H2` 适配器接入 |
| **C6**<br>CI重放 | `C6-real-ci-replay` | `keel@8bea5cd6`<br>`kovar-benchmarks@2277df8d` | `.github/workflows/{ci,release}.yml` + `configs/{matrix,toolchains.lock}.json` | **`real`** | **`holdout`** | **本机清单就绪**；远程 AC/CAS 服务端待 `R2` 原型阶段接入 |
| **C7**<br>故障与平台 | `C7-gen-fault-and-platform` | `jihuayu/keel`<br>`feat/kov-348` | `research/harness/e0_pilot_runner.py` + 各卡注入夹具（`seed=20261204`） | **`generated`** | `correctness_oracle` | **E0 试点已启用基础故障分类夹具**，各存储/远程研究卡按需扩展 |

## 2. 防数据泄漏与分集铁律（05 §4.1–§4.3）

1. **禁止混表平均**：任何报告必须将 `origin_kind = "real"` 与 `origin_kind = "generated"` 分开列示；生成压力集跑赢不能写成“真实工程提速”。
2. **禁止留出集调参**：启发式参数（如 pack 封口大小、LRU/S3-FIFO 晋升权重、CGU 合并阈值、PGO profile）只准读取 `train` 与 `validation`；`holdout`（`C1-real-safe-pack-cli`、`C2-real-kovar-example-ws`、`keel-data`、`C4-real-stage1-selfhost`、`C6-real-ci-replay`）仅在确认阶段（`confirm`）对已冻结配置运行。
3. **编辑轨迹分块独立**：`ET-01`..`ET-14` 编辑序列以独立启动会话 `session_id` 为最小统计重采样块，禁止将同一会话内的连续编辑视为独立同分布样本。
