# LLVM bridge 职责台账

审计基线为 `17b9254c`，范围是 `src/codegen/` 下的九个文件。基线的 bridge
提供 ABI 声明和显式启用的 smoke stubs，默认种子和公开编译器走 `keel_codegen`。

本文用**阶段一**指接入 LLVM bridge ABI v1 的过渡阶段，用**阶段二**指 Keel 从
Typed KIR 在内存中直接发射 LLVM IR 并替代旧 lowering 的阶段。后者对应仓库去 C++ 路线图
中从 Typed KIR 到薄垫片的工作。 [LLVM bridge ABI v1](llvm_bridge.h) · [去 C++ 路线图](../../docs/design/stage0-retirement.md)

## 逐文件审计

### 1. [`llvm_backend.cpp`](../../src/codegen/llvm_backend.cpp)

- **现状与行为依据。** `KirDeserializer` 将文本 KIR 解成 `sema::TypePool`、`ir::IrModule`、位置表和契约。入口包括冷启动种子、公开编译器的 native/Wasm build 与 inspect、类型布局查询，以及宿主的分层 Wasm 和可观测性路径。 `LlvmLowerer::build` 负责目标相关物理类型与布局、函数和运行时 ABI、表达式与控制流、模态与清理、FFI 包装、DWARF 和 ABI 指纹。 `build_llvm_module` 再执行 Keel 特定的 stackless 改写、自定义优化和跟踪插桩，以及 LLVM coroutine 和常规优化管线。专用 pass 包括 O3 循环内联预算、整数溢出检查证明、context lookup 提升和选定聚合调用优化。 `compile_object_shard` 用同一 target machine 的 triple/DataLayout 发射对象和适用的 ELF Debug `.dwo`。 `link_kir_impl` 负责 CGU 分片、选择性物化、缓存、并行调度、临时产物、计时和链接。Native 可执行文件、共享库、静态归档、独立/分层 Wasm 和 release 符号旁车各有单独路径。调用与链接入口见 [旧 KIR ABI](../../include/keel/codegen/kir_backend.h)、[Stage-1 CLI](../../stage1/keelc_s1.keel)、[宿主 codegen](../../src/driver/host_codegen.inc)和[种子入口](../../bootstrap/boot_from_kir.c)。
- **目标与链接行为。** `create_target_machine` 保持 Darwin arm64 的 CPU/GlobalISel 设置、Wasm features 和分层 Wasm PIC。 `optimization_level` 区分 LLVM 优化管线与机器码优化级别，Os/Oz 用 O2 管线配函数属性。旧 native 链接选择 Mach-O/ELF/COFF，加入 SDK/CRT、runtime、平台 flags 及自链接依赖。旧 Wasm 链接按位宽、独立/分层、调试和 trace 选择入口、导出、PIC 与 strip 参数。
- **阶段一。** 把 target 初始化/选择、triple 与 DataLayout 查询、LLVM assembly 装载与验证、对象/可选 `.dwo` 发射和 embedded LLD 调用接入 bridge。默认种子和现有 KIR 入口仍由旧路径提供完整行为。KIR 兼容解析、类型与布局查询、IRBuilder lowering、DIBuilder、Keel 特定 passes、分片和缓存、instrumentation、归档、运行时/SDK/CRT 与自举响应文件发现、链接参数与导出策略、release 符号处理、运行程序和 inspect/C header 等服务，仍由旧后端或其宿主调用方提供。现有 `emit_llvm_ir` 已运行优化管线，接入时需保留每种入口的 pass 顺序和执行次数。若交接的是旧 `emit_llvm_ir` 的产物，文本已含优化结果，bridge 的 parse/verify 与机器码发射应接受它。
- **阶段二。** Keel Typed KIR 和文本发射器接管语言 lowering、物理布局策略与查询、运行时声明、DWARF 元数据和语言特定优化/插桩。Keel 构建及工具层接管 CGU/缓存、归档编排、链接输入与平台策略、符号产物发布及检查入口。由 caller 显式提供有序的 SDK/CRT/运行时输入。bridge 保有 LLVM 所需的目标和模块生命周期、LLVM 通用 passes、对象/旁车写入和平台 linker 调用。当前种子、自链接响应文件与宿主调用迁移并通过自举固定点验证后，旧文件与 KIR 主生产入口才具备退役条件。
- **所有权与销毁。** Parser 借用同步调用中的 KIR 字节，`TypePool` 先于引用它的 `IrModule` 创建，parser 在二者之前销毁。CGU worker 各自构造 backend、target machine、context 和 module，join 之后才释放共享的类型表、位置表、契约和分片。 `LlvmLowerer` 借用这些输入并创建 module、IRBuilder 和可选 DIBuilder。成功时先 finalize DIBuilder，转移 module，lowerer 的 builder 和借用缓存退出作用域，再运行 passes。验证失败时 DIBuilder 随 lowerer 先于其持有的 module 销毁，IRBuilder 成员随后析构。发射返回时先销毁发射 pass manager，再关闭对象/旁车流，随后销毁 module、context、target machine。 `KirLayoutQuery` 的销毁顺序为 lowerer、parser、context、module、TypePool，查询用的 target machine 是可换的线程局部缓存，构造时将 triple/layout 放进 module。旧 ABI 布局和计时字符串由各自的线程局部存储提供，同线程再次调用相应查询可改写。静态归档的 member 缓冲和 LLD 的 argv、诊断流是单次调用资源，产物随调用完成交给上层。
- **测试。** `keelc_cgu_codegen_tests` 验证位置和上下文槽对缓存键的影响、缓存冷热与执行、共享库分片和 Wasm CGU。 `keelc_llvm_perf_tests` 检查对象布局、优化和 Wasm32/64 行为，Wasm 执行取决于 Node 能力。 `keelc_scalar_diagnostics` 用 String 跨寄存器/栈和 u128 运算验证 Darwin 指令选择 ABI 的一致性。 `keelc_dwarf_debug_tests` 覆盖元数据与单对象/分片调试产物。 `keelc_ephemeral_probe_tests`、`keelc_obs_manifest_gov_tests`、`keelc_wasm_size_timings_tests` 覆盖插桩、证据及 Wasm 跟踪。 `keelc_bootstrap_dependencies`、`keelc_stage2_no_stage0` 和 [自举固定点脚本](../../scripts/verify_bootstrap.sh)约束冷启动与自链接路径。用例见 [CGU](../../tests/migrated_l3/test_cgu_codegen.py)、[LLVM 性能](../../tests/migrated_l3/test_llvm_perf.py)、[DWARF](../../tests/migrated_l3/test_dwarf_debug.py)。

