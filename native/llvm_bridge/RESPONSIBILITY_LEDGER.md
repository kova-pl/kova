# LLVM bridge 职责台账

审计范围是 `src/codegen/` 下的九个文件，源码在基线 `17b9254c`、本叶起点 `46f2e946`
和桥实现合并候选 `c55b8a13` 一致。本叶起点提供 ABI 声明和显式启用的 smoke stubs。
合并候选带入 `ef519fe9` 的真实实现、独立静态库 `keel_llvm_bridge` 和 C99 回归。
构建图中，C99 回归直接链接该库。默认冷启动种子、公开编译器和宿主仍通过 `keel_codegen`
走既有 KIR 路径。下文的阶段一实现与 C99 覆盖按 `c55b8a13` 的
`native/llvm_bridge/llvm_bridge.cpp`、`tests/test_llvm_bridge_abi.c` 和 `CMakeLists.txt` 核实。

本文用**阶段一**指接入 LLVM bridge ABI v1 的过渡阶段，用**阶段二**指 Keel 从
Typed KIR 在内存中直接发射 LLVM IR 并替代旧 lowering 的阶段。后者对应仓库去 C++ 路线图
中从 Typed KIR 到薄垫片的工作。 [LLVM bridge ABI v1](llvm_bridge.h) · [去 C++ 路线图](../../docs/design/stage0-retirement.md)

## 逐文件审计

### 1. [`llvm_backend.cpp`](../../src/codegen/llvm_backend.cpp)

