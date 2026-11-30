# RFC-0018：「一核两库」分层模式匹配与零分配解析架构——端序位域结构体（`@repr(.bitpack_be/.bitpack_le)`）、字节切片解构与受控 `comptime` 提取器规范

- **RFC 编号**：0014
- **状态**：Active Draft（设计定稿 · 分两阶段实装）
- **追踪 Issues**：[Issue #112（RFC-0018 全量追踪单）](https://github.com/jihuayu/keel/issues/112)
- **归属模块**：
  - **语言核（Step 1）**：`stage1/annotations.keel`、`stage1/annotation_effects.keel`、`stage1/aggregates.keel`、`stage1/patterns.keel`、`stage1/pattern_coverage.keel`、`stage1/bmeta.keel`、`src/comptime/annotation_pipeline.hpp`、`src/frontend/parser.cpp`、`src/sema/patterns.hpp`、`src/codegen/llvm_patterns.inc`
  - **标准库受控 `comptime` 双标杆（Step 2）**：`std/json/`（新增 `project.keel`，协同 `cursor.keel` 与 `stage1/derive_json.keel`）、`std/text/` 与 `std/regex/`（新增 `lexer.keel` 编译期确定性 DFA 扫描器，协同 `std/text/scan.keel` 与 `stage1/comptime_vm.keel`）
- **前置与关联规范**：`docs/DESIGN_GOALS.md`、`docs/design/v1-modal-kernel.md`（R1–R7 模态内存孤岛与 `@no_alloc` 零全局 GC 热路径）、[Issue #85（`std.bytes.wire` 零拷贝视图与 `@invariant` 反序列化门禁）](https://github.com/jihuayu/keel/issues/85)、[Issue #86（`std.text.Scanner` 16B 零拷贝检查点游标）](https://github.com/jihuayu/keel/issues/86)

## 1. 背景、跨语言对标与「一核两库」第一性公理裁决

在云原生网关、分布式存储引擎、RPC/HTTP2/TLS 协议栈以及 AI Coding Agent 工具交互中，后端程序有极高比例的代码消耗在三类数据边界解析上：**（1）紧凑二进制网络/存储帧头解包；（2）半结构化 JSON 信封路由提取；（3）结构化文本与行协议词法扫描**。

2025–2026 年发布的 [MoonBit 1.0](https://www.moonbitlang.com/blog/moonbit-1-0-rc) 将这三类需求全部上升为编译器内置的一等模式匹配语法——包括位置型二进制位模式（`[u4be(4), u4be(words), ..]`）、内建 `Json` 代数类型字面量解构（`{ "action": "opened", .. }`）以及编译期正则流式扫描关键字（`re"..."` / `lexmatch` / `lexscan`）。实证表明，声明式模式匹配能显著减少手写位移掩码与类型断言样板，并降低大模型生成解析代码时的 Token 消耗与越界错误率。

然而，若将这三套专用语法原封不动移植进 Keel，将直接违背 Keel 的三项核心工程公理：

1. **自举单前端与无回溯文法税（Parser & Tooling Tax）**：Keel 已达成 Stage-1 自举单前端不动点（`stage2 == stage3`），词法器（`stage1/lexer.keel`）、LL(1)+Pratt 解析器（`stage1/parser.keel`）、规范化格式化器（`stage1/fmt.keel` / `src/frontend/formatter.cpp` 保证格式化前后 Token 与 ASI 边界恒等 `E0892`）及语义重命名共享单一紧凑语法。引入内嵌正则字面量 `re"..."`、`lexscan` 控制流与无类型 JSON 对象模式，会导致词法转义状态分裂、结构体模式与映射模式语法冲突，并迫使 `.bmeta` 编码耦合高层业务数据格式。
2. **多租户服务端零全局 GC 与尾延迟红线（Zero-DOM & `@no_alloc` Redline）**：MoonBit 的动态 `Json` 模式匹配建立在追踪式 GC 之上——执行 `match event { { "pull_request": { "title": String(t), .. }, .. } }` 的前提是将整段输入字节流反序列化为一棵堆分配的 `Json` 节点树。在 64 KiB Kubernetes Watch 事件流或 AI Gateway 大负载路由场景下，仅提取 2 个头部路由字段就构造完整 DOM 树会瞬间击穿单请求 `ArenaMgr` 内存配额并拉高 P99 尾延迟。
3. **真实复杂协议头的可读性与防错性（Positional Bit Soup Problem）**：Erlang Bit Syntax 与 MoonBit `[u4be(4), u4be(ihl), ..]` 在 2 个字段的小示例中简洁直观，但在真实 9 字节 HTTP/2 帧头或 20 字节 IPv4/TCP 头中，连续排列七八个无字段名的 `u16be(a), u16be(b), u8(c)` 极易使人类与 AI 将相邻同宽字段顺序写反，且难以复用同一协议头定义同时完成编码与解构。

### 1.1 跨生态方案横向对标矩阵

| 架构维度 | Erlang / MoonBit 1.0 | Rust（`nom` + `serde` + `regex`） | Zig（`packed struct` + 手写扫描） | **Keel RFC-0018（「一核两库」方案）** |
| :--- | :--- | :--- | :--- | :--- |
| **二进制协议头表达** | 位置型位模式 `[u4be(4), ..]`，字段多时易错位 | 外部宏/组合子 `be_u16` 链式调用，非原生 `match` | `packed struct` 具名位域，但绑定宿主机端序且不能在切片 `switch` 中直接解构 | **进语言核**：`@repr(.bitpack_be/.bitpack_le)` 具名端序位域 + `[]u8` 切片前缀 `match` 解构 |
| **二进制比较指令生成** | 编译器降级为移位掩码 | 依赖 LLVM 跨闭包内联优化 | 单次加载后需手写字段逐一判断 | **字级分块 + 跨字段单指令常量掩码合并** `((word & M) == V)` |
| **JSON 局部字段提取** | 语言内建 `Json` 树模式匹配，需先分配堆上 DOM | `serde::Deserialize` 局部 `#[serde(borrow)]` 结构体，零新语法 | `std.json.Scanner` 手写循环状态机 | **进 `std.json`**：`@view` + `@derive(JsonProject)` 单遍零 DOM 流式跳过（`0` 堆分配） |
| **多规则词法/正则扫描** | 语言内置 `re"..."` + `lexscan` 关键字 | `regex` crate 运行期 `LazyLock` 编译 NFA/DFA | 手写 `switch` 状态机 | **进 `std.text`**：受控 `comptime Lexer.compile` 编译期生成等价类压缩静态 DFA 表 |
| **ReDoS 与资源上界** | 编译期受控正则子集 | 线性时间引擎，但运行期编译占堆内存 | 手写保证 | **编译期 `1,000,000` 步与状态数门禁静态阻断**，运行期严格 `O(N)` 查表 |

### 1.2 「一核两库」分层架构拓扑

```mermaid
flowchart TB
    Input["原始输入字节流 []u8 / String"] --> L1["Layer 1 (语言核心扩展 · Issue #112)<br/>@repr(.bitpack_be/.bitpack_le) + @bits(N)<br/>[]u8 切片解构 [hdr @ FrameHdr { .. }, ..rest]"]
    L1 -->|"零拷贝子切片 meta_bytes: []u8"| L2["Layer 2A (std.json · Issue #112)<br/>@view @derive(JsonProject)<br/>std.json.project_slice[T] 单遍零 DOM 跳过"]
    L1 -->|"零拷贝负载切片 body_bytes: []u8"| L3["Layer 2B (std.text / std.regex · Issue #112)<br/>comptime Lexer.compile[Tok]<br/>编译期等价类压缩 DFA 静态表"]
    L2 --> Verify["统一安全契约闭环<br/>@no_alloc · @no_suspend · @validate / @invariant (#85)"]
    L3 --> Verify
```

核心设计裁决：**只在语言核心打开一个最小、类型安全的二进制切片解构口子（Step 1），而将半结构化 JSON 投影与多规则正则词法扫描全部通过受控 `comptime` 下沉为标准库零开销原语（Step 2）**。全链路新增关键字数量为 **`0`**。

## 2. 核心语言扩展（Step 1）：具名端序位域结构体与字节切片解构

### 2.1 为什么采用字段级 `@bits(N)` 而非新增 `u1..u63` 原始标量类型

审计 `stage1/kinds.keel` 与 `src/sema/checker.cpp`：Keel 当前将原始整数类型紧密编码在固定标量区间 `ty >= 6 && ty <= 15`（`i8, i16, i32, i64, isize, u8, u16, u32, u64, usize`），全仓类型推导、字面量检查、`.bmeta` 二进制类型签名、常量泛型（`src/sema/const_generics.inc`）以及 `@derive(Json/Eq/Debug)` 均依赖这一紧凑标量表。

若仿照 Zig 在全局类型系统中引入 `u1..u63` / `i1..i63` 共百余个任意位宽标量类型，会导致：
1. 普通局部变量、切片元素 `[]u3`、指针算术与 FFI ABI 全部被迫定义非字节对齐语义；
2. Stage-1 与 C++ 双端所有整数标量分派表复杂度急剧膨胀。

相反，采用**仅限位域结构体字段使用的内建注解 `@bits(N)`** 具备显著工程优势：
- **标量类型系统零侵入**：字段在类型检查与绑定提取后直接体现为标准 Keel 标量（如 `u8`、`u16`、`u32`、`u64`、`i8..i64`、`bool` 或显式底层宽度的 `@repr(.u8/.u16) enum`），调用方拿到提取值后无缝参与常规算术与比较，无需额外的 `reinterpret_as_int()` 转换；
- **复用现有注解基础设施**：`stage1/annotations.keel` 已支持 `|field|` 附着目标（如 `@align` 与 `@validate`），只需注册 `bits` 内建字段注解并在聚合体布局阶段消费。

### 2.2 `@repr(.bitpack_be / .bitpack_le)` 布局规则与静态安全门禁

```keel
@repr(.u8)
pub enum FrameKind {
    Data         = 0x00,
    Headers      = 0x01,
    Priority     = 0x02,
    RstStream    = 0x03,
    Settings     = 0x04,
    PushPromise  = 0x05,
    Ping         = 0x06,
    GoAway       = 0x07,
    WindowUpdate = 0x08,
    Continuation = 0x09,
}

// RFC 9113 HTTP/2 9-Byte Frame Header (24 + 8 + 8 + 1 + 31 = 72 bits = 9 bytes)
@repr(.bitpack_be)
pub struct Http2FrameHdr {
    @bits(24) pub length: u32,
    pub kind: FrameKind,
    pub flags: u8,
    @bits(1) pub reserved: u8,
    @bits(31) pub stream_id: u32,
}
```

编译器在 `stage1/annotations.keel`、`stage1/annotation_effects.keel` 与 `src/comptime/annotation_pipeline.hpp` 中强制执行以下六条静态不变量：

1. **宿主类型白名单**：`@repr(.bitpack_be)` 与 `@repr(.bitpack_le)` 仅可修饰非泛型 `struct`（未来可在常量泛型需求明确后放开）。字段类型仅允许：`bool`、`u8..u64`、`i8..i64`、显式标注 `@repr(.u8 | .u16 | .u32 | .u64)` 的无载荷 `enum`，或嵌套的同端序 `@repr(.bitpack_*)` 结构体。严禁出现 `usize`/`isize`（平台位宽不固定）、浮点数、`String`、切片、`ref T`、`dyn Trait` 或 `@unique` 资源（违反报 `E0848`）。
2. **字段位宽推导与范围校验**：
   - 未标注 `@bits(N)` 的字段取其宿主类型自然位宽：`bool` 为 `1` bit，整数与定宽枚举为 `sizeof(FieldHostType) * 8` bits，嵌套位域结构体为其总位宽；
   - 显式标注 `@bits(N)` 时，`N` 必须为编译期正整数字面量且满足 `1 <= N <= sizeof(FieldHostType) * 8`（`bool` 仅允许 `N == 1`；枚举要求最大判别式值 `< (1 << N)`，否则报 `E0848`）。
3. **整字节边界铁律（Byte-Alignment Hard Gate）**：
   - 结构体所有字段位宽之和 `total_bits = sum(bits_i)` 必须满足 `total_bits > 0 && total_bits % 8 == 0`；
   - 若 `total_bits % 8 != 0`，编译器立即报 `E0848` 并精确提示当前总位数及距离下一字节边界缺少的填充位数（例如：`bitpack struct 'BadHdr' has 12 bits; add 4 explicit reserved bits so total width is a multiple of 8`）。这一铁律保证了任何位域结构体在 `[]u8` 切片中永远占据整数个字节 `W = total_bits / 8`，其后的 `..rest` 永远是合法的字节对齐 `[]u8` 视图。
4. **端序与位编号规范**：
   - **`.bitpack_be`（网络序 / MSB-first）**：逻辑位偏移 `bit_offset = 0` 对应字节 `0` 的最高有效位（bit 7），按字段声明顺序从高位向低位紧密排布，跨字节字段按大端无符号/补码整数编码，与 IETF RFC 协议位图逐格一致；
   - **`.bitpack_le`（硬件序 / LSB-first）**：逻辑位偏移 `bit_offset = 0` 对应字节 `0` 的最低有效位（bit 0），按字段声明顺序从低位向高位紧密排布，跨字节字段按小端整数编码，与 x86/ARM 硬件描述符、VirtIO 环及存储引擎页头一致。
5. **物理表示与禁止字段取址**：
   - 运行时物理表示等价于 `[u8; W]`（`meta.size_of[T]() == W`、`meta.align_of[T]() == 1`），天然满足深层不可变值拷贝语义；
   - 字段读取 `hdr.stream_id` 与构造字面量 `Http2FrameHdr { ... }` 由编译器合成位提取/位拼装指令；对位域字段取可变借用或裸指针地址静态报错 `E0848`（与 `stage1/parser.keel:6433` 对 `@repr(.packed)` 的安全限制一致）。
6. **`.bmeta` 公共契约编码**：
   - 在 `stage1/bmeta.keel` 与 `src/sema/bmeta.cpp` 中，将 `"repr":"bitpack_be"` / `"bitpack_le"`、结构体字节尺寸 `W` 以及每个字段的 `"bits":N,"bit_offset":O` 写入 `.bmeta` 摘要，确保跨包导入时支持亚秒级 Early Cutoff 与全内联掩码合成。

### 2.3 切片解构语法演进与无回溯 EBNF

审计 `src/frontend/parser.cpp:1512-1588`、`stage1/patterns.keel:201-315` 与 `src/sema/patterns.hpp:120-160`：Keel 前端与后端已完整实现字节切片定长段 `[seg: 8, ..rest]` 及前后缀切分 `[magic: 4, ..body, mac: 16]`，唯独在 `src/sema/patterns.hpp:151-152` 拦截了非通配子模式（`E0843`）。

本提案仅对模式文法做两处无回溯正交扩展：

```ebnf
Pattern        := OrPattern
OrPattern      := BindOrAtom ( '|' BindOrAtom )*
BindOrAtom     := Ident '@' PrimaryPattern          // 新增：绑定整体值并继续匹配子模式
                | PrimaryPattern

SlicePattern   := '[' ( SliceSegment ( ',' SliceSegment )* ','? )? ']'
SliceSegment   := '..' BindTarget?                  // 既有：0 或 1 个变长剩余切片段
                | BindTarget ':' IntLit             // 既有：显式字节宽度子切片绑定
                | Pattern                           // 扩展：u8 元素模式，或 @repr(.bitpack_*) 结构体模式（自动推导字节宽度 W）
```

**LL(2) 无回溯消歧证明**：
- 在 `Pattern` 起始位置，合法注解永远不会出现在 `match` 分支模式内部；当词法器看到 `TOK_IDENT` 且紧随 `TOK_AT`（`@`）时，唯一合法解释即为 `BindAtPat`（如 `hdr @ Http2FrameHdr { .. }`），仅需 1 个 Token 前瞻，零回溯；
- 在 `SlicePattern` 内部（当被匹配对象类型为 `[]u8`、`[]mut u8` 或 `String` 时）：
  - 若元素模式为 `StructPat`（或包裹在 `Ident '@' StructPat` / `OrPat` 内的 `StructPat`），且该结构体带有 `@repr(.bitpack_be | .bitpack_le)`，Sema 直接令该段静态字节宽度 `width = size_of[Struct]()`；
  - 若在非字节切片（如 `[]i32`）中使用位域结构体跨越多个切片元素，或将非位域普通结构体直接放入 `[]u8` 切片模式，Sema 报明确诊断 `E0849`；
  - 若同一个 `OrPat` 分支出现在 `SlicePattern` 段内，要求各分支静态字节宽度完全相等，否则报 `E0849`。

由此，协议解析代码可直接混排魔数字面量、具名位域头、定长原始切片与尾部剩余切片：

```keel
match frame_bytes {
    // 匹配 9B HTTP/2 HEADERS 帧（要求非流0），同时绑定完整帧头 hdr 与剩余负载 payload
    [hdr @ Http2FrameHdr { kind: .Headers, reserved: 0, length, stream_id, .. }, ..payload]
        if stream_id != 0 && payload.len >= length as i64 => {
        let header_block = payload[0 .. length as i64]
        return handle_headers(hdr, header_block)
    }
    // 匹配 9B HTTP/2 PING 帧（固定 8B 载荷 + 剩余粘包缓冲区 next_frames）
    [Http2FrameHdr { kind: .Ping, length: 8, flags, stream_id: 0, .. }, opaque_data: 8, ..next_frames] => {
        return handle_ping(flags, opaque_data, next_frames)
    }
    _ => return Err(H2Err.ProtocolError),
}
```

### 2.4 穷尽性矩阵（`PatternCoverage`）与枚举字段安全语义

1. **枚举位域未定义判别式防御**：在网络报文中，8 bit 的 `FrameKind` 字段可能收到 `0xFF` 等未定义枚举值。在位域结构体模式匹配中，若字段模式写了具体变体（如 `kind: .Headers`），编译期将其降级为底层无符号整数与 `0x01` 的精确相等比较；**若字段模式写了通配符 `_` 或变量绑定 `kind: k`（类型为 `FrameKind`）**：
   - 通配符 `_`（不读取该枚举值）不产生额外指令；
   - 绑定到强类型 `FrameKind` 变量 `k`（或通过 `hdr.kind` 访问）时，编译器自动插入判别式合法集合检查——若字节流中的原始位值不属于 `FrameKind` 的合法变体集合，**该模式分支判定为不匹配（跳转至下一分支或 `_` 兜底）**，严禁在安全代码中构造出携带非法判别式的未定义 `enum` 值！若需接收任意原始字节，协议结构体应将该字段声明为 `u8` 或使用开放包装类型。
2. **穷尽性与死分支检测（`E0846` / `E0847`）**：扩展 `src/sema/patterns.hpp` 中的 `PatternCoverage` 与 `stage1/pattern_coverage.keel`：
   - 对长度为 `W` 的位域切片段，将其展开为覆盖 `[offset .. offset + W)` 字节区间的合成位级约束列；
   - 当某分支所有位域字段均为无约束通配 `_`（且无受限 `enum` 绑定）并对长度区间完备覆盖时，可与前序短切片分支共同构成穷尽匹配；若前序无守卫分支已覆盖相同常量掩码超集（如前一支匹配 `FrameHdr { version: 4, .. }`、后一支匹配 `FrameHdr { version: 4, kind: 1, .. }`），编译器精确报出死分支错误 `E0847`。

### 2.5 LLVM 23 字级分块加载与跨字段常量掩码合并（Constant Mask Coalescing）

在 `src/codegen/llvm_patterns.inc`（`match_slice` 扩展路径）与 Stage-1 KIR 降级中，针对 `@repr(.bitpack_be | .bitpack_le)` 实现专门的**常量掩码合并器（Mask Coalescer）**，避免逐字段重复内存加载与多次条件分支：

**降级算法（以 `W` 字节 `.bitpack_be` 结构体位于切片偏移 `base_off` 为例）**：

1. **统一长度守卫**：`match_slice` 入口已一次性发射 `%ok_len = icmp uge i64 %slice.len, TOTAL_FIXED_BYTES`，后续所有位域加载均处于已证明的内存安全边界内。
2. **贪心寄存器分块（Greedy Word Chunking）**：将 `[0, W)` 按 `8 -> 4 -> 2 -> 1` 字节贪心切分为互不重叠的标量分块（如 `9` 字节切为 `chunk0 = [0..8)` `i64` 与 `chunk1 = [8..9)` `i8`；跨分块边界的字段按位拆分至相邻两个分块或退回包含该字段的对齐窗口）。
3. **死分块消除（Dead Chunk Skipping）**：若某个分块内没有任何字面量/枚举合法性约束，且没有任何绑定变量读取该分块对应的位（例如 `hdr` 未整体绑定且尾部字段被 `..` 忽略），**直接跳过该分块的内存 `load` 指令**。
4. **单指令常量掩码折叠**：对分块 `c`（位宽 $B \in \{64, 32, 16, 8\}$）内的所有常量字面量约束与枚举判别式相等约束 $(offset_k, bits_k, val_k)$，在编译期合成两个 $B$ 位无符号常数：
   $$M_c = \big(|_{k} \left(((1 \ll bits_k) - 1) \ll shift_k\right)\big), \quad V_c = \big(|_{k} \left((val_k \mathbin{\&} ((1 \ll bits_k) - 1)) \ll shift_k\right)\big)$$
   其中对 `.bitpack_be`，$shift_k = B - (local\_bit\_off_k + bits_k)$；对 `.bitpack_le`，$shift_k = local\_bit\_off_k$。
   当 $M_c \neq 0$ 时，后端仅发射：
   ```llvm
   %ptr   = getelementptr inbounds i8, ptr %slice.ptr, i64 %chunk_off
   %raw   = load i64, ptr %ptr, align 1
   %word  = call i64 @llvm.bswap.i64(i64 %raw)          ; 小端宿主机匹配 .bitpack_be 时发射
   %masked = and i64 %word, %M_c
   %match  = icmp eq i64 %masked, %V_c
   br i1 %match, label %chunk.pass, label %arm.fail
   ```
   原本需要 4 次加载、4 次移位、4 次掩码与 4 条条件分支的头部校验，被压缩为 **1 次非对齐单字加载 + 1 条硬件 `bswap` + 1 条 `and` + 1 条 `icmp eq`**！
5. **零重复加载绑定提取**：校验通过后，所有子模式绑定的局部变量（如 `length`、`stream_id`）直接复用已在寄存器中的 `%word` 通过 `lshr` + `and` + `trunc` 提取（有符号整数 `i8..i64` 则通过 `shl` + `ashr` 完成算术符号位扩展）；若存在 `hdr @ ...` 整体绑定，直接从切片偏移按 `memcpy` / 标量值构造 `W` 字节值槽。若该位域结构体声明了 `@invariant(...)` 契约，在进入分支体前自动求值不变量谓词，为假则跳转 `%arm.fail`。

## 3. 标准库受控 `comptime` 标杆一（Step 2A）：`std.json.project_slice[T]` 零 DOM 流式投影

### 3.1 解决痛点与接口契约

针对 `std/json/path.keel` 当前必须先调用 `json_document` 构建整棵 `JsonData` 节点树的问题，在 `std.json` 中新增基于 `@view` 与 `@derive(JsonProject)` 的**单遍零 DOM 流式投影器**，专门服务网关路由鉴权、Webhook 事件过滤、配置热加载与大报文元数据提取：

```keel
package std.json

@annotation
pub struct json_field {
    pub path: String = "",
    pub rename: String = "",
}

// 在不构建任何 DOM 节点、不触发任何堆分配的前提下，从 UTF-8 JSON 字节流中单遍提取目标投影视图
@no_alloc @no_suspend
pub fn project_slice[T: JsonProject](input: []u8) -> Result[T, JsonDecodeErr]
```

### 3.2 编译期代码生成与安全边界机制

通过扩展 `stage1/derive_json.keel`（或基于 `comptime for f in meta.fields[T]` + `meta.builder[T]()`），编译器在编译期为目标 `@view struct`（或纯标量 `struct`）生成专用字节状态机：

1. **前缀树式键名分派与嵌套下钻**：
   - 将 `@json_field(path: "pull_request.title")` 在编译期按 `.` 拆分为静态路径层级 `["pull_request", "title"]`；
   - 在对象层级读取键名字符串跨度 `[key_start .. key_end)` 后，先按 `key_len` 分桶再比较字面量字节，仅当命中 `pull_request` 时下钻进入子对象状态机。
2. **未知大子树原地零分配快进（`skip_value_bytes`）**：
   - 对所有未命中键对应的值（无论其是 10 字节数字还是 512 KiB 嵌套数组），调用纯标量循环 `skip_value_bytes(input: []u8, pos: i64, max_depth: i64)`：在栈上维护括号嵌套深度 `depth`（默认硬上限 `64` 层，超出立即返回 `Err(JsonDecodeErr.MaxDepthExceeded)`）与双引号转义状态，以紧凑字节循环一步跨过整个无关子树，**堆分配次数严格为 `0`**。
3. **零拷贝字符串借用与转义契约**：
   - 当投影字段类型为 `[]u8` 时：扫描字符串字面量期间同步记录 `has_escape: bool`；若不含 `\` 转义，直接将 `input[content_start .. content_end]` 作为零拷贝切片写入 `T`（MVS 借用检查器自动将返回的 `@view` 实例生命周期绑定至入参 `input`，禁止其逃逸出 `input` 存活作用域）；若遇到 `\uXXXX` 或 `\"` 转义，返回 `Err(JsonDecodeErr.EscapedStringRequiresScratch)` 提示调用方改用显式传入栈缓冲切片的 `project_slice_with_scratch[T](input: []u8, scratch: []mut u8)`；
   - 当投影字段类型为 `Option[U]` 时，JSON 键缺失或值为 `null` 自动填充 `None`，存在则解析为 `Some(u)`。
4. **自动执行 `@validate` 与 `@invariant` 门禁（协同 Issue #85）**：
   - 在全部必需字段集齐并完成 JSON 语法闭合校验后、返回 `Ok(projected)` 之前，自动织入字段级 `@validate(...)` 与结构体级 `@invariant(...)` 布尔检查，未通过则返回 `Err(JsonDecodeErr.ValidationFailed)`。

## 4. 标准库受控 `comptime` 标杆二（Step 2B）：`std.text.Lexer.compile` 编译期确定性 DFA 扫描器

### 4.1 为什么用 `comptime` 等价类 DFA 替代内置 `lexscan` 关键字

`std/regex/regex.keel` 现有的 `RxRegex.compile` 需要在运行期分配 `Vec[i64]` 并在每次匹配时动态模拟 Thompson NFA 状态集合。而词法切分与行协议解析的规则在源码编写期 100% 已知。利用 `stage1/comptime_vm.keel`（及 `src/comptime/vm.hpp`），我们可以在**不改动任何编译器词法/语法规则**的前提下，在编译期把多条正则词法规则直接烘烤成只读数据段里的扁平 DFA 状态表：

```keel
package std.text

@repr(.u8)
pub enum MatchPolicy {
    Longest,    // Maximal Munch：取最长匹配，长度相同时按规则声明先后决胜（对齐标准 Lexer）
    First,      // First Match：在当前游标处按规则顺序取第一条可匹配规则的前缀
}

pub enum LexRule[Tok] {
    Token(kind: Tok, pattern: String),
    Skip(pattern: String),
}

pub struct LexSpan[Tok] {
    pub kind: Tok,
    pub start: i64,
    pub end: i64,
}

pub comptime fn compile_lexer[Tok, const MAX_STATES: usize = 256, const MAX_CLASSES: usize = 32](
    rules: []LexRule[Tok],
    policy: MatchPolicy = .Longest,
) -> CompiledLexer[Tok, MAX_STATES, MAX_CLASSES]
```

### 4.2 编译期字节等价类压缩（Byte Equivalence Compression）与配额适配

若直接为 `512` 个 DFA 状态生成完整的 `256` 字节宽转移表，单张表需要 `512 * 256 * 2B = 256 KiB`，会顶满 `stage1/comptime_vm.keel:59` 的 `COMPTIME_BYTE_LIMIT = 262144` 上限并挤占 CPU L1 数据缓存。

为此，`compile_lexer` 在 `comptime` 内部采用经典的三步压缩管线：

1. **受限正则解析与锚定强制检查**：
   - 所有词法规则默认锚定于当前扫描游标起点（支持显式 `^` 前缀；若误写未锚定子串搜索或不支持的反向引用/环视断言，在编译期直接通过 `Result::Err` 触发 `E0814` 编译错误并打印出错规则文本）；
2. **字节等价类划分（Alphabet Partitioning）**：
   - 收集所有规则中的字符字面量、字符区间（如 `[0-9]`、`[A-Za-z_]`）及 UTF-8 多字节前导区间边界，将 `0..255` 划分为 $K$ 个互不相交的等价字节类（绝大多数协议头、日志、StatsD、PromQL 或配置语言规则 $K \le 16..28$）；
   - 生成固定的 `byte_to_class: [u8; 256]` 查找表（仅 `256 B`）；
3. **带规则优先级的子集构造（Subset Construction）**：
   - 仅在 $K$ 个等价类上执行确定性子集展开，生成紧凑转移矩阵 `next_state: [u16; MAX_STATES * MAX_CLASSES]` 与接受表 `accept: [i16; MAX_STATES]`（负数表示非接受态，`0` 表示 `Skip` 规则，正数编码 `Tok` 判别式 + 1）；
   - 以 `256` 状态 × `32` 等价类计算，整张编译期常量表仅占 **`256 B + 16 KiB + 512 B ≈ 17.25 KiB`**，不足 `COMPTIME_BYTE_LIMIT` 的 **7%**，完全放入单核 32/48 KiB L1D Cache！
   - 若用户编写了病态量词组合（如 `[a-z]*[a-z]{40}`）导致确定性状态数超过 `MAX_STATES`，编译期直接报 `E0814: DFA state limit exceeded`，**在二进制产物诞生前 100% 根除线上 ReDoS 与指数回溯风险**。

### 4.3 运行期零分配扫描热循环（协同 Issue #86 `Scanner`）

运行期 `CompiledLexer.next` 挂载在 `std.text` 16B 零拷贝字节游标之上，全程满足 `@no_alloc @no_suspend`：

```keel
@no_alloc @no_suspend
pub fn next[Tok, const S: usize, const C: usize](
    lexer: CompiledLexer[Tok, S, C],
    mut cursor: ByteScanner,
) -> Result[Option[LexSpan[Tok]], LexErr] {
    while !cursor.is_eof() {
        let token_start = cursor.pos
        let mut state: u16 = 1 // 起始状态
        let mut last_accept: i16 = -1
        let mut last_accept_pos: i64 = token_start
        let mut i = token_start

        while i < cursor.input.len {
            let cls = lexer.byte_to_class[cursor.input[i] as usize] as usize
            let next_st = lexer.transitions[(state as usize) * C + cls]
            if next_st == 0 { break } // Dead state：无法继续扩展，立即停机
            state = next_st
            i += 1
            let acc = lexer.accept[state as usize]
            if acc >= 0 {
                last_accept = acc
                last_accept_pos = i
                if lexer.policy == .First { break }
            }
        }

        if last_accept < 0 || last_accept_pos == token_start {
            return Err(LexErr { offset: token_start })
        }
        cursor.pos = last_accept_pos
        if last_accept == 0 { continue } // 命中 Skip 规则，原地消费并扫描下一词元
        return Ok(Some(LexSpan[Tok] {
            kind: decode_tok[Tok](last_accept - 1),
            start: token_start,
            end: last_accept_pos,
        }))
    }
    return Ok(None)
}
```

每个输入字节仅执行 **2 次静态数组索引 + 1 次非零比较**，零函数指针间接调用、零堆内存分配、零回溯重试。

## 5. 端到端综合对比实例：网关遥测帧三层零分配解析

将上述三层能力组合后，在 Keel 中实现与 [MoonBit 1.0 RC `udp-report.mbtx`](https://www.moonbitlang.com/blog/moonbit-1-0-rc) 等价的“二进制帧头剥离 + JSON 路由元数据过滤 + StatsD 文本指标扫描”完整管线如下，且**整条函数由编译器静态证明 `@no_alloc @no_suspend`**：

```keel
package gateway.telemetry

import std.json.{JsonDecodeErr, JsonProject, json_field, project_slice}
import std.text.{ByteScanner, LexErr, LexRule, MatchPolicy, compile_lexer}

// Layer 1：8 字节网络序具名位域协议头（4 + 4 + 8 + 16 + 32 = 64 bits）
@repr(.bitpack_be)
pub struct TelemetryHdr {
    @bits(4) pub version: u8,
    @bits(4) pub hdr_words: u8,
    pub kind: u8,
    pub meta_len: u16,
    pub total_len: u32,
}

// Layer 2A：局部零拷贝 JSON 投影视图（自动跳过任意未知嵌套字段，0 堆分配）
@view
@derive(JsonProject)
struct PacketRouteMeta {
    pub direction: []u8,
    @json_field(path: "origin.service")
    pub service: []u8,
}

@repr(.u8)
enum StatsTok { MetricName, ValueInt, CounterTag, GaugeTag }

// Layer 2B：编译期烘烤等价类压缩 DFA 扫描器
const STATSD_LEXER = comptime compile_lexer[StatsTok]([
    .Token(kind: .MetricName, pattern: "^[a-zA-Z0-9_.]+"),
    .Skip(pattern: "^:"),
    .Token(kind: .ValueInt,   pattern: "^[0-9]+"),
    .Token(kind: .CounterTag, pattern: "^\\|c"),
    .Token(kind: .GaugeTag,   pattern: "^\\|g"),
    .Skip(pattern: "^[ \\t]*\\r?\\n"),
], .Longest)

pub enum TelemetryErr {
    MalformedFrame,
    Json(JsonDecodeErr),
    Lex(LexErr),
}

pub struct AggregatedStats {
    pub hits: i64,
    pub last_gauge: i64,
}

@no_alloc @no_suspend
pub fn process_telemetry_datagram(datagram: []u8) -> Result[Option[AggregatedStats], TelemetryErr] {
    // 1. 单次长度检查 + bswap + 单条 (word & 0xF0FF_0000_0000_0000) == 0x1002_0000_0000_0000
    let (meta_slice, payload_slice) = match datagram {
        [hdr @ TelemetryHdr { version: 1, kind: 0x02, meta_len, total_len, .. }, ..rest]
            if hdr.hdr_words == 2 && datagram.len >= total_len as i64 => {
            let m_len = meta_len as i64
            let body_end = (total_len as i64) - 8
            if m_len > body_end || body_end > rest.len {
                return Err(.MalformedFrame)
            }
            (rest[0 .. m_len], rest[m_len .. body_end])
        }
        _ => return Ok(None),
    }

    // 2. Zero-DOM 流式投影提取路由方向与服务名
    let route = project_slice[PacketRouteMeta](meta_slice) catch |e| {
        return Err(.Json(e))
    }
    match route {
        PacketRouteMeta { direction: "outbound", service } if service.len > 0 => {}
        _ => return Ok(None),
    }

    // 3. 编译期 DFA 线性扫描负载指标
    let mut scanner = ByteScanner.from_slice(payload_slice)
    let mut hits: i64 = 0
    let mut gauge: i64 = 0
    while true {
        let first = STATSD_LEXER.next(scanner) catch |e| { return Err(.Lex(e)) }
        let _metric = match first {
            Some(tok) if tok.kind == .MetricName => payload_slice[tok.start .. tok.end],
            None => break,
            _ => return Err(.MalformedFrame),
        }
        let num_tok = (STATSD_LEXER.next(scanner) catch |e| { return Err(.Lex(e)) }) orelse {
            return Err(.MalformedFrame)
        }
        if num_tok.kind != .ValueInt { return Err(.MalformedFrame) }
        let val = scanner.parse_u64_span(num_tok.start, num_tok.end) as i64

        let kind_tok = (STATSD_LEXER.next(scanner) catch |e| { return Err(.Lex(e)) }) orelse {
            return Err(.MalformedFrame)
        }
        match kind_tok.kind {
            .CounterTag => hits += val,
            .GaugeTag   => gauge = val,
            _           => return Err(.MalformedFrame),
        }
    }
    return Ok(Some(AggregatedStats { hits: hits, last_gauge: gauge }))
}
```

## 6. 诊断码分配、分阶段路线图与自举验收门禁

### 6.1 新增与扩展编译器诊断码

在现有 `E0800`–`E0847` 诊断号段（详见 `stage1/patterns.keel`、`stage1/annotations.keel` 与 `src/sema/patterns.hpp`）之后紧接分配两个专用诊断码，保持全仓编号连续无冲突：

| 诊断编号 | 触发阶段 | 覆盖错误场景与可修复提示契约 |
| :--- | :--- | :--- |
| **`E0815`**（扩展） | 注解与布局检查 | `@repr` 参数非法（新增允许 `.bitpack_be` 与 `.bitpack_le` 仅修饰非泛型 `struct`） |
| **`E0848`**（新增） | 位域布局与借用检查 | （1）`@bits(N)` 用于非 `@repr(.bitpack_*)` 结构体字段；（2）`N` 超出宿主字段类型位宽或枚举判别式上界；（3）位域结构体包含非纯标量/托管/引用字段；（4）`total_bits % 8 != 0` 非整字节对齐（附带缺失填充位数修复建议）；（5）对位域字段取引用或可变借用 |
| **`E0849`**（新增） | 切片位域模式检查 | （1）在非字节切片（非 `[]u8` / `[]mut u8` / `String`）中嵌入位域结构体段；（2）将非 `@repr(.bitpack_*)` 普通结构体直接作为 `[]u8` 切片段解构；（3）切片内 `OrPat` 各分支静态字节宽度不一致 |

### 6.2 分阶段交付路线与验收门禁

1. **Milestone 1（语言核最小扩展 · 追踪于 [Issue #112](https://github.com/jihuayu/keel/issues/112)）**：
   - 在 `stage1/` 与 `src/` 双端同步实装 `@repr(.bitpack_be / .bitpack_le)`、`@bits(1..64)`、`ident @ Pattern`、字节切片位域段解构、`.bmeta` 往返编码、`PatternCoverage` 穷尽性投影以及 `llvm_patterns.inc` 字级分块常量掩码合并；
   - **硬门禁**：通过 `stage2 == stage3` 三阶段自举不动点校验、全量 CTest 套件、非对齐指针 `--sanitize=mem,ub` 测试，以及 LLVM IR 单指令掩码折叠回归断言。
2. **Milestone 2（标准库 `comptime` 双标杆 · 追踪于 [Issue #112](https://github.com/jihuayu/keel/issues/112)）**：
   - 实装 `std.json.project_slice[T]`（及 `@derive(JsonProject)` / `@json_field`）与 `std.text.compile_lexer` 编译期等价类压缩 DFA 扫描器，并与 [Issue #85](https://github.com/jihuayu/keel/issues/85) `@invariant` 反序列化门禁及 [Issue #86](https://github.com/jihuayu/keel/issues/86) `16B` 零拷贝游标打通；
   - **硬门禁**：在 `@no_alloc @no_suspend` 约束与 `TestDomain.track_alloc == 0` 下通过 64 KiB 真实网关负载基准测试与模糊测试（Fuzzing），编译期 DFA 展开严格控制在 `COMPTIME_BYTE_LIMIT`（`256 KiB`）配额之内。

## 7. 参考文献与外部规范

1. MoonBit Team, *The MoonBit 1.0 Compiler Is Stable* (`Bits Pattern`, `Json` pattern matching, `lexscan`), November 2026: https://www.moonbitlang.com/blog/moonbit-1-0-rc
2. MoonBit Team, *Value type and bits pattern in MoonBit*, September 2025: https://www.moonbitlang.com/blog/moonbit-value-type
3. MoonBit Specification, *MoonBit Regex Matching and Scanning Specification (`lexscan_spec`)*: https://github.com/moonbitlang/lexscan_spec
4. Per Gustafsson & Konstantinos Sagonas, *Adaptive Pattern Matching on Binary Data* (Erlang Bit Syntax compilation & decision tree mask coalescing), ESOP 2004.
5. Russ Cox, *Regular Expression Matching Can Be Simple And Fast (but is slow in Java, Perl, PHP, Python, Ruby, ...)* — Thompson NFA & DFA subset construction: https://swtch.com/~rsc/regexp/regexp1.html
6. IETF RFC 9113 (*HTTP/2 Frame Format*) & RFC 8446 (*TLS 1.3 Record Layer*): https://www.rfc-editor.org/rfc/rfc9113.html