### 2. [`llvm_stackless.cpp`](../../src/codegen/llvm_stackless.cpp)

- **现状与行为依据。** `analyze_module` 从直接调用和属性推导可挂起性。 `run_stackless_coro_lowering` 校验 `no_suspend`、为有显式挂起契约的函数生成 poll ABI，也按模式寻找可降级的 legacy spawn 根。它按模块顺序克隆并改写 yield、sleep、channel、Wasm chunk require、嵌套调用和 spawn，生成 slab/frame、完成结果槽、cleanup 及 Wasm poll 入口。显式契约的不可降级路径报错，legacy 根可以退回有栈实现。重定向后清除旧同步函数，发现残留引用或 LLVM 验证错误则失败。 `build_llvm_module` 随后运行 LLVM coroutine passes，并在请求时收集帧证据。
- **阶段一。** 保留 C++ 的效果推导与专用 LLVM IR 改写，含 legacy fallback、分层 Wasm 和观测帧来源。ABI v1 的 load/emit 没有传递这些 Keel options 的入口。走文本桥的调用方需在交接前完成适用的专用改写，旧后端仍为现有入口提供这项能力。
- **阶段二。** 在 Keel Typed KIR 计算 suspend/no-suspend、同步/异步边界、poll 签名、frame/slab 调用、嵌套与销毁路径，并由文本发射器生成对应的 LLVM coroutine intrinsics、入口和元数据。LLVM 的 CoroEarly/CoroSplit/CoroElide/CoroCleanup 仍由使用 LLVM 的管线执行。完成等价性验证后退役本文件。
- **所有权与销毁。** pass 同步可变借用 module。 `Analysis`、`Sink`、clone 映射和局部 builders 持有或索引该 module/context 中的节点，随本次调用退出。生成的函数、全局量和指令归 module，类型归 context。发生中途失败时调用方丢弃可能已改写的 module。运行期 frame 或 slab 由生成代码调用 `keel_async_*`、`keel_sl_*` 与 scheduler 管理，cleanup/destroy 遵循 [stackless 运行时 ABI](../../include/keel/runtime/rt_stackless.h)。
- **测试。** `keelc_stackless_coro_tests` 覆盖完成态槽重入、子 poll cleanup、运行对照、保守 fallback、取消及 scheduler 销毁。 `keelc_wasm_split_tests` 约束 `no_suspend` 切分诊断。启用 Node 时分层 Wasm 端到端用例覆盖实际加载/执行。见 [C ABI 与运行测试](../../tests/rt_c99/test_stackless_coro.c)、[切分测试](../../tests/migrated_l3/test_wasm_split.py)、[Wasm E2E](../../tests/wasm/test_wasm_ai_split_e2e.mjs)。