- **现状与行为依据。** `KirDeserializer` 将文本 KIR 解成 `sema::TypePool`、`ir::IrModule`、位置表和契约。入口包括冷启动种子、公开编译器的 native/Wasm build 与 inspect、类型布局查询，以及宿主的分层 Wasm 和可观测性路径。 `LlvmLowerer::build` 负责目标相关物理类型与布局、函数和运行时 ABI、表达式与控制流、模态与清理、FFI 包装、DWARF 和 ABI 指纹。 `build_llvm_module` 再执行 Keel 特定的 stackless 改写、自定义优化和跟踪插桩，以及 LLVM coroutine 和常规优化管线。专用 pass 包括 O3 循环内联预算、整数溢出检查证明、context lookup 提升和选定聚合调用优化。 `compile_object_shard` 用同一 target machine 的 triple/DataLayout 发射对象。旧路径只在 Linux 构建的后端为非 Wasm O0 产物启用 split DWARF，将发布名记录在对象中，同时可把 `.dwo` 写到临时路径。 `link_kir_impl` 负责 CGU 分片、选择性物化、缓存、并行调度、临时产物、计时和链接。Native 可执行文件、共享库、静态归档、独立/分层 Wasm 和 release 符号旁车各有单独路径。调用与链接入口见 [旧 KIR ABI](../../include/keel/codegen/kir_backend.h)、[Stage-1 CLI](../../stage1/keelc_s1.keel)、[宿主 codegen](../../src/driver/host_codegen.inc)和[种子入口](../../bootstrap/boot_from_kir.c)。
- **目标与链接行为。** `create_target_machine` 保持 Darwin arm64 的 CPU/GlobalISel 设置、Wasm features 和分层 Wasm PIC。 `optimization_level` 区分 LLVM 优化管线与机器码优化级别，Os/Oz 用 O2 管线配函数属性。旧 native 链接选择 Mach-O/ELF/COFF，加入 SDK/CRT、runtime、平台 flags 及自链接依赖。旧 Wasm 链接按位宽、独立/分层、调试和 trace 选择入口、导出、PIC 与 strip 参数。
- **阶段一。** 独立 bridge 实际提供目标初始化/选择、triple 与 DataLayout 查询、LLVM assembly 解析与验证、对象和可选 `.dwo` 发射以及嵌入式 LLD 调用。`keel_codegen` 仍执行生产路径的相同原生操作，并保留 KIR 兼容解析、语言类型与字段布局查询、IRBuilder lowering、DIBuilder、Keel 专用 passes、LLVM coroutine 与通用 IR 优化管线、分片和缓存、插桩、归档、运行时/SDK/CRT 与自举响应文件发现、链接参数与导出策略、release 符号处理、运行程序和 inspect/C header 服务。ABI v1 的 `codegen_opt_level` 只控制机器码发射。旧 `emit_llvm_ir` 已运行 IR 优化管线，并使用 `internalize=false` 和整模块发射。旧 `compile_object_shard` 使用 `internalize=true`，可指定 CGU 及 split DWARF 元数据。交接对照需按旧入口匹配优化、internalize、分片与调试选项，比较对应对象的符号和行为，并核对 pass 顺序与执行次数。
- **阶段二。** Keel Typed KIR 和文本发射器接管语言 lowering、物理布局策略与查询、运行时声明、DWARF 元数据和语言特定优化/插桩。Keel 构建及工具层接管 CGU/缓存、归档编排、链接输入与平台策略、符号产物发布及检查入口。调用方显式提供有序的 SDK/CRT/运行时输入。原生垫片继续处理 LLVM 目标和模块生命周期、对象/旁车写入和平台 linker 调用。路线图中的 LLVM 通用 IR passes 和 coroutine passes 仍需接入。当前种子、自链接响应文件与宿主调用迁移并通过自举固定点验证后，旧文件与 KIR 主生产入口才具备退役条件。
- **所有权与销毁。** Parser 借用同步调用中的 KIR 字节，`TypePool` 先于引用它的 `IrModule` 创建，parser 在二者之前销毁。CGU worker 各自构造 backend、target machine、context 和 module，join 之后才释放共享的类型表、位置表、契约和分片。 `LlvmLowerer` 借用这些输入并创建 module、IRBuilder 和可选 DIBuilder。成功时先 finalize DIBuilder，转移 module，lowerer 的 builder 和借用缓存退出作用域，再运行 passes。验证失败时 DIBuilder 随 lowerer 先于其持有的 module 销毁，IRBuilder 成员随后析构。发射返回时先销毁发射 pass manager，再关闭对象/旁车流，随后销毁 module、context、target machine。 `KirLayoutQuery` 的销毁顺序为 lowerer、parser、context、module、TypePool，查询用的 target machine 是可换的线程局部缓存，构造时将 triple/layout 放进 module。旧 ABI 布局和计时字符串由各自的线程局部存储提供，同线程再次调用相应查询可改写。静态归档的 member 缓冲和 LLD 的 argv、诊断流是单次调用资源，产物随调用完成交给上层。
- **测试。** `keelc_cgu_codegen_tests` 验证位置和上下文槽对缓存键的影响、缓存冷热与执行、共享库分片和 Wasm CGU。 `keelc_llvm_perf_tests` 检查对象布局、优化和 Wasm32/64 行为，Wasm 执行取决于 Node 能力。 `keelc_scalar_diagnostics` 用 String 跨寄存器/栈和 u128 运算验证 Darwin 指令选择 ABI 的一致性。 `keelc_dwarf_debug_tests` 覆盖元数据与单对象/分片调试产物。 `keelc_ephemeral_probe_tests`、`keelc_obs_manifest_gov_tests`、`keelc_wasm_size_timings_tests` 覆盖插桩、证据及 Wasm 跟踪。 `keelc_bootstrap_dependencies`、`keelc_stage2_no_stage0` 和 [自举固定点脚本](../../scripts/verify_bootstrap.sh)约束冷启动与自链接路径。用例见 [CGU](../../tests/migrated_l3/test_cgu_codegen.py)、[LLVM 性能](../../tests/migrated_l3/test_llvm_perf.py)、[DWARF](../../tests/migrated_l3/test_dwarf_debug.py)。

### 2. [`llvm_stackless.cpp`](../../src/codegen/llvm_stackless.cpp)

