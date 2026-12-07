# ADR-MVS-E01：MVS 与引用语义跨语言任务基准（8 类负载与防泄露 Held-Out 协议）

- **关联工单**：`KOV-1159` (`[MVS-E01] 研究｜建立 MVS 与引用语义的跨语言任务基准`)
- **所属项目**：`P-KOV-130` (`Kova MVS Research — Agent Engineering Evaluation`)
- **固定基线 SHA**：`124ce21dfb9fdcc7d0691e55cac282e20a47c7eb`
- **研究结论状态**：`Adopt`（作为跨语言与消融实验的标准任务夹具库）

## 1. 背景与目标

建立覆盖 `HTTP`、`LRU`、`IR`、`ECS`、`AsyncServer`、`PersistentDS`、`UIState` 与 `CRUD` 八类核心工程场景的等价业务规格，确保：
1. **公开任务描述（Public Spec）与留出测试变体（Held-Out Perturbation）严格隔离**，防止模型依赖记忆或过拟合公开测试向量；
2. **显式分离业务本质复杂性（D 类）与语言附加复杂性（A/B/C 类）**，并明确排除不可比的不安全/非等价写法（如无生命周期保障的 C++ `std::string_view`、无结构化取消排空的野协程、或依赖第三方反射 ORM 的实现）。

## 2. 基准验证结果

- 8 类负载均通过 SHA-256 哈希隔离与关键词防泄露校验（`all_held_out_isolated = true`）；
- 独立 Oracle 对正例参考实现通过率 `100%`，对过拟合公开样例及共享引用别名篡改负例拦截率 `100%`；
- 在保持业务本质复杂性恒定（`mean_essential_domain_D = 3.5`）的条件下，量化了各语言模态的平均非局部 C 类推理负担（`kova_mvs = 0.0` vs. `swift_cow = 1.375`、`go_ref_gc = 1.625`、`rust_borrow = 2.25`）。