### 3. [`llvm_stackless.hpp`](../../src/codegen/llvm_stackless.hpp)

- **现状与行为依据。** `llvm_backend.cpp` 和 `llvm_stackless.cpp` 共用的内部 C++ 接口。定义 `keel.may_suspend`、`keel.no_suspend`、`keel_wasm_require_chunk`、`keel.coro.frame.origin`，声明效果推导和 lowering，供 `infer_wasm_chunk_effects`、`build_llvm_module` 与 frame evidence 使用。
- **阶段一。** 与专用 pass 一同保留，LLVM `Module&` 只在旧 C++ 后端调用点使用。新 C ABI 传递字节和 opaque CGU。
- **阶段二。** Keel 的效果分析、发射和证据消费方共享这些契约，仍有消费者的属性名或符号拼写保持兼容。随 C++ pass 和调用点退役此头。
- **所有权与销毁。** 常量为静态存储。两函数借用 `Module&`，推导函数按值返回拥有自身字符串的集合，lowering 的错误字符串由调用方持有。module 的销毁仍由调用方负责。
- **测试。** 由 `keelc_stackless_coro_tests` 验证 poll ABI 与 fallback，并由 `keelc_obs_manifest_gov_tests` 验证帧证据的消费者路径。现有测试通过行为观察此接口。

### 4. [`llvm_exports.inc`](../../src/codegen/llvm_exports.inc)

- **现状与行为依据。** `LlvmLowerer` 成员片段。 `c_abi_argument` 依据目标 triple、DataLayout 和逻辑字段到物理字段的偏移做 C ABI 分类，包括透明包装、标量扩展、AArch64 同质浮点聚合、Windows 直接/间接传递、SysV 寄存器预算及 Wasm 聚合。 `emit_c_export` 实现 `sret`/`byval`、对齐、可见性、Windows DLL 导出及 Wasm export name。 `emit_stage1_host_text_entry` 为宿主/自链接入口保留 C 字符串签名。
- **阶段一。** 旧 lowerer 仍分类并发射 wrapper。文本桥接收已具备目标签名、属性与可见性的 .ll。Keel 侧[头文件生成](../../stage1/driver_c_bindgen.keel)与[布局查询](../../stage1/target_layout.keel)仍需与对象 ABI 一致。
- **阶段二。** Keel 的目标布局和文本发射器接管 C ABI 分类及 wrapper，宿主入口签名和运行时 String 桥接随之迁移。LLVM/LLD 依据发射结果处理对象与导出符号。
- **所有权与销毁。** 分类向量是调用局部值，所引用的类型归 context，wrapper/指令归 module。封送产生的 `alloca` 随生成的函数调用结束而失效，间接参数及 `sret` 由 ABI 调用方提供，C 字符串入参经 `keel_str_value_borrow_cstr` 借用。返回地址取自已有 view，或由 `keel_str_value_address` 在当前内存域为内联文本分配副本。见 [String runtime](../../src/runtime/rt_types_core.c)。
- **测试。** `keelc_tooling_ffi_tests` 的 shared C ABI、原生指针所有权、C layout 诊断与 header/bindgen round trip，及 `keelc_cgu_codegen_tests` 的 host entry symbols 和共享库分片。macOS arm64 验收验证本机 ABI，SysV、Windows 及 Wasm 分支需要对应目标证据。见 [FFI 测试](../../tests/migrated_l3/test_tooling_ffi.py)。

### 5. [`llvm_evacuate.inc`](../../src/codegen/llvm_evacuate.inc)