- **现状与行为依据。** `analyze_module` 从直接调用和属性推导可挂起性。 `run_stackless_coro_lowering` 校验 `no_suspend`、为有显式挂起契约的函数生成 poll ABI，也按模式寻找可降级的 legacy spawn 根。它按模块顺序克隆并改写 yield、sleep、channel、Wasm chunk require、嵌套调用和 spawn，生成 slab/frame、完成结果槽、cleanup 及 Wasm poll 入口。显式契约的不可降级路径报错，legacy 根可以退回有栈实现。重定向后清除旧同步函数，发现残留引用或 LLVM 验证错误则失败。 `build_llvm_module` 随后运行 LLVM coroutine passes，并在请求时收集帧证据。
- **阶段一。** 现有入口继续使用 C++ 的效果推导和专用 LLVM IR 改写，含 legacy fallback、分层 Wasm 和观测帧来源。ABI v1 的 load/emit 处理 LLVM assembly 验证和机器码发射。文本桥调用方需在交接前完成适用的专用改写和当前所需的 LLVM coroutine passes。
- **阶段二。** 在 Keel Typed KIR 计算 suspend/no-suspend、同步/异步边界、poll 签名、frame/slab 调用、嵌套与销毁路径，并由文本发射器生成对应的 LLVM coroutine intrinsics、入口和元数据。LLVM 的 CoroEarly/CoroSplit/CoroElide/CoroCleanup 仍由使用 LLVM 的管线执行。完成等价性验证后退役本文件。
- **所有权与销毁。** pass 同步可变借用 module。 `Analysis`、`Sink`、clone 映射和局部 builders 持有或索引该 module/context 中的节点，随本次调用退出。生成的函数、全局量和指令归 module，类型归 context。发生中途失败时调用方丢弃可能已改写的 module。生成代码在 final suspend 保持 frame 存活，destroy 路径先解除 frame 观测链（若已登记），再通过当前分配器或显式 slab 释放 frame。完成态 poll 槽可重复读取已保存的结果，具体 cleanup/destroy 由生成代码和 scheduler 按运行时 ABI 配合。 [stackless 运行时 ABI](../../include/keel/runtime/rt_stackless.h)
- **测试。** `keelc_stackless_coro_tests` 覆盖完成态槽重入、子 poll cleanup、运行对照、保守 fallback、取消及 scheduler 销毁。 `keelc_wasm_split_tests` 约束 `no_suspend` 切分诊断。启用 Node 时分层 Wasm 端到端用例覆盖实际加载/执行。见 [C ABI 与运行测试](../../tests/rt_c99/test_stackless_coro.c)、[切分测试](../../tests/migrated_l3/test_wasm_split.py)、[Wasm E2E](../../tests/wasm/test_wasm_ai_split_e2e.mjs)。

### 3. [`llvm_stackless.hpp`](../../src/codegen/llvm_stackless.hpp)

- **现状与行为依据。** `llvm_backend.cpp` 和 `llvm_stackless.cpp` 共用的内部 C++ 接口。定义 `keel.may_suspend`、`keel.no_suspend`、`keel_wasm_require_chunk`、`keel.coro.frame.origin`，声明效果推导和 lowering，供 `infer_wasm_chunk_effects`、`build_llvm_module` 与 frame evidence 使用。
- **阶段一。** 与专用 pass 一同保留，LLVM `Module&` 只在旧 C++ 后端调用点使用。新 C ABI 传递字节和 opaque CGU。
- **阶段二。** Keel 的效果分析、发射和证据消费方共享这些契约，仍有消费者的属性名或符号拼写保持兼容。随 C++ pass 和调用点退役此头。
- **所有权与销毁。** 常量为静态存储。两函数借用 `Module&`，推导函数按值返回拥有自身字符串的集合，lowering 的错误字符串由调用方持有。module 的销毁仍由调用方负责。
- **测试。** 由 `keelc_stackless_coro_tests` 验证 poll ABI 与 fallback，并由 `keelc_obs_manifest_gov_tests` 验证帧证据的消费者路径。现有测试通过行为观察此接口。