- **现状与行为依据。** `emit_evacuate` 使用 `TypePool::contains_island_buffer`，在需要时切换到保存在 `evacuation_destinations_` 的外层 manager，正常路径 copy 后 pop。 `evacuate_value` 每类型在 module 内缓存 helper，先登记再生成子类型。 `evacuate_layout` 迁移 String/Bytes、容器、数组、记录、Option/Result 及带标签 payload。Vec 校验源/extent 及新分配，并复制元素后设置长度，tagged 分支仅迁移活动 payload。
- **阶段一。** 保留旧 `IrEvacuate` 路径与 manager/cleanup runtime ABI。现有 [Stage-1 evacuation](../../stage1/evacuation.keel)已承担部分语义判定与 KIR 展开，旧片段仍为进入该 lowerer 的 IR 提供发射。
- **阶段二。** Keel Typed KIR 承担跨岛规则、递归拷贝和控制流，文本发射器保留具体布局和运行时调用。现有 arena/island 运行时实现继续管理分配、pin/unpin 和释放。
- **所有权与销毁。** 片段借用 builder、当前函数、类型表和 manager 栈，helper 归 module，缓存随 lowerer 消失。生成程序的原数据归来源区域，复制结果由目标 manager 持有，应在来源清理后仍可读。正常路径恢复 manager，作用域清理顺序由外围 `LlvmLowerer` 的 cleanup lowering 和 runtime 决定。
- **测试。** [Stage-1 正向跨岛 fixture](../../tests/stage1_conformance/v1_hardening_s1_evacuate.keel)、[不可迁移值 E0905](../../tests/stage1_conformance/v1_hardening_s1_evacuate_value_e0905.keel)分别验证源区域销毁后的读取与编译期拒绝，已单独核对。 [DWU 044 的 Vec/容器用例](../../tests/dwu/044/evacuation_test.keel)提供额外见证，但基线公开编译器在 `std.collections.lru` 的 `HashMap.reset` 处报 E0201，尚未执行到迁移逻辑。 `keelc_runtime_tests` 检查 String/Bytes 复制到目标 island 的 runtime 原语。公开路径的这些结果无法单独证明旧 `IrEvacuate` 的所有 helper 分支，尤其是递归容器、错误分配和活动 payload 路径。见 [runtime 用例](../../tests/migrated_l3/test_runtime.py)。

### 6. [`llvm_mvs_alias.inc`](../../src/codegen/llvm_mvs_alias.inc)

- **现状与行为依据。** 实际编译的三个 inline helper 为不可变 vtable、vtable slot load 的 `invariant.load`/有依据的 `nonnull` 和按是否可能重叠选择的 memcpy/memmove。调用点是 `LlvmLowerer` 的 vtable、dyn call 及数组拷贝。其余参数契约、scoped slice alias、frozen island、bounded GEP、`nsw` 和 `ATTR fn` 解析受 `__has_include("keel/codegen/llvm_mvs_alias.hpp")` 保护，基线缺少该头。
- **阶段一。** 保留旧 lowerer 的三个活跃 helper 与条件编译边界。由产生访问和指针的代码决定其属性是否成立，文本桥解析、验证已发射的属性和 metadata。
- **阶段二。** Keel 的所有权/别名分析和文本发射承担可证明的属性、重叠判断与拷贝语义。只有在相应输入契约和验证可用时才发射 gated 代码中的额外属性。清理 C++ 调用点时一并退役该片段。
- **所有权与销毁。** helper 借用 builder、global、load 与操作数。指令和全局量归 module，metadata/type 归 context。条件分支的 alias tracker 持有借用的 metadata 节点，生命期随函数发射结束。
- **测试。** `keelc_llvm_ir_contracts_tests` 检查 dyn vtable 来源、重复 load 消除、字节拷贝 provenance 和优化结果。scoped noalias 测试使用手写 IR 观察 LLVM 优化，基线的 gated parser/tracker 缺少这条生产覆盖。见 [IR 契约用例](../../tests/migrated_l3/test_llvm_ir_contracts.py)。

### 7. [`llvm_patterns.inc`](../../src/codegen/llvm_patterns.inc)

- **现状与行为依据。** `pattern_bindings`、`match_pattern` 消费 `sema::CheckedPattern`，发射 binding slot、literal、struct、or、Option/Result、错误联合、enum 和切片测试。标签和最小/确切长度检查先于 payload 与元素访问。父 `LlvmLowerer` 的解构、match arm 与 guard 决定作用域、失败回退与清理。 `match_slice` 复用模板片段的 slice 布局。
- **阶段一。** 保留旧 checked-pattern 路径。公开 Stage-1 已在 [`patterns.keel`](../../stage1/patterns.keel)中生成模式条件、绑定和检查，其 KIR CFG 仍经当前后端降级。
- **阶段二。** Keel Typed KIR 和文本发射器接管 predicate、tag/length 支配关系、guard 和分支绑定。以 Keel 侧 CFG 生成替代该 C++ checked-pattern helper。
- **所有权与销毁。** checked plan、binding map 和输入值为借用项。C++ 的 `scopes_` 由父 lowerer push/pop，LLVM block、alloca 和 load 归函数/module。运行期绑定的借用或 move/cleanup 依 arm 的外层逻辑兑现。
- **测试。** `keelc_pipeline_tests` 的 `test_structural_patterns_execute_and_diagnose`，以及 `keelc_stage1_golden_sentinels` 的 guard golden 与 E0840–E0847 对应负例。两者观察公开编译行为。旧 checked-pattern helper 的计划由 Stage-0 的 `src/ir/lower.cpp` 构建，需通过该入口直接对照。见 [pipeline 用例](../../tests/migrated_l3/test_pipeline.py)和 [golden 清单](../../tests/stage1_golden_manifest.json)。

### 8. [`llvm_templates.inc`](../../src/codegen/llvm_templates.inc)

- **现状与行为依据。** `emit_template` 按顺序渲染 `IrTemplate` 的 literal/hole、格式和转义，log 只有在 `KEEL_LOG=1` 时执行 hole。正常路径先打印或将缓冲区内容复制成 String，再调用 `keel_buf_free`。hole 若发射终止指令会提前返回，迁移需要核对生成的异常/提前退出路径。后半片段还负责 String/Bytes/slice 的地址和长度、fixed array 与 slice 索引/越界 trap、切片和数组字面量。
- **阶段一。** 保留旧模板和布局发射。 [`stage1/templates.keel`](../../stage1/templates.keel)已经负责前端模板类型、SQL 参数和命令结构以及其 KIR 展开，slice/array 与底层格式/运行时调用继续由当前后端支持。
- **阶段二。** 将尚在 C++ 的模板语义、切片/数组布局和边界检查纳入 Keel Typed KIR 与文本发射。保留运行时 buffer/formatter 与 String ABI。
- **所有权与销毁。** 片段借用 KIR 节点、builder、类型与当前函数。slice pair 与 address 是 IR 值，借用的运行期缓冲区依其来源存活。动态字面量 storage 由生成的分配路径管理。正常格式化结果独立于临时 builder buffer，临时 buffer 按生成的 free 释放。
- **测试。** `keelc_pipeline_tests` 的 `test_tagged_template_rendering_and_log_hole_counts` 和 `test_constant_arrays_pool_immutable_storage_and_run`，及 `keelc_stage1_golden_sentinels` 中 `core_i38_pos_templates` 的日志开关双用例。 `keelc_llvm_perf_tests` 检查数组 IR 和 WASM 布局/执行。覆盖前端展开与产物语义。旧 `IrTemplate` 由 Stage-0 构建，其终止路径仍需直接验证。

### 9. [`debug_decode.cpp`](../../src/codegen/debug_decode.cpp)

- **现状与行为依据。** 独立的宿主工具服务。 `read_packet` 分类 crash v1/v2 与 fatal trap，校验 magic/version、大小与 CRC，委托 runtime 解码 wire format。 `decode_frames` 检查帧地址和映像范围，区分信号的中断 PC 与一般返回地址并记录覆盖缺口。 `SymbolImage` 匹配 Mach-O UUID 或 ELF Build-ID，要求 debug info，再用 LLVM symbolizer 输出内联栈。 `keel_debug_decode_packet_json` 为同步 C ABI，`executable_build_id` 也服务 [宿主管线](../../src/driver/host_codegen.inc) 的 build ID/observability。
- **阶段一。** 保留 C++ decoder、对象读取、symbolizer、CRC 和 JSON，以及现有 C ABI 与宿主调用。在目标 ABI v1 中，CGU/link 与这一独立服务无共享句柄。
- **阶段二。** 将封包校验、符号候选与错误策略、报告构造放入 Keel 调试工具层。LLVM 对象识别和符号化如仍需原生实现，由调试服务保留窄的适配面，待同样能力有替代实现后移除旧文件。
- **所有权与销毁。** `decode_crash_packet_json` 持有本次读入的 packet 和报告。每个 `SymbolImage` 拥有一个 `OwningBinary<ObjectFile>` 和一个 symbolizer，后者先销毁，再释放对象/缓冲区。Build-ID 视图在对象存活时转为自有字符串。C ABI 成功结果由线程局部字符串提供，同线程下次调用可改写，异常分支返回静态 JSON 字符串。
- **测试。** `keelc_debug_decode_tests` 的 v1、无效 packet/null ABI、build ID/内联链匹配、release sidecar 和 release C bridge。 `keelc_rt_debug_tests` 另覆盖运行时 capture 一侧。见 [decoder 测试](../../tests/migrated_l3/test_debug_decode.py)及 [runtime debug 测试](../../tests/rt_c99/test_rt_debug.c)。