### 4. [`llvm_exports.inc`](../../src/codegen/llvm_exports.inc)

- **现状与行为依据。** `LlvmLowerer` 成员片段。 `c_abi_argument` 依据目标 triple、DataLayout 和逻辑字段到物理字段的偏移做 C ABI 分类，包括透明包装、标量扩展、AArch64 同质浮点聚合、Windows 直接/间接传递、SysV 寄存器预算及 Wasm 聚合。 `emit_c_export` 实现 `sret`/`byval`、对齐、可见性、Windows DLL 导出及 Wasm export name。 `emit_stage1_host_text_entry` 为宿主/自链接入口保留 C 字符串签名。`function_annotations` 在函数声明阶段发射内联提示和 `hot`/`cold` 属性。
- **阶段一。** 旧 lowerer 仍负责分类、wrapper 和函数属性。文本桥接收已具备目标签名、属性与可见性的 .ll。Keel 侧的头文件生成与布局查询仍需与对象 ABI 一致。 [头文件生成](../../stage1/driver_c_bindgen.keel) · [布局查询](../../stage1/target_layout.keel)
- **阶段二。** Keel 的目标布局和文本发射器接管 C ABI 分类、wrapper 和函数属性，宿主入口签名和运行时 String 桥接随之迁移。LLVM/LLD 依据发射结果处理对象与导出符号。
- **所有权与销毁。** 分类向量是调用局部值，所引用的类型归 context，wrapper/指令归 module。封送产生的 `alloca` 随生成的函数调用结束而失效，间接参数及 `sret` 由 ABI 调用方提供，C 字符串入参经 `keel_str_value_borrow_cstr` 借用。返回地址取自已有 view，或由 `keel_str_value_address` 在当前内存域为内联文本分配副本。见 [String runtime](../../src/runtime/rt_types_core.c)。
- **测试。** `keelc_tooling_ffi_tests` 检查 C 调用方的参数与返回值 round trip、原生指针所有权、C layout 诊断与 header/bindgen。`keelc_cgu_codegen_tests` 检查 host entry symbols 和共享库分片。`keelc_pipeline_tests` 的 `test_codegen_annotation_directives_and_rejections` 检查 `inlinehint`、`alwaysinline`、`noinline`、`hot`、`cold` 及导出符号。macOS arm64 验收验证本机 ABI，SysV、Windows 及 Wasm 分支需要对应目标证据。 [FFI 用例](../../tests/migrated_l3/test_tooling_ffi.py) · [pipeline 用例](../../tests/migrated_l3/test_pipeline.py)

### 5. [`llvm_evacuate.inc`](../../src/codegen/llvm_evacuate.inc)

- **现状与行为依据。** `emit_evacuate` 使用 `TypePool::contains_island_buffer`，在需要时切换到保存在 `evacuation_destinations_` 的外层 manager，正常路径 copy 后 pop。 `evacuate_value` 每类型在 module 内缓存 helper，先登记再生成子类型。 `evacuate_layout` 迁移 String/Bytes、容器、数组、记录、Option/Result 及带标签 payload。Vec 校验源/extent 及新分配，并复制元素后设置长度，tagged 分支仅迁移活动 payload。
- **阶段一。** 保留旧 `IrEvacuate` 路径与 manager/cleanup runtime ABI。现有 [Stage-1 evacuation](../../stage1/evacuation.keel)已承担部分语义判定与 KIR 展开，旧片段仍为进入该 lowerer 的 IR 提供发射。
- **阶段二。** Keel Typed KIR 承担跨岛规则、递归拷贝和控制流，文本发射器保留具体布局和运行时调用。现有 arena/island 运行时实现继续管理分配、pin/unpin 和释放。
- **所有权与销毁。** 片段借用 builder、当前函数、类型表和 manager 栈，helper 归 module，缓存随 lowerer 消失。生成程序的原数据归来源区域，复制结果由目标 manager 持有，应在来源清理后仍可读。正常路径恢复 manager，作用域清理顺序由外围 `LlvmLowerer` 的 cleanup lowering 和 runtime 决定。
- **测试。** 在 `623c87e9` 的公开编译器上，跨岛正例在销毁源区域后输出 `arena result` 和 `island snapshot`，负例按预期报 E0905。`keelc_stage1_golden_sentinels` 的 bounded containers 项检查 `bounded container evacuation PASS`，`keelc_runtime_tests` 检查 String/Bytes 复制到目标 island 的原语。同一编译器运行 DWU 044 时在 `std.collections.lru` 的 `HashMap.reset` 处报 E0201，该次运行未到达迁移逻辑。旧 `IrEvacuate` 需要从 Stage-0 入口取证，其 helper 的递归容器、分配失败和活动 payload 分支仍缺直接覆盖证据。 [跨岛 fixture](../../tests/stage1_conformance/v1_hardening_s1_evacuate.keel) · [E0905](../../tests/stage1_conformance/v1_hardening_s1_evacuate_value_e0905.keel) · [golden 清单](../../tests/stage1_golden_manifest.json) · [runtime 用例](../../tests/migrated_l3/test_runtime.py) · [DWU 044](../../tests/dwu/044/evacuation_test.keel)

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
- **测试。** `keelc_pipeline_tests` 的 `test_structural_patterns_execute_and_diagnose` 比对结构解构、切片 rest、or 绑定、guard 失败后仍可取得待 move 值，以及 E0840–E0847 诊断。`keelc_stage1_golden_sentinels` 检查 `patterns and guards PASS` 和所选负例的诊断码与位置。旧 checked-pattern helper 的计划由 Stage-0 的 `src/ir/lower.cpp` 构建。可选 `keelc_cgu_codegen_stage0_tests` 在 `test_modal_reference_llvm` 中验证包含 `pattern.enum` 的 LLVM IR，旧 helper 的其他分支仍需从该入口取证。 [pipeline 用例](../../tests/migrated_l3/test_pipeline.py) · [golden 清单](../../tests/stage1_golden_manifest.json)

### 8. [`llvm_templates.inc`](../../src/codegen/llvm_templates.inc)

- **现状与行为依据。** `emit_template` 按顺序渲染 `IrTemplate` 的 literal/hole、格式和转义，log 只有在 `KEEL_LOG=1` 时执行 hole。正常路径先打印或将缓冲区内容复制成 String，再调用 `keel_buf_free`。hole 若发射终止指令会提前返回，迁移需要核对生成的异常/提前退出路径。后半片段还负责 String/Bytes/slice 的地址和长度、fixed array 与 slice 索引/越界 trap、切片和数组字面量。
- **阶段一。** `stage1/templates.keel` 负责前端模板类型、SQL 参数和命令结构及其 KIR 展开。公开 Stage-1 的 `FMT_SPEC` 和 `LOG_TEMPLATE` 经 `KirDeserializer` 构造 `IrTemplate` 后进入本片段。slice/array、格式渲染以及底层运行时调用继续由当前后端发射。 [Stage-1 模板](../../stage1/templates.keel) · [KIR 解析](../../src/codegen/llvm_backend.cpp)
- **阶段二。** 将尚在 C++ 的模板语义、切片/数组布局和边界检查纳入 Keel Typed KIR 与文本发射。保留运行时 buffer/formatter 与 String ABI。
- **所有权与销毁。** 片段借用 KIR 节点、builder、类型与当前函数。slice pair 与 address 是 IR 值，借用的运行期缓冲区依其来源存活。动态字面量 storage 由生成的分配路径管理。正常格式化结果独立于临时 builder buffer，临时 buffer 按生成的 free 释放。
- **测试。** `keelc_pipeline_tests` 的 `test_tagged_template_rendering_and_log_hole_counts` 比对格式化文本、日志及 hole 副作用。`keelc_stage1_golden_sentinels` 的 `core_i38_pos_templates` 在关闭和开启日志时分别要求 `log calls=0` 和 `log calls=2`。`test_constant_arrays_pool_immutable_storage_and_run` 检查只读数组池化与执行，`keelc_llvm_perf_tests` 检查数组 IR 和 Wasm 布局/执行。模板 hole 发射终止指令后的缓冲区清理仍待直接验证。 [pipeline 用例](../../tests/migrated_l3/test_pipeline.py) · [golden 清单](../../tests/stage1_golden_manifest.json)