## 阶段一的边界与产物生命周期

- **现有依赖。** [`CMakeLists.txt`](../../CMakeLists.txt) 将三份实现 `llvm_backend.cpp`、`llvm_stackless.cpp`、`debug_decode.cpp` 与 `src/driver/host_codegen.cpp` 一同编入静态 `keel_codegen`，审计范围内的其他文件为内部 include。 `keel_host_driver` 公开链接它，legacy `keel_driver` 在启用时也链接它。 `keel_codegen` 公开依赖 `keel_ir_analysis`，私有依赖包括 `keel_build`、`keel_rt`、LLVM 23 C++ API、LLD Common/本机 driver/Wasm driver，并有 native/compact/crypto/Wasm runtime 构建依赖。冷启动与自链接还需旧 KIR ABI、种子和 `keel_backend_libs.rsp`。旧 `IrEvacuate`、`IrTemplate` 与 checked-pattern plan 来自可选的 Stage-0 降级入口，阶段一保留其发射代码以服务旧调用方。 [Stage-0 IR lowering](../../src/ir/lower.cpp)这九个文件在基线合计 12,417 个物理行（包括条件编译内容）。阶段一仍带有 C++ KIR/TypePool/IR 分析、Keel 特定 LLVM passes、布局、调试符号化与 host 服务的依赖。这些依赖的去除取决于阶段二的调用方迁移。
- **bridge CGU。** 按 [ABI v1](llvm_bridge.h) 的顺序 create → 可选 get_target_info → load_ir → emit_object → destroy。调用方拥有并释放 opaque handle。bridge 保存解析后的目标配置并复制可选 split-DWARF 名称，拥有返回的 triple/DataLayout 串，调用方可在句柄销毁前读取或复制。IR 字节（显式长度）、路径及选项为同步借用，诊断缓冲由调用方提供。IR 中指定的 triple/DataLayout 必须与该 target machine 一致。load 失败或 emit 尝试后销毁句柄，重试用新句柄。释放顺序为依赖的 builders/passes → module → context → target machine，空句柄可以销毁。单句柄同一时间由一个线程使用。
- **产物与链接。** 对象和 `.dwo` 路径由调用方提供并拥有，配置写入对象的 `.dwo` 名与临时输出路径可分开。原有 `CguObjectCache` 按键锁定、复查和写入对象/旁车，最后发布 digests 供读取校验。链接完成才写 module manifest，调试对象可能因 Mach-O `N_OSO` 或 ELF split DWARF 引用而保留。bridge link 独立于 CGU，进程内串行调用。bridge 按目标选择 driver、模式和输出，调用方持有有序输入、路径、运行时库/SDK 参数及清理或发布责任。 `.dSYM` / `.debug` 的外部工具调用和 archive 编排需要各自的调用方路径。
- **验证范围。** [CTest 注册](../../CMakeLists.txt)中的用例覆盖现有后端。阶段一接通 ABI 后，可直接用同一份 LLVM IR 验证各对象发射入口。ABI 用例包括句柄失败状态/销毁、目标查询、ABI 选项校验和 triple/layout 不匹配、无 NUL 的字节输入、对象与 split-DWARF 临时/发布路径、native exe/shared 与 Wasm standalone/layered 的链接顺序及失败诊断。 [bridge 缓存用例](../../tests/test_llvm_bridge_cache.py)用 fake compiler 验证归档发布，现有覆盖集中在缓存。 [C++ LOC 与键计算](../../scripts/check_cpp_loc_guard.py)中 LOC 计数只纳入代码类型的文件，而 bridge 键包含目录中的所有常规文件，因此添加本文会改变该缓存键。

本台账的 macOS arm64 验收使用同一 preset 配置、构建和运行 CTest。

```sh
cmake --preset macos-arm64-release &&
  cmake --build --preset macos-arm64-release -j 4 &&
  ctest --preset macos-arm64-release -j 4 --output-on-failure
```