### 9. [`debug_decode.cpp`](../../src/codegen/debug_decode.cpp)

- **现状与行为依据。** 独立的宿主工具服务。 `read_packet` 分类 crash v1/v2 与 fatal trap，校验 magic/version、大小与 CRC，委托 runtime 解码 wire format。 `decode_frames` 检查帧地址和映像范围，区分信号的中断 PC 与一般返回地址并记录覆盖缺口。 `SymbolImage` 匹配 Mach-O UUID 或 ELF Build-ID，要求 debug info，再用 LLVM symbolizer 输出内联栈。 `keel_debug_decode_packet_json` 为同步 C ABI，`executable_build_id` 也服务 [宿主管线](../../src/driver/host_codegen.inc) 的 build ID/observability。
- **阶段一。** 保留 C++ decoder、对象读取、symbolizer、CRC 和 JSON，以及现有 C ABI 与宿主调用。在目标 ABI v1 中，CGU/link 与这一独立服务无共享句柄。
- **阶段二。** 将封包校验、符号候选与错误策略、报告构造放入 Keel 调试工具层。LLVM 对象识别和符号化如仍需原生实现，由调试服务保留窄的适配面，待同样能力有替代实现后移除旧文件。
- **所有权与销毁。** `decode_crash_packet_json` 持有本次读入的 packet 和报告。每个 `SymbolImage` 拥有一个 `OwningBinary<ObjectFile>` 和一个 symbolizer，后者先销毁，再释放对象/缓冲区。Build-ID 视图在对象存活时转为自有字符串。C ABI 成功结果由线程局部字符串提供，同线程下次调用可改写，异常分支返回静态 JSON 字符串。
- **测试。** `keelc_debug_decode_tests` 的 v1、无效 packet/null ABI、build ID/内联链匹配、release sidecar 和 release C bridge。 `keelc_rt_debug_tests` 另覆盖运行时 capture 一侧。见 [decoder 测试](../../tests/migrated_l3/test_debug_decode.py)及 [runtime debug 测试](../../tests/rt_c99/test_rt_debug.c)。

## 阶段一的边界与产物生命周期

- **现有依赖。** `keel_codegen` 是静态库，编入 `llvm_backend.cpp`、`llvm_stackless.cpp`、`debug_decode.cpp` 和 `src/driver/host_codegen.cpp`，其余审计文件由后端内部包含。`keel_host_driver` 公开链接它，启用 legacy 时 `keel_driver` 也公开链接它。`keel_codegen` 公开依赖 `keel_ir_analysis`，私有链接 `keel_build`、`keel_rt`、LLVM 23、LLD Common/本机 driver/Wasm driver，并依赖 native/compact/crypto/Wasm runtime 产物。默认冷启动读取 `bootstrap/stage1_seed.kir`，`keelc-seed-boot` 的链接闭包生成自链接用的 `keel_backend_libs.rsp`。这九个文件合计 12,417 个物理行，含条件编译内容。阶段一保留旧入口及其 C++ KIR/TypePool/IR 分析、专用 LLVM passes、语言布局、调试符号化与宿主工具依赖。`IrEvacuate` 和 checked-pattern plan 服务 Stage-0，`IrTemplate` 同时服务 Stage-0 和公开 KIR。迁移对应调用方后才可移除这些依赖。 [构建与链接定义](../../CMakeLists.txt) · [Stage-0 IR lowering](../../src/ir/lower.cpp)
- **目标选择。** bridge 初始化宿主目标和 WebAssembly。Native 省略 triple 时采用 LLVM 的默认宿主 triple，旧 Darwin 后端另设 `KEEL_MACOS_PROGRAM_MIN_VERSION`。bridge 对 macOS AArch64 使用 `apple-m1`，O0 关闭 GlobalISel。Wasm 要求显式且位宽和对象格式匹配的 triple，启用分节、bulk-memory、sign-ext 和 nontrapping-fptoint。bridge 由调用方显式选择 PIC，旧路径按目标及共享库模式选择，包含 native 默认 PIC。目标等价性对照应使用相同部署 triple 和 PIC。 [旧目标配置](../../src/codegen/llvm_backend.cpp) · [ABI v1](llvm_bridge.h)
- **CGU 所有权与状态。** create → 可选 get_target_info → load_ir → emit_object → destroy。调用方拥有并销毁 opaque handle，bridge 持有 target machine、context、module、可选 split DWARF 发布名副本及 triple/DataLayout 字符串。目标查询仅在 `Created` 状态允许。已返回的字符串可在句柄销毁前读取或复制。IR 字节、路径和选项为同步借用，解析用该字节区间的临时 `MemoryBuffer` 副本。实现接受无尾 NUL 或单个尾 NUL，并拒绝内嵌 NUL。缺省 triple/DataLayout 由目标机补齐，显式值须与目标机一致。load 先进入 `Finished`，成功后才进入 `Loaded`。emit 尝试也先进入 `Finished`，包括路径校验失败。完成或失败后销毁句柄，重试使用新句柄。单句柄同一时间由一个线程使用。错误缓冲区由调用方持有，可省略，成功时清空，失败信息截断后仍以 NUL 结尾。 [ABI v1](llvm_bridge.h)
- **对象与销毁。** load 使用 `parseAssembly` 和 `verifyModule`，发射使用 `TargetMachine::addPassesToEmitFile`，发射 pass manager 先于输出流释放。失败的 load 在返回前释放局部 module，成功装载的 module 在 `destroy` 时先于 context 和 target machine 销毁，顺序由成员逆序析构保证。`destroy(NULL)` 有效。实现接受 ELF、COFF 和 Wasm 的 split DWARF 配置，并要求至少一个启用调试的编译单元且各启用单元的发布名一致。对象和旁车路径须不同。调用方拥有文件，负责清理部分产物或在成功后发布。旧 `CguObjectCache` 仍按键锁定、复查和写入对象/旁车，最后发布 digests。旧路径在链接成功后写 module manifest，调试对象可能因 Mach-O `N_OSO` 或 ELF split DWARF 引用而保留。 [旧 CGU 路径](../../src/codegen/llvm_backend.cpp) · [ABI v1](llvm_bridge.h)
- **链接所有权与策略。** link 独立于 CGU。native link 要求宿主兼容的 triple，按宿主调用 Mach-O/ELF/COFF driver。Wasm 按位宽设置 emulation，独立模式使用 `--no-entry`，分层模式使用 `--experimental-pic --shared`。bridge 按 driver 的规则展开响应文件，检查展开后的选项是否覆盖桥选定的 driver、目标、模式或输出，再把同一序列附到自有 argv。响应文件内的参数和诊断流在同步调用内存活。调用方提供有序输入、导出及运行时/SDK/CRT 参数，仍负责归档、`.dSYM` / `.debug` 后处理及失败时的文件清理。ABI 要求进程内串行链接，实现在 LLD 调用和目标注册/查找处共用互斥锁。若 LLD 报告 `canRunAgain=false`，之后进入链接器调用路径时返回 `LINK_FAILED`。 [旧链接路径](../../src/codegen/llvm_backend.cpp) · [ABI v1](llvm_bridge.h)

## 行为对照与集成验证

`c55b8a13` 注册 `keelc_llvm_bridge_abi_tests`，以 C99 编译、直接链接 `keel_llvm_bridge` 并调用七个 ABI 入口。该测试使用手写 LLVM IR。旧后端的测试输入、对象、运行结果和诊断继续作为迁移对照，`tests/test_llvm_bridge_cache.py` 用替身编译器检查归档缓存和发布。 [CTest 注册](../../CMakeLists.txt) · [缓存用例](../../tests/test_llvm_bridge_cache.py)

从 `c55b8a13` 的隔离源码快照，以 `macos-arm64-release`、LLVM 23.1.6 构建 C99 目标并运行 `ctest --preset macos-arm64-release -R '^keelc_llvm_bridge_abi_tests$' --output-on-failure`，结果为 1/1 通过。

| 交接点 | C99 回归的断言 | 覆盖缺口 |
| --- | --- | --- |
| 目标查询与 IR 装载 | `test_native` 用查询到的 triple/DataLayout 构造 IR，再用同一目标的 O2 句柄装载。`test_lifecycle` 检查无尾 NUL、空 IR、内嵌 NUL、解析错误、验证错误以及 triple/DataLayout 冲突。`test_wasm` 检查两种位宽的查询和目标字符串在调用方改写输入后仍有效。 | 仍需按旧入口对照部署 triple、对象架构、符号、重定位、跨 CGU 调用 ABI 及 Keel 布局指纹。 |
| CGU 生命周期与对象发射 | `test_lifecycle` 检查空参和选项校验、查询/装载/发射的失败状态、重新创建、空句柄销毁、打开输出失败和 LLVM 发射诊断。`test_native` 检查成功发射后拒绝再次发射。`test_link_validation` 检查长诊断的终止符。 | `/dev/full` 写失败用例仅在 Linux 编译。析构顺序由源码成员顺序和作用域确认，回归通过可观察的状态与结果取证。 |
| split DWARF | `test_split_dwarf` 在 arm64 宿主上发射 AArch64 ELF、AArch64 COFF、Wasm32/64 对象与旁车。它检查对象含发布名且未写入临时旁车名、旁车含 `.debug_info.dwo`，并检查缺失、相同或空输出路径、旁车打开失败及元数据名称冲突。`test_lifecycle` 检查 Mach-O 拒绝该配置。 | 仍缺调用方发布后调试器读取旁车的证据，以及桥路径的 release 符号化检查。 |
| 链接 | `test_native` 在 macOS arm64 生成 Mach-O 可执行文件和 dylib，检查 dylib 的 `@rpath` install name、宿主不匹配、目标参数覆盖及缺失对象。`test_wasm` 检查两种位宽的独立与分层产物、标记字节、响应文件展开、输出选项覆盖及对象位宽冲突。 | ELF、COFF 的宿主链接分支仍需各自平台的运行证据，跨格式旁车发射仅覆盖对象生成。C99 回归未运行产物，也未触发 LLD 的 `canRunAgain=false` 分支。仍缺生产 Wasm 模块的导入/导出、运行及实际装载对照。 |
| 生产路径 | 既有套件按上文逐文件记录验证旧后端、Keel 前端和运行时行为。 | 合并候选尚未接通生产调用方。桥路径上的优化与 internalize 对照、缓存冷热一致性、调试产物发布和自举固定点仍需取证。 |

LOC 门禁只计代码文件，bridge 缓存键包含目录内所有常规文件，本台账的修订会改变缓存键。 [LOC 与键计算](../../scripts/check_cpp_loc_guard.py)

本台账的 macOS arm64 验收使用同一 preset 配置、构建和运行 CTest。默认配置的
`KEEL_LEGACY_STAGE0` 和 `KEEL_ENABLE_SLOW_BOOTSTRAP_TEST` 均为 `OFF`，Stage-0 专项和完整冷种子依赖测试需要对应配置。

```sh
cmake --preset macos-arm64-release &&
  cmake --build --preset macos-arm64-release -j 4 &&
  ctest --preset macos-arm64-release -j 4 --output-on-failure
```
