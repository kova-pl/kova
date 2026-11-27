# Keel 标准库架构与模块全景设计规范（v0.1 草案）

**关联主规范**：[Keel 语言架构与工程设计规范（v0.1 草案）](https://docs.google.com/document/d/1rfz3STur27hhL6app6clck6Ar0FFs2_U8Obciaxg0y4/edit)

**定位概述**：本文档定义 Keel 语言标准库（`std.*`）的边界取舍、分层依赖拓扑、核心协议契约与演进路线。Keel 标准库采用类似 [Go 标准库（`std`）](https://pkg.go.dev/std) 的**“高覆盖度、开箱即用（Batteries-Included）”**方案：在不引入第三方框架的前提下，仅凭 `std.*` 即可完成高并发网络服务、HTTP/1.1 与 HTTP/2 网关、TLS 1.3 安全传输、JSON/二进制数据编解码、SQL 连接池与显式事务、现代密码学、压缩归档、云原生可观测性、CLI 工具、可复现构建及多节点确定性仿真测试（DST）。

**版本说明**：2026-11-27 对齐 **[Keel v1.0 世界分级模态内核最终规范](design/v1-modal-kernel.md)**（R1–R7 七条黄金法则）：`String`/`Bytes` 升级为 0%-RC 24B German 布局（SSO `<= 23B` | 静态字面量 | `context.mem` 孤岛），`AnyError` 为分离式冷 Slab 移动专用包；`std.mem` 收敛为世界分级模态孤岛（`MutIsland`/`ArenaMgr`、`FrozenIsland`、可选静默微 GC `LocalGcMgr`、`UnsafeCell[T]`），复用池统一使用 `SlotMap[Tag, T]` + 8B `Handle[Tag]`；`std.err` 砍除 `on_err` 并确立 `ErrorManager.decide` + `TrapKind` + 崩溃净洁 `std.err.isolate`；`std.io` 补充 `io_uring` `@unique IoBuf` DMA 所有权；`std.net` 补充 `net.allow_egress` 单调收紧；正式移除 `gen fn` / `@value` / `@context_value` / `@may_suspend` 历史遗留。

## 1. 设计哲学："Go 级全覆盖"与 Keel 语言内核的正交融合

### 1.1 为什么服务端开发与 AI Coding 需要高覆盖度标准库

在现代后端语言生态中，极小标准库路线（将异步运行时、HTTP 协议栈、TLS、序列化、日志追踪与数据库连接池全部交由社区竞争）虽然激发了局部实验，但也带来了运行时生态割裂、基础 Trait 不互通、供应链依赖膨胀与大版本升级摩擦。反观 [Go 标准库（`std`）](https://pkg.go.dev/std)，其核心竞争力在于将服务端 80% 以上的基础设施收敛至同一套官方接口之下。

对 Keel 而言，高覆盖度标准库同时承担三项不可替代的工程职责：

1. **统一协议原语与零胶水组合**：当流式读写（`std.io`）、内存/任务/错误托管（`std.mem` / `std.task`）、可观测性（`std.obs`）与网络传输（`std.net`）同属标准库时，压缩、加密、TLS、HTTP、RPC 与第三方存储驱动可直接围绕同一组 Trait 正交拼装，无需跨生态编写适配器。
2. **最大化 AI Coding 首次正确率与契约确定性**：主规范第 1.3 节与第 13 章将 AI Coding 确立为一等开发范式。高覆盖度 `std.*` 意味着开发者与 Agent 无需在数十个版本冲突的第三方库中猜测组合惯例；标准库每个导出符号均随工具链附带机器可查的 `.bmeta` 公共语义摘要（包含参数借用、错误联合、触碰的 `context` 槽位、`may_suspend` 效果与资源清理义务）及 `.bdoc` 结构化示例，显著收敛 Agent 生成代码的搜索空间。
3. **端到端确定性仿真（DST）闭环**：只有当网络、DNS、TLS、HTTP、定时器、随机数、文件系统与并发原语全部构建在标准库的 `DomainScope`（`io` / `clock` / `rng` / `mem` / `task` / `err`）抽象之上时，业务系统才能零代码修改直接切换至 `std.testing.sim` 接受丢包、乱序、时钟漂移与掉电崩溃测试。

### 1.2 对 Go 标准库历史包袱的系统性修正（Day-1 架构升级）

Keel 继承 [Go 标准库](https://pkg.go.dev/std) 的覆盖广度与简洁直观心智，同时结合过去十五年服务端生产经验（以及 Go 官方后续引入 [`net/netip`](https://pkg.go.dev/net/netip)、[`log/slog`](https://pkg.go.dev/log/slog)、[`encoding/json/v2`](https://pkg.go.dev/encoding/json/v2)、[`testing/synctest`](https://pkg.go.dev/testing/synctest) 的演进教训），在首版即从根源消除典型历史缺陷：

| 工程维度 | Go 标准库早期痛点与后续演进 | Keel std 首版原生架构方案 |
| :---- | :---- | :---- |
| **进程级隐式全局状态** | [Go `net/http`](https://pkg.go.dev/net/http) 暴露无超时的 `DefaultClient` 与全局可变 `DefaultServeMux`，[Go `log`](https://pkg.go.dev/log) 依赖全局单例，易引发超时雪崩、路由污染与并行单测串台 | 语言层禁止未受控模块级可变全局变量；横切能力统一走双层 `context`（`DomainScope` + `TaskScope`），`HttpClient` 与 `HttpServer` 强制显式构造并绑定超时/配额策略 |
| **流式 I/O 切片逃逸与 EOF 歧义** | [Go `io.Reader`](https://pkg.go.dev/io) 传入 `[]byte` 经接口动态分派时常触发编译器保守堆逃逸；`io.EOF` 作为错误值返回易被调用方误判为异常 | `std.io.Reader` 接收局部可变借用切片 `[]mut u8`，MVS 借用规则静态保证栈缓冲区不逃逸；正常流结束返回 `Ok(0)`，传输故障走结构化 `IoErr` |
| **网络地址表示** | 早期 `net.IP` 采用可变堆切片 `[]byte`，不可比较、不可作 Map 键，后补建 [`net/netip`](https://pkg.go.dev/net/netip) | `std.net` 首版直接将 `IpAddr`、`AddrPort`、`IpPrefix` 定义为 16–24 字节纯值结构/枚举，零堆分配、不可变、天然支持相等比较与哈希键 |
| **JSON 编解码与运行期反射** | 早期 `encoding/json` 依赖重度运行期反射、默认静默忽略未知字段且存在 `any` 指针陷阱，后演进至 [`encoding/json/v2`](https://pkg.go.dev/encoding/json/v2) | `std.encoding.json` 基于 `std.meta` 受控 `comptime` 结构化反射与类型化 `@json(...)` 注解在编译期生成专用编解码代码，无运行期动态反射开销，默认提供未知字段严格门禁与流式 Token 读写 |
| **上下文传参与无类型键值** | `context.Context` 需在全调用链手动作为首参透传，`WithValue(any, any)` 缺乏编译期类型与依赖可见性 | 语言内置只读双层 `DomainSlot`/`ScopedSlot`，免手写首参、支持单调收紧（`deadline`/`budget`/`fs`/`net.allow_egress`）与逃逸闭包 `AttenuationCap`；自定义扩展采用强类型 `Key[T]` 与 `context.get(KEY)` |
| **并发泄漏与裸锁风险** | `go fn()` 默认无父子生命周期约束；`sync.Mutex` 与受保护数据分离，持锁阻塞易造成尾延迟毛刺 | 并发分支强制收口于 `task.scope`（默认 Fail-Fast）或带背压 `Result[void, SpawnErr]` 的 `Supervisor`；`std.sync.Mutex[T]` 包裹受保护状态，配合 `lint.tail_latency` 静态拦截持锁挂起与写锁 trap 中毒隔离 |
| **内存预算与不可信输入 OOM** | 标准容器与 `io.ReadAll` 缺乏租户级内存上限，恶意超大报文易拖垮整进程或拉高 GC 尾延迟 | 容器与缓冲区默认挂靠 `context.mem`（支持单请求 `ArenaMgr` 软配额熔断）；网络/解压/文件入口强制提供 `LimitReader` 与 `try_with_capacity` 可失败预分配 |
| **并发与分布式仿真测试** | 长期依赖真实 `time.Sleep` 与端口监听导致单测脆弱缓慢，直至后期才补充 [`testing/synctest`](https://pkg.go.dev/testing/synctest) 协程气泡 | 首版内置对标 [FoundationDB](https://apple.github.io/foundationdb/engineering.html) 与 [TigerBeetle VOPR](https://github.com/tigerbeetle/tigerbeetle/blob/main/docs/internals/vopr.md) 的 `std.testing.sim`，原生覆盖多节点虚拟网络故障、时钟漂移与存储掉电恢复边界 |

### 1.3 标准库准入边界：高覆盖但不臃肿

为保持"开箱即用"与"长期可维护性"的平衡，Keel 确立明确的准入与排除准则：

* **必须纳入 `std.*` 的能力（核心范围）**：
  1. **跨生态共享协议与 SPI**：`MemManager` / `TaskManager` / `ErrorManager`、`Reader` / `Writer` / `Closer`、虚拟文件系统 `Fs`、SQL 驱动接口 `sql.driver`、RPC `Service` 契约、结构化日志/追踪/指标接口。
  2. **互联网与云原生核心协议栈**：TCP / UDP / Unix Domain Socket、纯 Keel 异步可取消 DNS、[TLS 1.3（RFC 8446）](https://www.rfc-editor.org/info/rfc8446/)、[HTTP 语义（RFC 9110）](https://www.rfc-editor.org/info/rfc9110/)、[HTTP/1.1（RFC 9112）](https://www.rfc-editor.org/info/rfc9112/)、[HTTP/2（RFC 9113）](https://www.rfc-editor.org/rfc/rfc9113.html)、SSE 流式推送与连接升级原语。
  3. **高频通用编码、现代密码学与压缩归档**：[JSON（RFC 8259）](https://www.rfc-editor.org/info/rfc8259/)、TOML、CSV、URL、Base64、Hex、二进制字节序/Varint、[UUIDv4/v7（RFC 9562）](https://www.rfc-editor.org/info/rfc9562/)、SHA-2/SHA-3/BLAKE3、AES-GCM/ChaCha20-Poly1305、Ed25519/ECDSA/X25519/X.509、Gzip/Deflate/Zstd、Tar/Zip。
  4. **研发全生命周期支撑库**：容器与算法、正则与文本处理、CLI 参数解析、子进程与信号、结构化可观测性（对齐 [OpenTelemetry 规范](https://opentelemetry.io/docs/specs/otel/)）、在线诊断端点、单测/Fuzz/基准/DST 仿真器及 `std.build` 构建图 API。
* **明确不纳入 `std.*` 的内容（Non-Goals）**：
  1. **具体第三方数据库或中间件私有线协议实现**：`std.sql` 提供生产级连接池、事务状态机与行解码契约，但具体 PostgreSQL（如主规范 `build.keel` 示例中的 `pg_wire`）、MySQL 或 Redis 协议驱动作为独立模块演进，避免标准库与数据库服务端版本强绑定。
  2. **重型业务框架与云厂商 SDK**：不内置重型 ORM 查询器、HTML 模板渲染引擎（摒弃 Go `html/template` 在纯后端服务中的维护负担）、桌面 GUI 或位图图像编解码（摒弃 Go `image/*` 历史包）。
  3. **已被淘汰的不安全密码学原语**：不在 `std.crypto` 主命名空间提供 MD5、SHA-1、DES、RC4 等弱算法，防止人类或 AI 编码误用；遗留协议互操作通过显式隔离兼容包承担。

### 1.4 贯穿全标准库的四条横切铁律

1. **零隐式全局状态与 `keel.mod` 权限对齐**：标准库所有涉及外部系统副作用的包（`std.fs`、`std.net`、`std.os.process`、`std.os.env`）均通过 `context` 受控槽位执行，并在 `.bmeta` 中声明对应的包级能力标签（`fs`、`net`、`proc`、`env`），供构建系统与单测沙箱静态核查。
2. **双轨 OOM 与显式配额门禁**：遵循主规范第 3.6 节与 [Rust `std::alloc::handle_alloc_error`](https://doc.rust-lang.org/beta/std/alloc/fn.handle_alloc_error.html) 的分工边界，常规业务构造与容器追加保持无 `AllocErr` 签名（受当前 `context.mem` 配额账本保护）；凡接收外部字节长度的解析器、预分配方法与流读取器，必须提供 `try_*` 可失败接口与显式最大字节/嵌套深度上限参数。
3. **取消安全与幂等关闭协议**：所有持有 OS 句柄、网络连接或池化租约的标准库资源类型，统一实现借用式且幂等的 `close(mut self) Result[void, E]`（无 `.take()` 拔出语义，完美配合 `Option[T]` 置 `None` 与块级 `defer`）；所有可挂起 I/O 操作统一响应 `context.deadline` 与任务取消信号。
4. **纯函数最大化标注**：凡不触碰外部环境的计算、切片解析、编码校验与数据结构纯操作必须标注 `@pure`（并在零堆分配路径标注 `@no_alloc`），既赋能编译期常量折叠与 `comptime` 复用，也为 `keel doc` 与 AI Agent 提供精确副作用边界。

## 2. 标准库分层依赖拓扑与模块全景矩阵

### 2.1 六层单向依赖架构（Strict DAG）

为避免大型标准库内部形成隐式循环耦合，并确保 `@no_alloc` 底层模块与构建工具 VM 可裁剪加载，`std` 严格划分为自底向上的六个单向依赖层（上层仅允许依赖同层无环兄弟包或下层包，由编译器构建本身强制校验）：

* **Layer 0：语言预导入核心与受控编译期反射**（`std.core`、`std.meta`、`std.err`、`std.iter`）—— 定义 `Option[T]`、`Result[T, E]`、`String`、`Bytes`、基础 Trait 契约与编译期反射，零向下依赖。
* **Layer 1：内存管理器、数据结构与文本/数值计算**（`std.alloc`、`std.mem`、`std.collections`、`std.cache`、`std.bytes`、`std.str`、`std.unicode`、`std.math`、`std.fmt`、`std.regex`、`std.semver`）—— 仅依赖 Layer 0 与 `context.mem`（及哈希种子的只读随机源注入），不触碰网络与文件系统。
* **Layer 2：流式 I/O 协议、时间、随机与并发调度原语**（`std.io`、`std.time`、`std.rand`、`std.sync`、`std.task`、`std.runtime`）—— 定义跨生态流接口、结构化并发作用域、同步锁/通道及运行域根引导装配器。
* **Layer 3：数据格式编解码、密码学、压缩归档与可观测性**（`std.encoding.*`、`std.crypto.*`、`std.compress.*`、`std.archive.*`、`std.uuid`、`std.obs.*`）—— 纯流式或内存转换协议层，全部构建于 `std.io`、`std.meta` 与 `context.rng`/`context.trace` 之上。
* **Layer 4：宿主操作系统抽象、虚拟文件系统与网络传输栈**（`std.os.*`、`std.fs`、`std.path`、`std.cli`、`std.net`、`std.net.dns`、`std.net.tls`）—— 收口平台系统调用差异，提供统一可仿真的文件、进程、套接字与安全传输层。
* **Layer 5：服务端应用协议、数据库访问与工程工具链库**（`std.net.http`、`std.rpc`、`std.sql`、`std.debug`、`std.testing`、`std.testing.sim`、`std.build`）—— 面向高并发业务交付与研发验证的顶层生产力套件。

### 2.2 `std.*` 模块全景对标矩阵

| 层级 | Keel 模块路径 | 核心职责与代表类型 / Trait | 对标 [Go std](https://pkg.go.dev/std) 参考包 | 触碰 context / 能力边界 |
| :---- | :---- | :---- | :---- | :---- |
| **L0** | `std.core` (Prelude) | `Option[T]`、`Result[T, E]`、0%-RC 24B `String`/`Bytes`、`Eq`/`Ord`/`Hash`/`Display`/`Evacuable`、`MemManager`/`TaskManager`/`ErrorManager`；`std.err`（`@error` 派生、冷 Slab `AnyError`、`TrapKind`、`isolate`）与 `std.iter`（MVS 惰性迭代器组合子，已移除 `gen fn`） | `builtin`, `cmp`, `errors` | 纯核心契约（长串归属当前 `context.mem` 孤岛，零 RC） |
| **L0** | `std.meta` | 受控编译期反射（仅限显式 `comptime T` 的 `pub` 字段）：`fields[T]()`、`variants[T]()`、`attrs[T, A]()`、安全部分初始化 `Builder[T]` | `reflect`（由编译期静态替代） | 仅 `comptime` 求值预算，零运行期副作用，不破坏 `.bmeta` Early Cutoff |
| **L1** | `std.alloc` | `Allocator`（`alloc`/`try_resize`/`realloc`/`free`）、`PageAllocator`/`ChunkPool`（64KB 对齐页与 `MADV_FREE`/`freeze_chunk`）；内置 `MimallocAllocator`（默认静态内嵌 `mimalloc`）、`OsPageAllocator`、`SystemAllocator`、`FixedBufferAllocator`、`FaultInjectAllocator` | 无直接对应（对标 Rust `std::alloc` / Zig `std.mem.Allocator`） | 不进入 `context`；属 `unsafe` 底层字节/页原语，100% 显式返回 `Result[..., AllocErr]`，由根域引导注入 `std.mem` 与运行时 |
| **L1** | `std.mem` | 世界分级模态孤岛家族：`MutIsland` / `ArenaMgr`、`FrozenIsland`（$O(1)$ 深度冻结）、静默期可选单岛微 GC `LocalGcMgr`、`GlobalSlabMgr`、`LimitMgr`、`UnsafeCell[T]`、字节单位字面量（`64.kb`、`16.mb`） | `runtime` 分配器 + 模态孤岛 | 读写 `context.mem` / 原子分层 `BudgetLedger` |
| **L1** | `std.collections` / `std.cache` | `Vec[T]`、`Map[K, V]`（32 位 `version`/`iter_pin`，禁裸内部指针）、`SlotMap[Tag, T]` + 8B `Handle[Tag]`（替代裸引用复用池）、`LruCache`；`std.cache`（W-TinyLFU 并发缓存，对标 [Caffeine](https://github.com/ben-manes/caffeine)） | `slices`, `maps`, `container/heap` | 动态容器挂靠 `context.mem`；跨孤岛带出显式走 `evacuate` |
| **L1** | `std.bytes` / `std.str` | `ByteBuf`、`StringBuf`、`@view struct BytesCursor`、零拷贝分割/前缀匹配/大小写与搜索 | `bytes`, `strings` | 只读操作 `@pure @no_alloc`；缓冲扩容走 `context.mem` |
| **L1** | `std.unicode` / `std.fmt` | UTF-8 校验与码点迭代、零分配数值解析与格式化、`FormatWriter` | `unicode/utf8`, `strconv`, `fmt` | 写入外部 `Writer` 时继承其错误与分配契约 |
| **L1** | `std.math` / `regex` / `semver` | IEEE 754 数学函数、128 位定点数 `Decimal`（对标 [BigDecimal](https://docs.oracle.com/javase/8/docs/api/java/math/BigDecimal.html)）、线性时间保证 `Regex`；新增 `std.semver`（语义化版本解析与约束求解，对标 [semver](https://github.com/dtolnay/semver)） | `math`, `math/big`, `regexp` | `@pure`（编译正则与版本解析分配计入 `context.mem`） |
| **L2** | `std.io` | `Reader`、`Writer`、`Closer`、`Seeker`、`BufReader`、`BufWriter`、`LimitReader`、`Pipe`、`copy`；补充零拷贝背压帧管道 `std.io.pipe`（对标 [System.IO.Pipelines](https://learn.microsoft.com/en-us/dotnet/standard/io/pipelines)） | [`io`](https://pkg.go.dev/io), `bufio` | 协议本身中立；底层流按实现记录 `may_suspend` |
| **L2** | `std.time` | 单调 `Instant`、`Duration`、墙上 `Timestamp`/`DateTime`、时区；补充完整时区与日历跨度 `ZonedDateTime` / `Span`（对标 `java.time` 与 [jiff](https://github.com/burntsushi/jiff)）、`Timer`、`Ticker`、`sleep` | `time` | `now` 读 `context.clock`；`sleep` 挂靠 `context.io` + `deadline` |
| **L2** | `std.rand` | 密码学安全 `Csprng`（绑 `context.rng`）、确定性高速 `Pcg64`/`WyRand`、分布采样与洗牌 | `crypto/rand`, `math/rand/v2` | 默认读取 `context.rng`（DST 自动注入确定性源） |
| **L2** | `std.sync` | 包裹状态 `Mutex[T]`、`RwLock[T]`、`UpgradableRwLock[T]`、`CoMutex[T]`、`ShardedMap[K, V]`、按语义收敛的 4 种通道（有界 `Channel[T]`、`oneshot[T]`、`watch[T]`、`broadcast[T]`）、`atomic`、`Once[T]`、`OnceMap[K, V]`、`Semaphore`、`SingleFlight[K, V]`、`Completion[T]`、`Shutdown` | `sync`, `sync/atomic`, `x/sync/singleflight` | 经 CurrentCarrier Park/Waker 挂起，自动订阅 `context` 粘滞取消与 `deadline`（默认可挂起） |
| **L2** | `std.task` / `std.runtime` | `task.scope`、`OsThreadTaskMgr`、`WorkStealingTaskMgr`、`LocalTaskMgr`、`SimTaskMgr`、`CancelSource`、`Supervisor`；轻量有界邮箱状态机 `std.actor`、`Runtime.boot` 引导装配 | `runtime`, `errgroup` | 管理 `context.task` / `context.err` / `DomainScope`，区分 `context.task`（Spawner）与 Current Carrier |
| **L3** | `std.encoding.*` / `validate` / `schema` | `json`、`toml`、`csv`、`binary`、`base64`、`hex`、`url`、`std.uuid`；新增 `std.validate` 与 `std.schema`（编译期声明式校验与 [JSON Schema Draft 2020-12](https://json-schema.org/draft/2020-12) 导出，对标 [Jakarta Bean Validation](https://beanvalidation.org/)） | [`encoding/json/v2`](https://pkg.go.dev/encoding/json/v2), `encoding/binary`, `encoding/csv`, `net/url` | 编译期派生编解码与校验，无外部环境依赖 |
| **L3** | `std.crypto.*` | `sha2`、`sha3`、`blake3`、`hmac`、`hkdf`、`aes_gcm`、`chacha20_poly1305`、`ed25519`、`ecdsa`、`x25519`、`x509`、`SecretBytes` | `crypto/*`, `crypto/x509` | 密钥生成读 `context.rng`；`SecretBytes` 受安全 lint 保护 |
| **L3** | `std.compress.*` / `archive.*` | 流式 `gzip`、`deflate`、`zstd`；归档 `tar`、`zip`（强制解压配额防炸弹） | `compress/gzip`, `archive/tar`, `archive/zip` | 纯流式计算 + `context.mem` 窗口分配 |
| **L3** | `std.obs.*` | 结构化日志、分布式追踪 Span、分片指标与 OpenMetrics 导出；新增 `std.obs.jfr`（常驻每核环形缓冲飞行记录仪，对标 [JDK Flight Recorder](https://docs.oracle.com/en/java/javase/25/jfapi/index.html)） | [`log/slog`](https://pkg.go.dev/log/slog), `runtime/metrics` | 读写 `context.trace` 与 `context.clock` |
| **L4** | `std.fs` / `std.path` | `Fs` Trait、`Dir`、`File`（含跨平台 `read_at`/`write_at`）、`ReadDir`、`OpenOptions`、`AtomicFile`、`TempDir`、UTF-8 优先 `PathView`/`PathBuf`；四套同构后端 `OsFs`/`MemFs`/`EmbedFs`/`SimFs` 与 VFS `MountFs` | `io/fs`, `os`, `path/filepath`, `embed` | 独立 `context.fs` 能力槽位（对应 `fs` 权限，支持 `with (fs: sub_dir)` 单调收窄）；底层异步调用经 `context.io` 调度 |
| **L4** | `std.os.*` / `cli` / `config` | `process`、`signal`、`env`、`@cli` 编译期强类型命令解析器；新增 `std.config`（多源分层配置加载与启动校验，对标 Spring ConfigurationProperties 与 [Figment](https://github.com/sergiobenitez/figment)） | `os/exec`, `os/signal`, `flag` | 分别要求 `proc` / `env` 能力；信号接入 `Supervisor` |
| **L4** | `std.net` / `dns` / `tls` | `IpAddr`/`AddrPort`、`TcpStream`、`UdpSocket`、纯 Keel DNS、[TLS 1.3（RFC 8446）](https://www.rfc-editor.org/info/rfc8446/) | `net`, [`net/netip`](https://pkg.go.dev/net/netip), `crypto/tls` | 要求 `net` 能力；全面兼容 `SimIo` |
| **L5** | `std.net.http` | `Method` / `Status` / `Version` / `Headers` / 非泛型 `HttpBody`、[HTTP/1.1](https://www.rfc-editor.org/info/rfc9112/) 与 [HTTP/2](https://www.rfc-editor.org/rfc/rfc9113.html) Server/Client、ALPN+mTLS 开箱即用 HTTPS、RST\_STREAM 取消联动与 Rapid Reset 防御、基数树 `Router`、6 个内置中间件、SSE、`HttpMgr` 请求级 Arena 托管 | [`net/http`](https://pkg.go.dev/net/http), `net/http/httptest` | 要求 `net` 能力；自动联动 `deadline`、`trace` 与 `HttpMgr` |
| **L5** | `std.rpc` / `resilience` / `sql` | 通用 `Service[Req]`；新增 `std.resilience`（限流、熔断、舱壁隔离、抖动重试与 Hedging，对标 [Resilience4j](https://github.com/resilience4j/resilience4j) 与 [Tower](https://github.com/tower-rs/tower)）；SQL 连接池与显式 `DbTx` | `net/rpc`, [`database/sql`](https://pkg.go.dev/database) | 连接池与 RPC 调用受 `deadline` 与 `trace` 约束 |
| **L5** | `std.testing` / `sim` / `build` / `debug` | 结构化断言、Fuzz、P999 `Bench`、多节点 `sim.Universe`、`Build`/`LazyPath`、在线 `pprof`/Manager 诊断页 | [`testing`](https://pkg.go.dev/testing), [`testing/synctest`](https://pkg.go.dev/testing/synctest), `net/http/pprof` | 测试运行器注入独立 `TestDomain` / `SimDomain` |

#### 2.2.1 `std.str`、`std.unicode` 与 `std.regex`（文本边界、Unicode 16.0.0 与线性时间正则）

* **Unicode 数据版本**：v0.1 固定采用 **Unicode 16.0.0** 数据及其校验摘要。`std.str` 字节偏移严格按 UTF-8 寻址，切片操作校验码点边界；码点与扩展字素簇（Extended Grapheme Cluster）迭代返回绑定输入生命期的范围/视图，**不承诺 `O(1)` 字符下标索引**。
* **`std.unicode`**：提供码点属性、扩展字素簇边界切分与 **NFC** 规范化（切分耗时与输入长度呈线性关系）；提供带显式挂起段上限与输出上限的有界规范化写入器（超长组合序列返回类型化错误）。基础文本层仅保留紧凑通用表，切分与规范化表按需链接并记录各目标平台的链接体积增量；区域排序（Collation）、裁剪与其余规范化形式延后。
* **`std.regex`**：提供 `compile`、`isMatch` 与首次匹配 `find`（返回 UTF-8 码点边界的字节偏移捕获区间）。支持字面量、字符类、分组、分支选择、锚点、贪婪/惰性重复及受限 Unicode 属性子集；采用源码顺序分支优先的 leftmost-first 语义（未参与匹配的分组缺失，空参与分组返回零长度区间）。编译期拒绝反向引用、环视（lookaround）及需要无界回溯的构造，并限制模式字节数、展开状态数、重复展开与捕获/暂存空间：对长度 `n` 的输入、已准入程序规模 `s` 与捕获数 `c`，识别复杂度保证 `O(n·s)`、捕获提取至多 `O(n·s·(c+1))`，绝不在每个输入位置重启整趟搜索。替换模板与全匹配迭代延后。

#### 2.2.2 `std.math`、`Decimal` 与 `std.rand`（便携 IEEE 原语、定点十进制与确定性随机）

* **`std.math`**：提供按位宽区分的 IEEE 754 分类、`abs`、`minNum`/`maxNum`、向下/向上/向零取整、四舍五入至偶数（ties-to-even）及正确舍入平方根。明确每项操作的符号零、无穷大与 NaN 行为（`minNum`/`maxNum` 在单 NaN 时返回数值操作数、双 NaN 返回规范安静 NaN；零值平局时 `minNum` 取 `-0.0`、`maxNum` 取 `+0.0`；`sqrt(-0.0) == -0.0`，负有限输入返回规范安静 NaN；保留次正规数）。支持平台须产出比特级一致结果，禁止会改变上述结果的 `fast-math` 重结合或隐式乘加融合；超越函数可移植保证延后。
* **定点十进制 `Decimal[S]`**：上表矩阵中 `std.math` 远期目标为 128 位 `Decimal`；作为 v0.1 候选首版切分（待最终审批确认），`Decimal[S]` 采用**带溢出检查的 64 位有符号尾数 + 常量小数位标度 `S ∈ 0..18`**，支持精确解析/格式化、同标度比较/加减与显式检查重标度（精确解析拒绝多余非零小数位；降标度须显式指定 `ties-to-even` 或 `toward-zero`；中间计算或最终结果溢出返回类型化错误）。通用乘除、混标度推导与隐式浮点转换延后。
* **`std.rand`**：严格隔离**显式播种的确定性仿真引擎**与**生产熵源能力**。仿真引擎固定为版本化 **`ChaCha8`**（256 位种子、64 位具名流 ID、从 0 起始的 64 位块计数器、小端字/字节消费，公开状态字布局、种子映射及混宽读取的单一连续字节流规则，计数器耗尽前报错而不回绕）；任务流 ID 由调度器/仿真器稳定分配（脱离载体与调度顺序），有界整数采用拒绝采样，`[0, 1)` `f64` 取高 53 个随机比特，重放元数据同时锁定引擎与采样算法版本。生产熵源显式可失败、具副作用且受运行域授权；仿真模式须注入脚本化熵提供方，否则返回 `EntropyUnavailable`，绝不穿透读取宿主熵源（TLS/密码学消费见 §6.2 与 §7.1）。

> 注：`std.cli` 的类型化命令解析契约见 [§4.2.3 类型化 CLI 解析](#423-类型化-cli-解析stdcli)。

## 3. 核心底座、内存管理器家族与容器体系（Layer 0 & Layer 1）

### 3.1 `std.core` 最小预导入集与 `std.meta` 编译期反射

预导入（Prelude）严格控制在高频代数类型与基础能力契约内，避免污染业务命名空间：

* **无锁原子类型**：标准库底层提供 `Atomic[T]`，支持 `Relaxed` / `Acquire` / `Release` / `AcqRel` / `SeqCst` 内存序。
* **值与容器基础**：基础标量（支持 [Rust 风格显式溢出控制方法族](https://doc.rust-lang.org/book/ch03-02-data-types.html)`.checked_*`、`.wrapping_*`、`.saturating_*`、`.overflowing_*` 与浮点 `.total_cmp`）、**0%-RC 24 字节 German `String` / `Bytes`**（`SSO <= 23B` 内联 | 静态字面量 | `context.mem` 孤岛堆指针，全链路零原子引用计数）、`Option[T]`（`Some` / `None`）、`Result[T, E]`（支持 `E1 | E2` 无序幂等错误联合）、`Vec[T]`、`Map[K, V]`、`SlotMap[Tag, T]`。
* **核心契约 Trait**：`Eq`、`Ord`（返回 `Ordering`）、`Hash`（向抽象 `Hasher` 喂入字节）、`Display`、`Debug`、`Evacuable`（跨临时孤岛显式 `scratch.evacuate(dto)` 深拷贝契约，替代早期假 `@derive(copy_from)`）、三层显式转换契约 `@pure trait From[T]` / `TryFrom[T]`、`std.ops` 封闭运算符 Trait（禁隐式 `Deref`），以及 `MemManager` / `TaskManager` / `ErrorManager`。
* **通用基础错误**：`AllocErr`、`CancelErr`、`TimeoutErr`、`TrapKind`、`TrapInfo`、`std.err.isolate` 与边界收敛容器 **`AnyError`**（v1.0 实现为分离式不可变移动专用冷 Slab 数据包，天然 `ModeCrossing`、0% RC、禁止嵌入 `ArenaMgr` 结构体，可安全跨临时池销毁经 `try` 向上传播）。
* **`std.meta` 结构化反射**：提供仅在 `comptime` 求值期对显式 `comptime T` 可用的**`pub` 字段限定**内省接口（`meta.type_name[T]()`、`meta.fields[T]()`、`meta.variants[T]()`、`meta.Builder[T]`），修改私有字段不破坏跨包 `.bmeta` Early Cutoff。`Builder[T]` 维护已完成字段位图，中途 `try`/取消/`trap` 时自动逆序清理已初始化字段。
* **`std.fmt` 格式说明与写入器契约**：
  * **格式说明子集**：`f"..."`（及底层 `formatTo(writer, ...)`）在 v0.1 支持 `{expr}`（`Display`）、`{expr:?}`（`Debug`）、`{expr:x}` / `{expr:X}`（整数十六进制）与 `{expr:.Nf}`（定点小数输出，字面量 `N ∈ 0..18`）；宽度、对齐、Locale、动态精度与隐式格式转换延后。格式化器在插值空洞处静态分派。
  * **数值格式确定性**：内置数值输出与宿主 Locale 无关，舍入采用四舍五入至偶数（ties-to-even），保留 `-0.0`；常规浮点 `Display` 输出对应位宽的最短往返（shortest round-tripping）表示；非有限值拼写固定为 `nan`、`inf` 与 `-inf`。
  * **写入器与效果边界**：`formatTo(writer, ...)` 增量写入并在失败时返回写入器的类型化错误（失败前已写入的前缀可见；写入有界缓冲超限返回空间不足错误）；`f"..."` 按当前 `context.mem` 分配规则构造 `String`。标记 `@no_alloc` 的格式化调用要求写入器、格式化器与**所有空洞表达式**均不分配；`@pure` 调用额外要求上述全部环节满足纯度契约（文件写入器或空洞读取 `context.clock` 均阻断纯度）。

### 3.2 `std.alloc`（底层字节/页分配器）与 `std.mem`（受管对象管理器）两层正交分层

为确保内存管理层级清晰、契约正交（关联 GitHub Issue [\#29](https://github.com/jihuayu/keel/issues/29)），Keel 明确划分底层字节/页分配抽象与上层受管对象生命周期：

1. **`std.alloc` 职责与原语**：专注于无强类型无生命周期的原始字节块分配（`Allocator` Trait，包含 `alloc` / `try_resize` 原地扩缩容 / `realloc` / `free`）与 64KB 固定对齐 Chunk / 守护页虚拟栈（`PageAllocator` / `ChunkPool`，支持 `MADV_FREE` 懒回收与收尾超时 `freeze_chunk` 隔离）。`std.alloc` 属于 `unsafe` 底层原语，不直接绑定 `context.mem`，且所有方法均显式返回 `Result[..., AllocErr]`。
2. **`std.mem` 职责与分层关系**：构建于 `std.alloc` 之上，面向业务与 `context.mem` 提供安全受管对象生命周期、代际/借用守卫、多租户配额与双轨 OOM 策略。
3. **M2/阶段一默认生产分配器引擎**：底层采用静态内嵌的 **`mimalloc`**（`MimallocAllocator`，依托 `mi_heap_t` 一等隔离堆、纯 C11 单文件零 `autoconf` 跨平台内嵌与 `mi_expand` 原地扩容），同时保留 `SystemAllocator`（兼容 ASan/TSan 辅助诊断）、`FixedBufferAllocator`（服务 `@no_alloc` 路径）、`FaultInjectAllocator`（供 `keel test` 注入 `AllocErr` 验证 OOM 恢复），并保持 Trait 可插拔以便未来切换纯 Keel Slab 或 `jemalloc`。

主规范第 3.1 节确立"栈上皆局部值（`let`），堆上皆归 Manager（mgr）"，语言核心仅定义 MemManager Trait，而由 std.mem 提供覆盖全场景的标准管理器结构体，使业务团队无需自行编写底层分配器：

4. **`GlobalSlabMgr`（默认生产根内存管理器）**：采用核本地无锁小对象缓存配合全局大小分级页池，服务进程常驻配置、路由表与长生命周期共享结构，实时导出 `MgrStats`。
5. **`ArenaMgr` / `ArenaIsland`（请求与批处理线性模态孤岛）**：`O(1)` 指针递增分配，`free_raw` 为空操作；支持 `m.with_mut(|root| ...)` 封装激活、退出后 `O(1)` 整块复位、`freeze(move m) -> FrozenIsland[Root]` $O(1)$ 深度冻结为跨核共享只读孤岛，以及 `parent.adopt(move child)` $O(\text{chunks})$ 拼接归并子任务孤岛。
6. **`LocalGcMgr`（v1.0 可选单岛静默微 GC）**：面向带环长驻对象图（AST、工作流图、有状态会话树）的显式可选单岛托管器；**仅在退出 `with_mut` 后的静态静默点**从 `island.root` 执行精确非移动分箱标记-清除（使用静态 `TypeTraceInfo` + `chunk->mgr_id` 过滤），零 LLVM 栈图、零写屏障、零安全点，与 `ArenaMgr` 共享完全相同的无开销机器码。
7. **`LimitMgr[M: MemManager]`（多租户原子分层配额装饰器）**：包装任意父级 `MemManager` 并接入原子分层 `BudgetLedger`；超限时对常规 `new` 触发强类型 `TrapKind.QuotaExceeded`（由 `std.err.isolate` 隔离并映射 413/429），对显式 `try_new` / `try_reserve` 无损返回 `AllocErr.BudgetExceeded`。
8. **`UnsafeCell[T]` 与复用池分工**：`std.mem.UnsafeCell[T]` 供标准库同步原语/底层容器在局部 `unsafe` 内封装内部可变状态（配合 MVS `mut self` 字段投影，彻底告别 `handle: i64` 胶水模式）。对于需要高频单对象创建/销毁复用的有状态连接/会话池，**v1.0 禁止产出裸 8B `ref` 指针（取消早期裸引用 `PoolMgr` 及 64KB 代际检查），统一使用 `std.collections.SlotMap[Tag, T]` + 8 字节代际句柄 `Handle[Tag]`**。

### 3.3 `std.collections`：托管感知动态容器、定长容器与代际图容器

Keel 容器设计同时兼顾日常业务人体工学、防 HashDoS 安全与 `@no_alloc` 硬实时路径：

* **托管感知动态容器（`Vec[T]`、`VecDeque[T]`、`Map[K, V]`、`Set[T]`、`BTreeMap[K, V]`、`BinaryHeap[T]`）**：
  * 容器头可驻留栈帧或孤岛字段，动态缓冲区自动向当前 `context.mem` 申请；**禁止对外暴露裸内部元素指针**（消除扩容重分配悬垂），迭代采用 32 位 `version` 校验防迭代期结构修改，词法 `.update(key, |mut v| ...)` 采用 32 位 `iter_pin` 守卫防重入改结构。
  * 双轨 API 对称设计：每个可能触发扩容的写操作均成对提供常规无错方法与边界可失败方法（例如 `push(val)` 与 `try_push(val) -> Result[void, AllocErr]`、`reserve(n)` 与 `try_reserve(n) -> Result[void, AllocErr]`）。
  * **确定性可切换哈希种子**：`Map[K, V]` 创建时默认从 `context.rng` 获取随机种子抵御 HashDoS；在 `test.sim` 仿真域中 100% 确定性重放。
* **跨孤岛安全缓存容器（`LruCache[K, V]` / `ShardedCache[K, V]`）**：
  * 键类型为纯值不可变类型；`LruCache.put_evacuated` 在类型签名上约束 `V: Evacuable`，显式将 DTO 从短命请求孤岛撤离至缓存专属孤岛，物理阻断短命引用污染长命缓存。
* **`@no_alloc` 纯栈定长容器（`struct FixedVec[T, const N: usize]`、`FixedMap[K, V, const N: usize]`、`RingBuf[T, const N: usize]`）**：
  * 底层存储完全内联于结构体自身，零堆分配，满容写入显式返回 `Result[void, CapErr]`，专供协议帧头组装、热路径指标聚合与 `@no_alloc` 函数使用。
* **一等复用池与代际句柄图容器（`SlotMap[Tag, T]` 与 `Handle[Tag]`，R4）**：
  * 针对复用对象池（连接槽、会话槽）及双向链表、定时器时间轮、图结构等带环可变结构，提供基于 8 字节纯值结构 `Handle[Tag] { idx: u32, gen: u32 }`（类型参数 `Tag` 防止跨表错用下标，`Option[Handle[Tag]]` 享非零代际空位压缩）的 `SlotMap[Tag, T]`，彻底取代裸指针复用池，节点移除后旧 `Handle[Tag]` 查询确定性返回 `None`。
* **双端队列与优先队列（`VecDeque[T]` 与 `BinaryHeap[T]`）**：
  * v0.1 首批扩展容器交付 `VecDeque[T]`（两端可失败入队、可选出队/窥视、头至尾顺序迭代）与最大堆 `BinaryHeap[T]`（显式且确定性的全序比较、可失败入队、窥视与出队；v0.1 不公开底层数组迭代器）。
  * 相同全序比较器与操作历史在所有支持平台上必须产生完全一致的出队序列（同优先级元素不保证 FIFO，需 FIFO 的调用方应在排序键中附带单调序号；静态/运行期拒绝含未处理无序 `NaN` 的比较）。两类容器在扩容与环形回绕时均保留创建时的 `MemManager`，扩容失败保证原有元素、顺序与清理义务完好无损；存在存活迭代器或元素借用期间静态/运行期禁止结构性修改。
  * `BTreeMap`、`FixedMap`、`RingBuf`、`SlotMap` 与 `SmallVec` 延后至后续迭代（未来 `SlotMap` 须校验所有者身份与代际号，并在代际回绕可能复活旧句柄前退休对应槽位；当前不暴露公开句柄内部表示）。

```
package demo.collections

import std.collections.{Vec, FixedVec, LruCache}
import std.mem.ArenaMgr

// @no_alloc 路径使用纯栈定长容器，超容通过 Result[..., CapErr] 显式返回
@pure @no_alloc pub fn parse_ports(raw: []u16) Result[FixedVec[u16, 8], CapErr] {
    let mut out = FixedVec[u16, 8].new()
    for p in raw {
        if p > 0 { try out.try_push(p) }
    }
    return Ok(out)
}

// 边界网络入口：不可信条目数使用 try_with_capacity 优雅拒绝超大请求
pub fn decode_batch_ids(count: usize) Result[Vec[u64], AllocErr] {
    let mut ids = try Vec[u64].try_with_capacity(count)
    for i in 0..count {
        ids.push(i.as_u64())
    }
    return Ok(move ids)
}
```

## 4. 统一流式 I/O 协议与能力化宿主抽象（Layer 2 & Layer 4）

### 4.1 `std.io`：零逃逸流式组合协议

借鉴 [Go `io` 包](https://pkg.go.dev/io) 极简接口组合哲学，`std.io` 以四个小而正交的 Trait 串联整个标准库的数据流转，并利用 Keel 无 `async` 染色有栈协程优势，使同一套 Trait 同时服务内存缓冲、本地文件、TLS 加密流、HTTP Body 与压缩管道：

```
package std.io

pub enum IoErr {
    UnexpectedEof,
    BrokenPipe,
    ConnectionReset,
    TimedOut,
    Canceled,
    Interrupted,
    PermissionDenied,
    ReadOnly,
    NotFound,
    InvalidData(reason: String),
    LimitExceeded(limit: usize),
    Os(code: i32),
}

pub trait Reader {
    // 借用调用方切片写入；返回 Ok(0) 明确代表正常流结束（EOF），仅当 buf.len == 0 时例外。
    fn read(mut self, buf: []mut u8) -> Result[usize, IoErr | CancelErr]

    fn read_exact(mut self, buf: []mut u8) -> Result[void, TransferErr] { ... }
}

pub trait Writer {
    fn write(mut self, buf: []u8) -> Result[usize, IoErr | CancelErr]
    fn write_all(mut self, buf: []u8) -> Result[void, TransferErr] { ... }
    fn flush(mut self) -> Result[void, IoErr | CancelErr] { return Ok(()) }
}

pub trait Closer {
    // 借用式且必须幂等：重复调用 close 返回 Ok(())，完美适配块级 defer 与 Option 置 None
    fn close(mut self) -> Result[void, IoErr]
}
```

关键工程增强包括：

1. **防炸弹限流读取器 `LimitReader` 与有界 `read_to_bytes`**：`std.io` **不提供无上限的裸 `read_all(r)`**，而是提供强制显式传入 `max_bytes: usize` 的 `io.read_all_bounded(mut r, max_bytes: 4.mb)`（超限立即停止读取并返回 `IoErr.LimitExceeded`），从源头杜绝类似 `ioutil.ReadAll` 在公网服务中被大包打爆内存的事故。`read_exact` / `write_all` 半途遭遇错误或取消时返回携带已完成字节进度的 `TransferErr { transferred: usize, cause: IoErr | CancelErr }`，且通用连接池 `ConnPool[C]` 遇到半写中断或超时取消致帧边界不明时自动将租约连接标为 `Tainted` 销毁逐出。
2. **零拷贝窥视缓冲 `BufReader`**：除标准缓冲读外，提供返回栈受限视图或只读切片的 `fill_buf` / `consume`，使 HTTP Header 行解析与 JSON 流式词法分析无需逐字节拷贝。
3. **内核零拷贝通道与 `io_uring` `@unique IoBuf` DMA 所有权（R6）**：当源与目标支持内核直传且未包裹加密转换时，`IoEngine` 下沉至 `sendfile`/`splice`。在 Linux `io_uring` 完成式异步路径上，严禁提交孤岛 `ref` 或栈切片给内核 SQE，标准库提供 `std.io.IoBuf`（`@unique` 堆/注册页缓冲）与 `InFlightIo`（`move` 移交缓冲区给内核，完成时归还，取消或 `trap` 时转交当前载体孤儿 CQE 回收表直至内核 CQE 到达后物理释放）。

### 4.2 `std.fs` 与 `std.os`：虚拟文件系统、编译期内嵌与宿主流控

**（一）`context.fs` 与 `context.io` 分层交互契约**
`context.io` 收敛为运行域底层异步调度驱动（`IoEngine`），`context.fs` 作为独立 `Fs` Trait 能力槽位纳入 `DomainScope`，并在 `ScopedSlot` 允许 `with (fs: sub_dir)` 或先解包 `let ro = try dir.read_only(); with (fs: ro) { ... }` 进行单调收窄（禁换底层引擎）；句柄绑定创建域 `IoEngine`，每次可挂起操作动态读取调用点 `CurrentCarrier` 与 `ScopedSlot`（`deadline`、`CancelState`、`trace`、`budget`）；`Fs` 内部元数据归属域级内存池，返回业务的 `Bytes` 与目录项从调用点 `context.mem` 分配。受益于编译器通用的 Context 槽位去虚化与内联优化 Pass，封闭世界 Release AOT 下单态 `context.fs`（含静态组合 VFS 装饰器如 `MetricsFs[OsDir]`）可完全内联为直接调用。

**（二）对象安全的 `Fs` Trait 最小原语集（参考 Rust `std::fs` + `cap-std`）**

```
pub trait Fs {
    fn open(self, path: PathView, opts: OpenOptions) -> Result[File, IoErr]
    fn open_dir(self, path: PathView) -> Result[Dir, IoErr]
    fn metadata(self, path: PathView) -> Result[Metadata, IoErr]
    fn symlink_metadata(self, path: PathView) -> Result[Metadata, IoErr]
    fn read_dir(self, path: PathView) -> Result[ReadDir, IoErr]
    fn create_dir(self, path: PathView) -> Result[void, IoErr]
    fn create_dir_all(self, path: PathView) -> Result[void, IoErr]
    fn remove_file(self, path: PathView) -> Result[void, IoErr]
    fn remove_dir(self, path: PathView) -> Result[void, IoErr]
    fn remove_dir_all(self, path: PathView) -> Result[void, IoErr]
    fn rename(self, from: PathView, to: PathView) -> Result[void, IoErr]
    fn sync_dir(self, path: PathView) -> Result[void, IoErr]
    @no_suspend fn read_only(self) -> Result[Dir, IoErr]
}
```

`Dir` 实现 `Fs` + `Closer`；`OsFs` 根目录与子目录统一复用具体类型 `OsDir`（底层基于 `openat2(RESOLVE_BENEATH)` 的扁平 `dirfd`，防 `..` 与符号链接越界，且嵌套 `with (fs: sub_dir)` 零包装层叠加）；只读后端（`EmbedFs` / `read_only()`）实现同一 `Fs` Trait，写操作统一返回 `IoErr.ReadOnly`；顶层便捷函数（`std.fs.read_bounded(path, max_bytes)`、`std.fs.write_atomic(path, data)`）透传 `context.fs` 且强制有界。

**（三）具体句柄与无 `Drop` 清理契约**
`pub struct OpenOptions`：采用带默认值字段的声明式纯值构造（`read`/`write`/`append`/`create`/`create_new`/`truncate`/`mode`），无需 Rust 式可变 Builder 链。
`@unique @must_use pub struct File`：实现 `Reader`/`Writer`/`Seeker`/`Closer`，直接内置跨平台无状态随机定位读写 `read_at(self, offset: u64, buf: []mut u8)` / `write_at(self, offset: u64, buf: []u8)`（只读借用 `self`，允许并发共享句柄）及 `sync_data`/`sync_all`/`set_len`/`metadata`。
`@unique @must_use pub struct ReadDir`：具体流式目录迭代器句柄（`next(mut self) -> Result[Option[DirEntry], IoErr]` + 幂等 `close(mut self)`），在 `SimFs` 下由确定性种子控制遍历顺序。
`@unique @must_use pub struct AtomicFile` 与 `TempDir`：配合 `using` / `errdefer` 确定性清理——`AtomicFile` 提供 `commit(mut self)`（按序执行 `sync_data -> close -> rename -> dir.sync`）与幂等 `errdefer { af.abort_if_uncommitted() catch |_| {} }`；`File.close()`、`Dir.close()`、`ReadDir.close()` 及 `abort_if_uncommitted()` 在取消态清理中向 `IoEngine` 提交时默认走 `with_cancel_shield` 受控收尾预算，确保超时取消后不漏关 fd 或残留临时文件。

**（四）UTF-8 优先的路径类型（`std.path`）**
`@view pub struct PathView`（栈专用零拷贝合法 UTF-8 路径视图，提供 `@pure @no_alloc` 的 `file_name`/`extension`/`parent`/`strip_prefix`/`components`，逻辑分隔符统一 `/`，拒绝含 NUL 字节路径返回 `IoErr.InvalidPath`）；
`pub struct PathBuf`（不可变 `String` 纯值强类型包装，天然 `Send + Share` 可作 `Map` 键，与 `String` 无损互转无需 `Option`）；
宿主机非 UTF-8 文件名逃生舱：`DirEntry` 同时提供 `name() -> Result[String, Utf8Err]` 与 `raw_name() -> Bytes`。

**（五）四套同构后端与 VFS 组合**
保留并细化 `OsFs`（Linux `io_uring` + `@unique IoBuf` DMA 所有权 + Page Cache 命中 `RWF_NOWAIT` 无挂起快路径 + 非 `io_uring` 平台阻塞卸载线程池回退 + `io.copy` 同属 OS 句柄下沉 `sendfile`/`copy_file_range`）、`EmbedFs`、`MemFs`、`SimFs`（4KB 原子页写 + `File.sync_data()` 与 `Dir.sync()` 分离掉电模型），并补充 VFS 支持：泛型装饰器（如 `MetricsFs[F: Fs]`）可全链路静态内联；动态挂载表 `MountFs` 在 `open`/`open_dir` 解析挂载点后直接返回绑定底层真实后端句柄的 `File`/`Dir`，使高频读写热路径完全绕过挂载表。

* `std.cli` 利用纯值 `struct` 与受控 `comptime` 反射（限定 `pub` 字段）自动生成命令行参数解析与 `--help` 帮助文本。
  * `std.os.signal` 将 `SIGTERM` / `SIGINT` 抽象为可订阅通道并直接提供 `Supervisor.GracefulShutdown` 挂钩，自动串联主规范第 3.1 节规定的逆序停机协议。

**（六）进程与环境变量（`std.os.env` 与 `std.os.process`）**

* **`std.os.env`**：读取经运行域授权的不可变环境变量快照（支持平台上键名大小写敏感）；支持构造显式覆盖层（增删键值）而不执行进程全局修改。边界保留 OS 原始字节并提供受检 UTF-8 转换，静态/运行期拒绝键中含 `NUL`/`=` 或值中含 `NUL`。构建期环境变量读取沿用 [构建规范 §4.5](keel_v0.1_build_spec.md#45-%E4%BE%9B%E5%BA%94%E9%93%BE%E5%AE%89%E5%85%A8%E4%B8%80%E7%AD%89%E5%85%AC%E6%B0%91%E5%8C%85%E7%BA%A7%E8%83%BD%E5%8A%9B%E6%B8%85%E5%8D%95capability-manifest%E4%B8%8E%E5%8D%87%E7%BA%A7%E5%AE%A1%E8%AE%A1) 的 `.env`/`.proc` 声明与输入追踪规则。
* **`std.os.process` 与 `cmd"..."` 降级**：接收受权可执行文件路径、`argv`、环境策略、受限工作目录与显式 `stdio` 继承/管道选项（仅继承本次启动明确授予的句柄，除非显式请求受权搜索策略否则绝不隐式检索环境 `PATH`）。`cmd"..."` 在本模块将带标签字面量 IR 降级为 `argv`：未加引号的空白分隔字面词，引号内字面文本可含空白或为空，整词空洞精确贡献一个参数（含空字符串）；拒绝嵌入词内或引号内的空洞、含 `NUL` 参数及隐式向量展开，Shell 元字符一律作为纯数据传递（启动 Shell 须显式指定可执行文件）。
* **子进程生命周期与回收**：`spawn` 返回绑定运行域的 `@unique` 子进程句柄，`wait` 返回 `Exited(code)` 或 `Signaled(signal)`；取消 `wait` 返回类型化取消错误且子进程仍可继续等待。提供显式 `terminate`、`kill` 与幂等 `close`；关闭仍存活的子进程句柄时释放公开资源并将回收（reap）责任移交至域级有界回收器（`spawn` 时预先保留回收槽位容量，防止高负载下 `close` 丢失子进程回收）。并发等待者观测到同一份已记录终态；能力不足在启动前即拒绝；`test.sim` 仿真重放使用脚本化进程提供方，零宿主进程启动。

**（七）信号订阅（`std.os.signal`）**

* 提供有界、域级授权的中断与终止信号订阅（在运行时侧而非原生信号处理函数内投递）；合并重复挂起信号并暴露合并计数与溢出状态，最后一个订阅句柄关闭时释放订阅。不支持的信号显式失败；同步硬件故障信号仍由 `ErrorManager` 接管。

#### 4.2.3 类型化 CLI 解析（`std.cli`）

* `std.cli.parse` 仅接收 `argv` 切片与经校验的类型化模式（Schema），在不读取环境变量、不启动进程、不打印输出且不退出进程的前提下返回解析值、帮助请求或结构化错误。
* v0.1 支持长选项、布尔开关、类型化标量值、重复字段、位置参数与 `--` 分隔符；拒绝重复标量选项与未知选项名，并在错误中精确报告 `argv` 下标与期望类型。派生宏语法、短选项簇（`-abc`）与 Shell 补全脚本生成延后；自举最小 `argv`/`env`/`stdio`/退出接口不依赖本解析器。

## 5. 时间、并发同步与结构化任务编排（Layer 2）

### 5.1 `std.time`：双轨时钟体系

主规范第 5.1 节与第 11.4 节要求严格区分耗时测量与日历时间：

* **`Instant` 与 `Duration`（时钟域与 UTC）**：非负单调 `Instant` 携带所属时钟域身份，配合带溢出检查的有符号 `Duration`；仅允许同域 `Instant` 相减，跨域比较或相减返回 `ClockDomainMismatch`，算术溢出返回类型化错误。墙上时间跳变绝不影响单调截止时刻；`now` 读取对应 `context.clock` 提供方，算术、格里高利历校验与解析均脱离上下文独立工作，手动时钟与仿真重放通过 `ManualClock` / `SimClock` 完全隔离宿主时钟。
* **严格 RFC 3339 档案**：`Timestamp` 采用纳秒精度 UTC/POSIX 时间，支持 4 位年份 `0001–9999`、必填时区偏移、秒及可选 `1–9` 位小数；解析接受 `Z` 与已知数字偏移并归一化至 UTC，输出统一采用大写 `T`/`Z` 并裁剪多余尾部零。对 `-00:00`（未知偏移）、闰秒 `:60`、非法日期、超精度及越界 UTC 转换分别返回明确诊断。
* **民用时间与版本化时区（`ZoneId`）**：提供 `ZoneId`、不可变版本化 IANA 时区数据提供方（发行与重放元数据须锁定 `tzdb` 版本与数据摘要）、`atInstant` 与 `resolveLocal`（未知时区或版本返回类型化失败）。本地时间折叠（Fold）须指定 `Earlier` / `Later` 或返回包含双候选时刻的 `Ambiguous`；缺失间隙（Gap）返回 `Nonexistent` 及跃迁边界，绝不静默偏移（例如 `America/New_York` 中 `2024-03-10 02:30` 为 `Nonexistent`，`2024-11-03 01:30` 对应 `05:30Z` 或 `06:30Z`）。日历跨度 `Span` 算术、周期重复与宿主时区自动发现延后。

### 5.2 `std.sync`：载体无关同步底座、锁家族、4 种收敛通道与协调套件

* **载体无关同步底座（Current Carrier & Waker）**：
  * `std.sync` 所有同步原语统一采用“无竞争用户态原子 CAS 快路径 + 竞争时栈上侵入式 `WaitNode` 与自描述 2 字 `Waker` 挂起慢路径”。通过 Current Carrier 机制实现 OS 线程（带超时 `futex` / `ulock` / `WaitOnAddress`）、有栈协程（切栈 + 时间轮）与 `std.testing.sim` 仿真器之间的无缝切换，原生支持 OS 线程与协程安全混用同一把锁或同一个 `Channel`。
  * 所有阻塞等待自动订阅 `TaskScope` 内置的 `CancelState` 与 `context.deadline`，挂起时自动关联 `context.trace` 并由 `MutexGuard` 维护协程局部 `shared_write_lock_depth` 计数以支撑锁中毒决策。
* **状态绑定锁家族（`Mutex[T]`、`CoMutex[T]`、`RwLock[T]`、`UpgradableRwLock[T]`、`ShardedMap[K, V]`）**：
  * 受保护数据物理内嵌于锁容器内部（底层依托 `UnsafeCell[T]`），仅通过 `lock(mut self)` 获取带 `@unique @must_use` 标记的栈守卫 `MutexGuard[T]` 取得可变视图。`Mutex[T]` 采用短自旋结合载体感知慢路径，编译期禁止持锁期间调用可挂起函数（要求临界区 `@no_suspend`）；确需跨挂起点的场景显式使用 `CoMutex[T]`。此外提供 `RwLock[T]` 以及支持原子读升级为写锁的 `UpgradableRwLock[T]`（消除先释放读锁再抢写锁的中间竞态）。
* **按语义收敛的 4 种通道（不拆 `mpsc`/`spmc`/`mpmc`）**：
  * 为降低选型与 AI Coding 心智负担，点对点竞争消费统一收口为默认有界的 `Channel[T].bounded(cap)`。另按正交语义提供 3 种专用通道：（1）`oneshot[T]`（一对一单次交付，适配 `std.actor` 请求-响应）；（2）`watch[T: ModeCrossing]`（最新不可变状态观察，读端自动合并中间更新）；（3）`broadcast[T]`（有界全量多播，适配事件总线与 SSE 扇出）。原生 `select` 统一支持多通道、定时器与粘滞电平 `canceled` 分支。
* **协调与工作合并套件（吸收自 [Apache Asyncband](https://github.com/apache/asyncband)）**：
  * 在现有的 `SingleFlight[K, V]`、`Semaphore` 与 `Once[T]` 基础上，补充：`Completion[T]`（单次发布结果供任意数量当前/未来观察者读取）、`Shutdown`（广播停机并等待所有完成守卫释放，支撑 `Supervisor.shutdown` 逆序停机）与 `OnceMap[K, V]`（按 Key 合并并发初始化并持久保留，补齐 `Once` 与 `SingleFlight` 之间的空白）。
* **并发不变式与刻意排除项**：
  * 参考 [Apache Asyncband 的 Loom 模型检查实践（Issue \#185）](https://github.com/apache/asyncband/issues/185)，要求在 `std.testing.sim` 中验证等待者入队与释放竞态不丢唤醒、队头取消接力唤醒后续等待者（Queue-head cancellation）以及 `Once` / `OnceMap` 在取消或单协程 `trap` 后复位允许重试。明确不纳入裸 `WaitGroup`（统一收口至 `task.scope` 防绕过结构化并发）与 `Condvar`/`Barrier`/`Phaser`（底层算法库可基于 `Park/Waker` 自建）。

在主规范第 4.2 节 task.scope 与附录 A.9 TaskManager 基础上，std.task 提供四类标准 TaskManager 实现与高层并发编排原语：

1. **`OsThreadTaskMgr`（OS 线程载体）**：默认系统线程载体，取消与 `sleep` 走带超时 `futex` 而非 POSIX 信号，适用于纯 OS 线程并发环境。
2. **`WorkStealingTaskMgr`（`.isolated` 模式）**：多核工作窃取有栈协程池，支持每协程局部缓存与空闲栈按水位回收，适用于通用业务微服务。
3. **`LocalTaskMgr`（`.local` 单核亲和模式）**：Thread-per-Core 架构底座，绑定独立 `io_uring` / `kqueue` 实例，同核协程间共享状态免原子锁开销。
4. **`SimTaskMgr`（确定性调度器）**：`test.sim` 单线程确定性调度器，由统一 PRNG 驱动并发交错。
5. **Spawner 与 Current Carrier 的解耦**：`context.task`（Spawner）决定派生新任务跑在何种载体，而 Current Carrier（执行载体）决定当前任务如何 `park` 或 `sleep`。`task.scope` 默认委托当前 `context.task`（经 `dyn TaskManager` 动态分派时编译器保守按 `.isolated` 做静态并发检查）。
6. **取消屏蔽与词法取消树**：通过 `with (cancel: .shielded(timeout: ...))` 允许在 `defer` 清理帧或 `SingleFlight` 后台回源时显式屏蔽父取消；通过显式 `CancelSource`，外部事件可通过 `with (cancel: src.token())` 接入词法取消树，同时保持 `context` 只读。
7. **高层结构化组合子**：基于 `task.scope` 提供 `task.all`、`task.race`（首个胜出后自动取消其余分支并等待在途 I/O 安全收尾）以及带并发度限制与 Fail-Fast 语义的 `task.for_each_concurrent(items, limit: 16, |item| ...)`。

## 6. 数据格式编解码、密码学与压缩归档（Layer 3）

### 6.1 `std.encoding.*` 与 `std.uuid`：零动态反射的高性能编解码

* **`std.encoding.json`（遵循 [RFC 8259](https://www.rfc-editor.org/info/rfc8259/)，融合 [Go `encoding/json/v2`](https://pkg.go.dev/encoding/json/v2) 语义教训，关联 GitHub Issue [\#30](https://github.com/jihuayu/keel/issues/30)）**：
  * **类型化编译期注解与语法重写**：定义 `pub struct json { rename: Option[String] = None, omit_none: bool = true, flatten: bool = false, string_num: bool = false, tag: Option[String] = None, content: Option[String] = None, untagged: bool = false, rename_all: Option[RenameRule] = None }`。拼写错误如 `@json(renam: "id")` 或 `tag` 与变体字段名冲突，直接由 `std.meta` 在编译期静态拦截报错，彻底告别 Go 结构体字符串 Tag 拼错仅在运行期静默失效的顽疾。
  * **共享元数据与放弃通用 Visitor（反 Serde 架构设计）**：明确不采用 Rust `serde` 的通用 `Serializer/Deserializer` Visitor 模型，避免 `M × N` 单态化膨胀与固定 29 类型最小公分母限制。`JsonEncode` 与 `JsonDecode` 直接面向具体 `@view struct JsonReader` 与 `JsonWriter`，原生保留原始数字字节切片供 `Decimal` / `i128` 解析，冷路径内置包含精确字段路径与偏移量的错误信息 `JsonErr { path: String, offset: usize, kind: JsonErrorKind }`。
  * **效果极性解耦**：`JsonEncode` 与 `JsonDecode` 默认面向内存切片/缓冲区并标 `@no_suspend`，保持纯同步计算过程；网络入口 `json.read_from[T](mut stream, max_bytes)` 有界读入请求 `ArenaMgr` 后执行解码；GB 级大流与 NDJSON 批处理另行提供默认可挂起的流式 `JsonSeqReader[R: Reader]`。
  * **mark / rewind 零缓冲两遍扫描**：针对多态 enum 变体定位，`JsonReader` 在有界内存缓冲区上通过 `mark()` 与 `rewind()` 执行两遍轻量扫描先识别 `tag` 字段再精准反序列化，彻底消除 Rust `serde` 的 `Content` 堆缓冲树与精度丢失问题，且完全不破坏 `@view` 零拷贝 DTO 视图。
  * **Patch[T] 与 Arena DOM 节点**：内置 `enum Patch[T] { Absent, Null, Value(T) }`，从类型层面消除 REST `PATCH` 请求中“字段未传递”与“显式传 null”的语义歧义；默认启用 `reject_duplicate_keys: true` 防范 JSON 走私攻击；半结构化 `JsonValue` DOM 节点完全挂靠当前请求的 `ArenaMgr`，请求结束时执行 `O(1)` 整块复位归还（含 `@unique` 资源的复合体除外）。
  * **安全默认选项**：默认开启最大嵌套深度限制（`max_depth: 64`）、拒绝非有限浮点数（`NaN`/`Inf` 返回 `JsonErr.Semantic`），并提供 `strict_unknown_fields: bool` 选项（对外网关入参校验可设为 `true` 返回精确字段路径错误，下游兼容读取可设为 `false`）。
  * **三层 API 形态**：（1）面向普通 `struct` 的一步编解码 `json.marshal(val)` / `json.unmarshal[T](bytes)`；（2）直接对接 `io.Reader` / `io.Writer` 的流式 `json.write_to(mut w, val)` / `json.read_from[T](mut r, max_bytes: 1.mb)`；（3）零堆分配拉模式词法游标 `@view struct JsonPullParser` 与半结构化 `JsonValue`。
* **完备配套编码包**：
  * **二进制与字节编解码（`std.encoding.binary` / `hex` / `base64` / `url`）**：提供显式大小端定长整数读写器、规范无符号 varint 与具名 zigzag 有符号变体（拒绝截断、超长非最小编码及溢出；标量读取失败保持游标位置不变）；校验和同时支持硬件加速 **`CRC32C` / `CRC64`** 与通用线协议 **`CRC-32/ISO-HDLC`**（用于 `gzip`/`ZIP` 校验）的显式档案。`hex` 仅接受成对 ASCII 十六进制字符并输出小写；分别命名标准填充 `base64` 与无填充 `base64url` 档案，拒绝混用字母表、空白、非法填充与非零未使用比特。URI **组件**编码（`url`）保留非保留字符、输出大写百分号十六进制、拒绝畸形转义并将 `+` 视为字面量（除非调用方要求受检 UTF-8 否则返回字节；完整 URL 与表单解析延后）。
  * **有界 UTF-8 CSV 流式编解码（`std.encoding.csv`）**：支持逗号分隔、双引号转义、带引号换行、CRLF 输出与 CRLF/LF 输入，保留空字段，拒绝畸形引号，并暴露有限的字段数、记录数、列数与总字节配额。
  * **受限 TOML 子集（`std.encoding.toml`）**：仅面向合法 UTF-8 的简单键/表、字符串、布尔值、受检整数及同构标量数组，强制字节、键数、嵌套深度与数组长度上限；拒绝重复或冲突键，对日期、浮点、内联表及表数组等已识别省略特性返回 `UnsupportedFeature`（不自动替换包清单解析器）。
  * `std.uuid`：原生内置遵循 [RFC 9562](https://www.rfc-editor.org/info/rfc9562/) 的 16 字节纯值 `struct Uuid`（UUID v4/v7 的熵源、时间戳与单调性细则随后续专项推进）。

### 6.2 `std.crypto.*`：静态内嵌 AWS-LC 抗侧信道底座、BLAKE3 与 SecretBytes 护栏

为兼顾高强度抗侧信道安全、单二进制零外部动态库依赖与 `test.sim` 确定性仿真（关联 GitHub Issue [\#34](https://github.com/jihuayu/keel/issues/34)），`std.crypto` 采用两层切分底座策略：底层密码学算子与 X.509 证书链校验（SHA-2/3、HMAC、HKDF、AES-GCM、ChaCha20-Poly1305、Ed25519、ECDSA、X25519、X.509）通过 CMake 静态内嵌具备 FIPS 140-3 认证汇编的 `AWS-LC`（零 `libssl.so`/`libcrypto.so` 依赖），另独立内嵌轻量 `BLAKE3`；而上层 `std.net.tls` TLS 1.3 记录层与握手状态机采用纯 Keel 实现，直接运行于 `std.io.Reader`/`Writer` 并绑定 `context.rng` 与 `context.clock`，保证 100% 兼容 `test.sim` 确定性仿真：

* **算法矩阵**：`sha2`、`sha3`、`blake3`（同时服务第 8 章构建 CAS 哈希与业务大文件校验）、`hmac`、`hkdf`、`pbkdf2`/`argon2id`（密码哈希）、`aes_gcm`、`chacha20_poly1305`、`ed25519`、`ecdsa`（P-256/P-384）、`x25519` 以及 `x509`（PEM/DER 证书解析、主机名校验、系统信任根加载）。
* **防泄漏类型 `SecretBytes`**：封装密钥、Token 与口令字节，`Display` 与 `Debug` 固定输出 `"[REDACTED]"`，静态对接 `keel lint` 的 `security` 污点追踪规则（禁止未脱敏写入日志或拼入错误文本），并在所属守卫或 `MemManager` 回收前通过防死代码消除屏障强制清零底层物理字节。

### 6.3 `std.compress.*` 与 `std.archive.*`

* **有界流式编解码（`std.compress.*`）**：首版核心交付配合 `std.io` 背压的流式 **`gzip`** 编解码器（其中 **`zstd` 编解码与提供方须与 [Issue #36](https://github.com/jihuayu/keel/issues/36) HTTP `Compress` 中间件对齐收敛后统一落地**）。强制实施有限的输入、输出、工作内存与成员数配额（在缓冲区增长或释放超额字节前校验，按实际字节数而非声明长度计数）。默认单成员模式校验尾部校验和并拒绝尾随垃圾字节；显式串联成员模式在总配额内逐一校验各成员。流式解码器可能在尾部校验失败前已交付明确标记为未校验的前缀，而“已校验文件”操作须暂存成员并在校验成功后方予发布。其余编解码族与比特级可复现压缩档案延后。
* **归档读取与受限目录解压（`std.archive.*`）**：提供面向常规文件与目录的顺序 `tar` 读取器，以及面向 `stored`/`deflated` 条目的可寻址 `zip` 读取器（不可寻址输入直接返回 `SeekRequired` 而不隐式落盘缓冲）。强制限制条目数、文件名长度、元数据/索引字节、压缩字节与单条目/总展开字节；拒绝不支持的 tar 扩展、ZIP64、加密、分卷 ZIP 及不一致的局部/中央目录记录，校验头校验和、长度与 ZIP 条目 CRC。解压仅接受 `std.fs` 受限目录句柄与已校验相对路径组件，拒绝绝对路径、`..`、链接、设备节点、归一化重名及文件/目录冲突，全程采用防符号链接穿越的安全创建与默认不覆盖策略；中途失败时清理当前暂存文件并报告已提交的先前条目（整包原子性、归档写入器及包注册表规范化留待后续阶段）。

## 7. 全栈网络、HTTP、RPC 与数据库访问（Layer 4 & Layer 5）

### 7.1 `std.net`、`std.net.dns` 与 `std.net.tls`

* **纯值网络原语**：`enum IpAddr`（`IpAddr.V4([4]u8)` / `IpAddr.V6([16]u8, zone_id: u32)`）、`AddrPort`、`IpPrefix`（CIDR 子网匹配 `@pure @no_alloc`），对标 [Go `net/netip`](https://pkg.go.dev/net/netip)。
* **独立 `context.net` 能力槽位与 `net.allow_egress` 单调收紧（R7）**：对称于 `context.fs`，将对象安全的 `Net` Trait（`tcp_connect` / `tcp_listen` / `udp_bind` / `resolve` 默认允许挂起）作为独立槽位挂入 `DomainScope`，精确对应 `keel.mod` 的 `net` 权限（生产注入 `OsNet`，`SimDomain` 注入 `SimNet`，`TestDomain` 默认注入 `DeniedNet`）；同时在 `ScopedSlot` 支持 `with (net.allow_egress: ["10.0.0.0/8", "api.stripe.com:443"])` 对外连白名单做单调收窄（并由逃逸闭包 `AttenuationCap` 携带），防止第三方库或 SSRF 越权访问内网元数据端点。
* **套接字与平台异步引擎解耦及全双工 TcpStream 拆分**：`TcpListener` / `TcpStream`（遵循 [RFC 9293](https://www.rfc-editor.org/rfc/rfc9293.html)）、`UdpSocket`（遵循 [RFC 768](https://www.rfc-editor.org/rfc/rfc768.html)）与 `UnixStream` 统一调用 `context.io` 槽位。为了在 MVS 独占借用规则下支持全双工并发读写，`TcpStream` 提供栈借用拆分 `stream.split(mut self) -> (TcpReadHalf, TcpWriteHalf)`（返回两个 `@view` 结构体，仅在结构化作用域内有效且跨挂起保活规则见主规范 §5.1）与所有权拆分 `into_split(move self) -> (OwnedReadHalf, OwnedWriteHalf)`（通过内部原子引用计数管理 fd 的释放），并显式提供半关闭方法 `shutdown_write(mut self)`。Linux 生产环境默认自适应 `io_uring` 或 `epoll`，macOS 采用 `kqueue`，Windows 采用 `IOCP`；业务代码保持直观同步写法。
* **纯 Keel 异步 DNS 与 TLS 1.3**：
  * `std.net.dns` 默认提供纯 Keel UDP/TCP DNS 解析器（解析 `/etc/resolv.conf` 与 `/etc/hosts`，支持 Happy Eyeballs 双栈并发拨号与 `context.deadline` 即时取消），彻底避免调用 C 库 `getaddrinfo` 占满系统线程或逃逸出 `SimRuntime`。
  * `std.net.tls` 原生实现 [TLS 1.3（RFC 8446）](https://www.rfc-editor.org/info/rfc8446/) 及安全子集 TLS 1.2，支持 ALPN 协议协商、mTLS 客户端证书验证、Session Ticket 轮换与无锁原子证书热更新。

### 7.2 `std.net.http`：对标并超越 [Go `net/http`](https://pkg.go.dev/net/http) 的旗舰级 HTTP 套件

[Go `net/http`](https://pkg.go.dev/net/http) 是许多工程师爱上 Go 标准库的决定性原因——无需 Nginx/Tomcat 或第三方重框架即可直接对外提供生产级 HTTPS 服务。Keel 的 `std.net.http` 结合 Go `net/http` / `crypto/tls` 与 Rust `http` / `hyper` / `rustls` / `axum` / `reqwest` 的工程取舍，完整保留简洁直观体验，并深度融合 `HttpMgr` 与零拷贝视图语义：

1. **双协议透明支撑与流式原语**：服务端与客户端统一支持 [HTTP 语义（RFC 9110）](https://www.rfc-editor.org/info/rfc9110/)、[HTTP/1.1（RFC 9112）](https://www.rfc-editor.org/info/rfc9112/) 与 [HTTP/2 多路复用（RFC 9113）](https://www.rfc-editor.org/rfc/rfc9113.html)（含 [RFC 9111 缓存头解析辅助](https://www.rfc-editor.org/info/rfc9111/)），原生内置 `SseWriter`（Server-Sent Events，开箱支撑 AI 大模型流式网关输出）与协议 `Upgrade` 通道交接。
2. **强类型 HTTP 原语与非泛型 `HttpBody` 契约**：
   * 定义纯值 `enum Method`（`Get` / `Post` / `Put` / `Delete` / `Patch` / `Head` / `Options`）、`struct Status(u16)`（内置 `Status.Ok`、`Status.NotFound` 等常量）、`enum Version { Http11, Http2 }` 以及挂靠单请求 `ArenaMgr` 的小写 ASCII 规范化多值 `Headers`。首部解析热路径直接基于切片引用 `BytesPool` 的 64KB 页块，无字符串分配。
   * `@unique @must_use pub struct HttpBody` 直接实现 `std.io.Reader` + `Closer`，绝无 Rust `hyper` 式的复杂泛型传染。提供强制有界读取 `body.bytes(max_bytes: 4.mb)` 与 `body.decode_json[T](max_bytes: 64.kb)`，并天然支持 `io.copy` 流式转发。响应侧统一提供 `HttpResponse.json`、`bytes` 及流式 `HttpResponse.stream(status, |mut w| ...)`（在回调中可直接调用 `w.sse_event(ev)` 发送 SSE 事件，或调用 `w.set_trailer(key, val)` 写入尾部首部，彻底摒弃 Go 式 `http.Flusher` 运行期类型断言）。客户端在 `using resp = ...` / `defer { resp.close() catch |_| {} }` 中时，若未读余量 `≤` 16KB 则自动排空并归还 Keep-Alive 连接池，若超 16KB 或已被取消则直接标记物理连接为 `Tainted` 并销毁底座 socket。
3. **HTTPS 开箱即用集成与安全客户端**：
   * 服务端 `TlsServerConfig` 默认设置 `alpn: ["h2", "http/1.1"]` 自动完成 TLS 握手与 HTTP 版本协商。证书支持静态 PEM 加载、无锁原子热更新以及基于 SNI 动态选择证书的 `CertResolver` Trait；支持 mTLS 客户端证书验证，握手成功后提取的证书链自动通过具名强类型 `Key[PeerCert]`（`with (PEER_CERT_KEY: cert)`）注入 `ScopedSlot` 供下游 Handler 通过 `context.get(PEER_CERT_KEY)` 读取。
   * 防御型 `HttpClient` 默认加载宿主系统信任根（Linux `/etc/ssl/certs`、macOS Keychain），并支持 `root_cas: .custom(pem)` 适配企业内网 CA 与 `test.sim` 仿真证书；内置合理的默认超时（`connect: 5.sec`、`tls_handshake: 5.sec`、`response_header: 15.sec`、`max_redirects: 10`），且在跨域重定向时自动剥离敏感的 `Authorization` 与 `Cookie` 首部。
4. **HTTP/2 多路复用与 CancelState 端到端取消联动**：
   * 单条物理 TLS/TCP 连接内部采用 `TcpStream.split()` 拆分为独立读协程（负责二进制帧解码、HPACK 状态机维护与 Window Update 接收）与写协程（接收多 Stream 帧写入有界队列并高效合批写出）。
   * 每个 HTTP/2 Stream 独立从池中分配 `HttpMgr` 请求级 `ArenaMgr` 与 `CancelSource`，并派生 Handler 协程。当连接收到客户端发来的 `RST_STREAM` 或对端 TCP 断开时，读协程立即置位粘滞电平取消标志 `CancelSource.cancel()`，使业务 Handler 内部所有阻塞在 `std.sql` / `std.rpc` 的底层 I/O 0ns 短路返回 `CancelErr` 并立即终止早退。
   * 单个 Stream 流量控制窗口耗尽仅挂起该 Stream 的写操作，不阻塞同一连接上的其余 Stream。默认配置强制施加 `max_concurrent_streams: 100`、`max_header_list_size: 64.kb` 与 `RST_STREAM` 速率限制，防止 CVE-2023-44487（Rapid Reset DoS）攻击。
   * `HttpServer` 接入请求后，默认从池中分配轻量单请求 `ArenaMgr`（如默认软预算 `512.kb`，可按路由覆盖）挂入 `context.mem`，将 `ReadHeaderTimeout` / `HandlerTimeout` 注入 `context.deadline`，并自动解析入站 [`traceparent` / `tracestate`（W3C Trace Context）](https://www.w3.org/TR/trace-context/) 派生子 Span 挂入 `context.trace`。
   * 首部解析热路径采用 `@view struct RawHeaderView` 在连接读缓冲区上零拷贝切片扫描；进入业务 Handler 的 `HttpRequest` 则提供安全受管视图与按需解码方法（如 `req.json[CreateOrderReq](max_bytes: 64.kb)`）。请求入口使用崩溃净洁的 **`std.err.isolate`** 包裹单次 Handler 执行，并与 `HttpMgr` 的 `ErrorManager.decide` 联动：外部配额超限 `TrapKind.QuotaExceeded` 映射 `413` / `429`，内部缺陷映射 `500 Internal Server Error` 并输出 `[8]usize` PC 诊断，同进程其余万级并发连接毫发无损。
5. **基数树 `Router`、Tier 3 编译期声明路由与 6 个内置通用中间件**：
   * 高性能基数树（Radix Tree）路由原生支持静态路径、命名路径参数提取（`/v1/orders/{id}`）、尾部通配匹配（`/files/{path...}`）与路由分组（`router.group("/v1")`），同时支持基于 Tier 3 `@annotation`（`@post` / `@auth` / `@rate_limit`）的 `comptime` 外层路由包装合成（绝不篡改目标业务函数体，作为 Spring MVC/AOP 注解的透明零代理替代）。存在重叠歧义的冲突路由在装配期静态报错。
   * 统一基于只读 `self` 的 `Service[HttpRequest]` 组合中间件。开箱提供 6 个生产级内置中间件：（1）`Timeout`（收紧 `context.deadline`）；（2）`ConcurrencyLimit`（过载保护）；（3）`Cors`（跨域预检与头处理）；（4）`Compress`（按 `Accept-Encoding` 自动启用 zstd / gzip 压缩）；（5）`AccessLog`（记录状态码、耗时与字节数）；（6）`Recovery`（基于 `std.err.isolate` + `HttpMgr.decide` 隔离单协程崩溃并输出诊断）。
   * 认证中间件通过强类型 `with (AUTH_KEY: AuthContext { ... })` 向业务层传递只读身份，绝无字符串键字典强转。
6. **默认防御型 `HttpClient`**：
   * 构造 `HttpClient` 时自带合理默认连接超时、TLS 握手超时与单响应头最大字节上限；连接池自动管理按 Origin 分桶的 HTTP/1.1 Keep-Alive 与 HTTP/2 多路复用流，且 `HttpResponse` 标记 `@must_use`，配合 `defer resp.close() catch |_| {}` 自动完成受限残余字节排空与连接归还。
7. **极简内置 `HttpServer`、`file_server` 与 `TestServer`（参考 Go [`net/http`](https://pkg.go.dev/net/http) / [`httptest`](https://pkg.go.dev/net/http/httptest)，零全局单例）**：
   * **一行起服与开箱安全默认配置**：提供 `HttpServer.serve(":8080", router)` 与 `HttpServer.serve_tls(":443", router, tls_cfg)`（自动挂默认 `HttpMgr` 与安全默认 `ServerConfig`：`read_header_timeout: 10.sec`、`idle_timeout: 60.sec`、`max_header_bytes: 64.kb`、`per_req_arena: 256.kb`、`max_conns: 32768`、`drain_timeout: 15.sec`，并自动响应 `SIGTERM`/`SIGINT` 优雅排空）；进阶场景支持 `HttpServer.new(router, cfg).serve_listener(mut listener)` 绑定自定义监听套接字。
   * **内置静态文件服务 `http.file_server(fs)`**：直接接收任意 `Fs` 能力句柄（`OsDir`/`EmbedFs`/`MemFs`/`SimFs`），天然复用 `openat2(RESOLVE_BENEATH)` 防穿越，内置 MIME 推断、`ETag`/`304`、`Range`/`206` 与 `io.copy` 零拷贝 `sendfile` 下沉。
   * **内置测试服务器 `std.net.http.test.TestServer`**：在 `TestDomain`/`SimDomain` 内零端口冲突启动回环或仿真服务，提供绑定好的 `srv.client()` 与 `defer { srv.close() catch |_| {} }` 支撑 5 行端到端集成测试。

### 7.3 `std.rpc`：标准服务抽象与治理原语

为避免每个 RPC 框架各自重复定义超时透传、负载均衡、重试与拦截器接口，`std.rpc` 在标准库层确立最小公共底座：

* **统一服务契约与只读 self 借用**：定义 `pub trait Service[Req] { type Resp; type Err; fn call(self, req: Req) -> Result[Self.Resp, Self.Err] }`（默认允许挂起，无需 `@may_suspend` 染色）。契约统一采用只读 `self` 借用，完全剥离 Rust `tower` 的 `poll_ready` 复杂状态机样板，支持万级并发请求直接共享同一路由实例与中间件链。
* **治理中间件积木**：内置指数退避抖动重试器（结合 `context.rng` 与幂等错误分类契约）、滑动窗口熔断器、并发自适应限流器、客户端轮询/最少活跃负载均衡接口及二进制帧定界编解码器，使 `proto-gen` 等代码生成器只需生成纯数据结构与方法桩即可直接获得全套生产治理与 `test.sim` 仿真支持。

### 7.4 `std.sql`：安全连接池、显式事务协议与驱动 SPI

借鉴 [Go `database/sql`](https://pkg.go.dev/database)"标准库管连接池与生命周期、外部包实现具体数据库线协议驱动"的成功分工，同时补齐类型安全与防注入短板（关联 GitHub Issue [\#32](https://github.com/jihuayu/keel/issues/32)）：

* **驱动 SPI（`std.sql.driver`）与游标/污染状态闭环**：定义纯 Keel 二进制参数绑定、基于 `std.meta` 派生 `FromRow` 的 MVS 迭代器流式游标 `RowStream[T: FromRow]`（`next(mut self) -> Result[Option[T], DbErr]`，v1.0 已移除 `gen fn`）、连接健康探活与取消中断接口。任何实现该 SPI 的驱动（如 PostgreSQL、MySQL、SQLite 驱动）自动共享 `std.sql.Pool` 的最小空闲预热、最大连接排队（受 `context.deadline` 控制）、最大存活轮换与连接泄漏审计能力。在查询或回滚中途遭遇 `context.deadline` 取消或传输故障 `TransferErr` 时，驱动立即标记物理连接为 `Tainted`，`errdefer` / `defer` 中的 `abort_if_uncommitted()` 自动跳过发往服务端的 `ROLLBACK` 命令直接关闭底座 socket 由服务端超时回滚，`Pool` 收到归还后直接销毁该连接绝不放回池中复用。
* **显式 `DbTx` 与高阶事务组合子（替代 Spring `@Transactional` AOP）**：
  * 遵循主规范第 5.1 节与 [v1.0 规范 §5](design/v1-modal-kernel.md)，事务对象 `DbTx` 不塞入隐式 `context`，强制通过 `mut tx: DbTx` 显式传参，并推荐使用带 `@effects_of(body)` 的显式事务组合子 **`try pool.in_tx(|mut tx| ...)`**（内部配合 `errdefer` 自动回滚、`Ok` 自动提交，回滚异常将底层连接标为 `Tainted` 销毁重建），源码中清晰可见事务起止边界，彻底告别 Spring `@Transactional` 代理失效与隐式回滚陷阱。
* **零堆 `@view struct SqlTemplate` 与方言自动重写**：`sql"..."` 编译期解糖为静态常量切片数组 `parts` + 栈上强类型参数元组，驱动层根据具体数据库方言（`$1` / `?` / `?1`）自动重写并按静态地址缓存 Prepared Statement。参数直接依次序列化写入连接发送缓冲，全程零 `Vec[SqlValue]` 堆装箱分配，与第 10.2 节 `lint.security` 形成双重编译期防 SQL 注入闭环。

## 8. 云原生可观测性、在线诊断与验证工具链（Layer 3 & Layer 5）

### 8.1 `std.obs`：日志、追踪与指标原生合一

不同于早期语言将日志（`log`）、链路追踪（OpenTelemetry SDK）与指标（Prometheus Client）割裂在三套互不相通的库中，`std.obs` 从设计之初即将三者统一于 `context.trace` 与低开销结构化事件模型：

* **零装箱结构化日志与 Span 事件**：对齐 [Go `log/slog`](https://pkg.go.dev/log/slog) 的结构化键值对体验与 [OpenTelemetry Logging 规范](https://opentelemetry.io/docs/specs/otel/logs/)，直接通过 `context.trace.info("payment settled", (order_id: id, latency_ms: cost))` 输出；`log"..."` 标签模板在日志级别未开启时于调用点直接短路（零参数求值、零分配），`SecretBytes` 字段在 `LogValue` 中强制脱敏输出 `"[REDACTED]"`；编译器利用编译期元组展开直接按字段标量类型写入环形缓冲或 JSON/OTLP 编码器，无运行期 `any` 接口装箱分配，且每条日志自动携带当前活跃 Span 的 `trace_id` 与 `span_id`（关联 GitHub Issue [\#35](https://github.com/jihuayu/keel/issues/35)）。
* **分布式追踪（[OpenTelemetry Tracing API](https://opentelemetry.io/docs/specs/otel/trace/api/) 语义兼容）**：`with (trace: context.trace.span("db.query", ...))` 产生的 `Span` 属于与 `OwnerGuard`/`LockGuard` 同级的编译器内建作用域守卫，离开词法块（正常返回、`try` 早退或 `trap`）时自动插桩调用 `span.end(err_opt)`，自动记录耗时与未处理错误状态，内置 [W3C Trace Context](https://www.w3.org/TR/trace-context/) HTTP/RPC 头注入与提取器。
* **低争用分片指标（`std.obs.metrics`）**：内置按 CPU 核分片累加的 `Counter`、`UpDownCounter`、`Gauge` 与固定桶/指数桶 `Histogram`，并提供零外部依赖的 OpenMetrics / Prometheus 文本格式导出 Handler。

### 8.2 `std.debug` 与在线内省（对标 Go `net/http/pprof`）

Go 在生产排障中的一大杀手锏是内置 `pprof`。Keel 在 `std.debug` 与 `std.net.http.diag` 中内置同等开箱即用且严格受端口/认证中间件保护的在线诊断能力：

1. **逻辑协程树与阻塞等待快照**：导出当前各 `TaskManager` 内活跃协程的业务调用栈、已运行时间、剩余 `deadline`、挂起等待原因（等待某条 `TcpStream`、某个 `Channel` 或某把 `CoMutex`）。
2. **`MemManager` 层级账本透视**：实时输出根 `GlobalSlabMgr`、连接池 `PoolMgr` 与活跃请求 `ArenaMgr` 的 `MgrStats`（已分配字节、预算水位、待回收积压 `pending_reclaim`），一眼定位多租户内存热点或慢请求滞留。
3. **CPU 与分配热点采样导出**：输出兼容主流火焰图工具的标准采样格式。

### 8.3 `std.testing`、`std.testing.sim` 与 `std.build`

* **`std.testing`**：内置结构化差异断言 `expect_eq`、错误变体断言 `expect_err`、快照测试 `expect_snapshot`、优化屏障 `black_box`、基于 `std.meta` 自动派生的属性模糊测试生成器 `Arbitrary[T]` 以及默认输出 P50 / P99 / P99.9 尾延迟与精确内存分配次数的微基准 `Bench`。
* **`std.testing.sim`**：将 [Go `testing/synctest`](https://pkg.go.dev/testing/synctest) 的单进程并发气泡扩展为完整多节点分布式仿真宇宙（`sim.Universe`），统一调度虚拟节点（每节点独立 `DomainContext` 与 `SimManager`）、分层网络故障注入（丢包、延迟抖动、UDP 乱序、对称/非对称网络分区）、虚拟时钟漂移与 `SimFs` 掉电崩溃切点，保存可确定性重放的失败种子包。
* **`std.build`**：借鉴 [Zig Build System](https://ziglang.org/learn/build-system/) 与 [Bazel Hermeticity](https://bazel.build/basics/hermeticity) 思想，提供 `Build`、`Artifact`、`RunStep`、`LazyPath`、`OptionSet` 与交叉编译 `Target` 描述，支撑 `build.keel` 在受限 VM 中构建可缓存、输入封闭的编译与代码生成流水线。

## 9. 端到端综合示例：零第三方依赖构建生产级 HTTP 订单网关

以下完整片段演示仅使用 Keel `std.*` 标准库模块（`std.net.http`、`std.sql`、`std.encoding.json`、`std.mem`、`std.task`、`std.obs`、`std.uuid`、`std.time` 与 `std.testing.sim`），即可组装具备请求级 `Arena` 内存配额、并行 RPC/SQL 查询、编译期 JSON 校验、结构化追踪、Prometheus 指标导出、优雅停机及分布式故障仿真测试的后端服务：

```
package gateway.order

import std.time.Duration
import std.mem.{GlobalSlabMgr, ArenaMgr}
import std.task.{WorkStealingTaskMgr, Supervisor}
import std.encoding.json.{self, json}
import std.uuid.Uuid
import std.net.http.{HttpServer, HttpRequest, HttpResponse, HttpErr, Router, HttpMgr, Status}
import std.obs.metrics.{Counter, Histogram, Registry}
import std.sql.{Pool, DbTx, DbErr}
import std.os.signal

// 1. 纯值 DTO + 编译期类型化 @json 注解（无运行期反射，拼写错误编译期即报错）
pub struct CreateOrderReq {
    @json(rename: "sku_id")
    sku_id: String,
    qty: u32,
    @json(omit_none: true)
    coupon: Option[String] = None,
}

pub struct CreateOrderResp {
    order_id: Uuid,
    paid_cents: i64,
    trace_id: String,
}

// 2. 显式业务服务状态（无模块级可变全局变量，连接池与指标注册表显式持有）
pub struct OrderApp {
    db: Pool,
    orders_created: Counter,
    checkout_latency: Histogram,
}

impl OrderApp {
    pub fn handle_create(mut self, req: HttpRequest) Result[HttpResponse, HttpErr] {
        let start = context.clock.monotonic_now()
        defer {
            let elapsed = context.clock.monotonic_now() - start
            self.checkout_latency.observe_ms(elapsed.as_f64_ms())
        }

        // 受配额保护的请求体 JSON 解码（超 64KB 自动返回 413 Payload Too Large）
        let input = req.decode_json[CreateOrderReq](max_bytes: 64.kb) catch |err| {
            return HttpResponse.json_err(Status.BadRequest, err.to_str())
        }
        if input.qty == 0 {
            return HttpResponse.json_err(Status.BadRequest, "qty must be positive")
        }

        // 生成单调时间有序 UUIDv7（绑定 context.clock 与 context.rng，仿真期 100% 确定性）
        let ord_id = Uuid.new_v7()

        // 结构化并发扇出：200ms 超时收紧，任一分支失败自动 Fail-Fast 取消同组任务
        let (unit_price, discount_cents) = try task.scope(timeout: 200.ms) |s| {
            let p = s.spawn(|| self.query_sku_price(input.sku_id))
            let d = s.spawn(|| self.eval_coupon(input.coupon))
            (try p.join(), try d.join())
        }

        let total_cents = (unit_price * i64.from(input.qty) - discount_cents).max(0)

        // 显式数据库事务 + 块级幂等 defer 回滚保护（回滚异常自动作废底层连接不归还池）
        let mut tx = self.db.begin_tx() catch |e| {
            context.trace.error("db begin failed", (err: e))
            return HttpErr.ServiceUnavailable
        }
        defer { tx.abort_if_uncommitted() catch |_| {} }

        self.insert_order_row(mut tx, ord_id, input.sku_id, input.qty, total_cents) catch |e| {
            context.trace.warn("order insert failed", (order_id: ord_id, err: e))
            return HttpErr.Internal
        }
        tx.commit() catch |_| return HttpErr.Internal

        self.orders_created.inc(1)
        context.trace.info("order created", (order_id: ord_id, cents: total_cents))

        let resp = CreateOrderResp {
            order_id: ord_id,
            paid_cents: total_cents,
            trace_id: context.trace.trace_id_hex(),
        }
        return HttpResponse.json(Status.Created, resp)
    }

    fn insert_order_row(mut self, mut tx: DbTx, id: Uuid, sku: String, qty: u32, cents: i64) Result[void, DbErr] {
        // 编译期常量 SQL 模板 + 强类型参数绑定，静态杜绝 SQL 注入
        try tx.exec(sql"INSERT INTO orders (id, sku, qty, cents) VALUES ({id}, {sku}, {qty}, {cents})")
    }

    fn query_sku_price(self, sku: String) Result[i64, HttpErr] { ... }
    fn eval_coupon(self, code: Option[String]) Result[i64, HttpErr] { ... }
}

// 3. 进程根装配：注入域级基础设施、挂载 HttpMgr（每请求 256KB Arena + 协程池 + Trap 隔离）与优雅停机
pub fn main() Result[void, ExitErr] {
    let root_mem = GlobalSlabMgr.create(budget: 2.gb)
    let root_sup = Supervisor.create(max_tasks: 65536)

    Runtime.boot with (mem: root_mem, task: root_sup, err: root_sup) {
        let mut metrics_reg = Registry.new()
        let mut app = OrderApp {
            db: try Pool.connect(driver: pg_driver(), dsn: "postgres://...", max_conns: 64),
            orders_created: metrics_reg.counter("orders_created_total"),
            checkout_latency: metrics_reg.histogram("checkout_latency_ms"),
        }
        defer { app.db.close() catch |_| {} }

        let mut router = Router.new()
        router.post("/v1/orders", |req| app.handle_create(req))
        router.get("/metrics", |_| metrics_reg.prometheus_handler())

        // HttpMgr 为每个请求自动挂载独立 ArenaMgr、W3C Trace Span 与单协程 Trap 兜底
        let http_mgr = HttpMgr.create(per_req_arena: 256.kb, max_conns: 32768)
        with (http_mgr) {
            try HttpServer.listen_until_signal(
                addr: "0.0.0.0:8080",
                router: router,
                shutdown_sig: signal.sigterm_or_sigint(),
                drain_timeout: 15.sec,
            )
        }
    }
}
```

## 10. 稳定性治理、分阶段落地路线与待决问题

### 10.1 演化与兼容性治理（避免标准库僵化）

全面型标准库最大的长期风险是"早期不成熟 API 被永久兼容承诺锁死"（如 Go 早期 `encoding/json` v1、`log` 与 `net` 部分接口被迫保留十余年）。Keel 采用双层门禁治理：

1. **核心稳定契约层（Tier-1 Stable）**：`std.core`、`std.mem`、`std.io`、`std.collections`、`std.time`、`std.sync`、`std.task`、`std.net` 与 `std.net.http` 核心接口一旦进入 `v1.0`，遵循严格源码与语义兼容承诺。
2. **`@preview("...")` 编译期特性门禁（Tier-2 Incubation）**：新兴协议或尚在打磨细节的模块（例如未来的 `std.net.http3`、列式数据交换接口或新型压缩参数）在标准库内统一标注 `@preview("std_http3_v1")`。业务包必须在 `keel.mod` 显式声明启用对应预览特性方可导入，编译器在 `.bmeta` 中记录预览依赖并允许在正式转正前根据真实生产反馈修正签名。

### 10.2 对齐语言 MVP 的四阶段标准库交付路线

标准库建设严格对齐[主规范第 12.2 节](https://docs.google.com/document/d/1rfz3STur27hhL6app6clck6Ar0FFs2_U8Obciaxg0y4/edit)的四阶段验收门槛，拒绝脱离编译器能力空转堆砌 API：

* **阶段一（核心语义与最小自洽底座）**：交付 `std.core`（`Option`、`Result[T, E]`、溢出检查标量、`String`/`Bytes` 原型）、`std.err`（`@error` 基础派生）、`std.meta` 基础字段反射、`std.collections`（`Vec`、`Map`、`FixedVec`、`VecDeque`、`BinaryHeap` 见 §3.3）、`std.fmt`（§3.1）、`f"..."` 字符串插值、切片模式匹配与最小 `std.testing`（`expect_eq`），跑通极速 Debug 原生编译轨道上的单测闭环与 `.bdoc` 符号检索。
* **阶段二（Manager 家族、流式 I/O、并发与确定性仿真原型）**：交付 `std.mem`（`GlobalSlabMgr`、`ArenaMgr`、`LimitMgr`）、`std.io` 全套流协议、`std.io.pipe`（`BytesBuf`）、`std.iter`（MVS 迭代器）、`std.time`（§5.1）、`std.rand`（§2.2.2 `ChaCha8` 仿真引擎）、`std.sync`（`Mutex[T]`、有界 `Channel[T]`）、`select` 多路并发语句、`std.task`（`task.scope`、`Supervisor`）、`std.semver`、纯 Keel `std.encoding.json` / `binary` / `csv` / `toml`（§6.1）及首版 `std.testing.sim`（虚拟网络、虚拟时钟与 `SimFs` 原型），验证单请求 Arena 回收、取消清理与多节点故障仿真重放。
* **阶段三（全栈网络、安全传输、构建系统与可观测闭环）**：交付生产级 `std.fs`（含 `EmbedFs`、`AtomicFile` 与 `TempDir`）、`std.os.*`（§4.2）、`std.cli`（§4.2.3）、`std.config`、`std.validate` / `std.schema`、`tag"..."` 安全模板（`sql"..."` / `cmd"..."` / `log"..."`）、`std.math.decimal`（§2.2.2）、`std.time.tz`（§5.1）、`std.unicode` / `std.regex`（§2.2.1）、`std.crypto.*`（含 `blake3`、AEAD、X.509 与 `SecretBytes`）、`std.net` / `std.net.dns` / `std.net.tls`（TLS 1.3）、`std.net.http`（HTTP/1.1 + HTTP/2 + `HttpMgr` + `Router`）、`std.obs`（结构化日志 + W3C Trace + OpenMetrics）与 `std.build`（`Build` / `LazyPath`），支撑真实微服务单二进制 AOT 编译部署。
* **阶段四（数据生态完备、性能特化与 AI Coding 基准验收）**：交付 `std.sql` 连接池与驱动 SPI、`std.rpc` 治理中间件、`std.resilience`（限流/熔断/对冲请求）、`std.actor`、`std.cache`（W-TinyLFU）、`std.compress.*`（与 `#36` 对齐 `gzip`/`zstd`） / `std.archive.*`（§6.3）、`std.debug` 在线 `pprof`/Manager 诊断页、`std.obs.jfr` 常驻飞行记录仪、`SingleFlight` / `SlotMap` / `LruCache`；对热点路径执行 SIMD 与 AOT 特化优化，并用独立后端任务集（主规范第 13.9 节）实测仅靠 `std.*` 时的 AI Coding 首次编译与测试通过率、P999 尾延迟及多租户配额隔离表现。
* **v0.1 目标平台分级**：Tier-1 生产一等目标 Linux `x86_64`/`aarch64`、Tier-2 开发机一等目标 macOS `aarch64`、Tier-3 Windows `x86_64` 延后至 v0.2（v0.1 仅保持标准库接口跨平台中立）。

### 10.3 待决设计事项（Open Questions）

1. **零拷贝网络缓冲与 `Bytes` 孤岛交接协议（v1.0 R3 对齐）**：连接读缓冲采用 `std.alloc.ChunkPool` 的 64KB 页块与 `@unique IoBuf`（配合 `io_uring` 孤儿 CQE 回收表）；业务侧 `Bytes` 遵循 0%-RC 24B German 布局（SSO `<= 23B` | `STATIC_LITERAL` | `ISLAND_PTR` 归属请求孤岛），跨临时孤岛晋升至长命缓存时通过 `scratch.evacuate(dto)` 显式紧凑深拷并扣减 `BudgetLedger`，彻底杜绝大页滞留与单对象 RC 开销。
2. **`std.sql` 编译期查询校验深度**：首版 `std.sql` 仅在编译期强制 SQL 模板为不可拼接常量并由运行期/单测校验列类型，还是在 `std.meta` 中预留可选离线 Schema 快照校验钩子（供 `build.keel` 生成强类型查询行绑定）。
3. **HTTP/3（QUIC）纳入时机**：鉴于 QUIC 传输状态机与拥塞控制复杂度较高，建议首版 `std.net.http` 聚焦高成熟度的 HTTP/1.1、HTTP/2 与 SSE，在 `HttpClient` / `HttpServer` 配置层预留传输抽象接口，待阶段四后以 `@preview("std_http3")` 引入。
4. **正则引擎与 Unicode 表体积裁剪**：`std.unicode` 与 `std.regex` 完整的 Unicode 16.0.0 属性表可能带来数百 KB 静态数据体积，需在各支持目标上实测并记录按需链接（切分/规范化表与正则字符类）的静态体积增量门禁。
5. **待审批的局部裁切与对齐项**：（a）`Decimal[S]` 的 64 位有符号尾数（`S ∈ 0..18`）首版实现与 §2.2 远期 128 位 `Decimal` 的衔接审批；（b）`std.compress` 的 `zstd` 提供方与 `#36` HTTP `Compress` 中间件的统一落地。

## 11. 参考规范与借鉴依据

* [Keel 语言架构与工程设计规范（v0.1 草案）](https://docs.google.com/document/d/1rfz3STur27hhL6app6clck6Ar0FFs2_U8Obciaxg0y4/edit)：语言内存模型、统一 Manager 家族、MVS 访问契约、无染色结构化并发、隐式 `context` 与 AI Coding 工具链基线。
* [Go Standard Library (`std`)](https://pkg.go.dev/std)、[Go `io`](https://pkg.go.dev/io)、[Go `net/http`](https://pkg.go.dev/net/http)、[Go `net/netip`](https://pkg.go.dev/net/netip)、[Go `log/slog`](https://pkg.go.dev/log/slog)、[Go `encoding/json/v2`](https://pkg.go.dev/encoding/json/v2)、[Go `database/sql`](https://pkg.go.dev/database) 与 [Go `testing/synctest`](https://pkg.go.dev/testing/synctest)：高覆盖度服务端标准库范围划分、流式接口正交组合及历史 API 演进经验参考。
* [RFC 9110: HTTP Semantics](https://www.rfc-editor.org/info/rfc9110/)、[RFC 9111: HTTP Caching](https://www.rfc-editor.org/info/rfc9111/)、[RFC 9112: HTTP/1.1](https://www.rfc-editor.org/info/rfc9112/) 与 [RFC 9113: HTTP/2](https://www.rfc-editor.org/rfc/rfc9113.html)：`std.net.http` 消息解析、头部规范化、连接复用与多路复用流状态机依据。
* [RFC 8446: TLS 1.3](https://www.rfc-editor.org/info/rfc8446/)、[RFC 9293: TCP](https://www.rfc-editor.org/rfc/rfc9293.html) 与 [RFC 768: UDP](https://www.rfc-editor.org/rfc/rfc768.html)：`std.net` 与 `std.net.tls` 安全传输及网络仿真模型分层依据。
* [RFC 8259: The JSON Data Interchange Format](https://www.rfc-editor.org/info/rfc8259/) 与 [RFC 9562: Universally Unique IDentifiers (UUIDs)](https://www.rfc-editor.org/info/rfc9562/)：`std.encoding.json` 互操作性与 `std.uuid`（UUIDv4/UUIDv7）格式依据。
* [W3C Trace Context](https://www.w3.org/TR/trace-context/)、[OpenTelemetry Specification](https://opentelemetry.io/docs/specs/otel/)、[OpenTelemetry Tracing API](https://opentelemetry.io/docs/specs/otel/trace/api/) 与 [OpenTelemetry Logging](https://opentelemetry.io/docs/specs/otel/logs/)：`std.obs` 链路上下文传播、Span 语义与结构化日志关联标准。
* [FoundationDB Engineering](https://apple.github.io/foundationdb/engineering.html)、[TigerBeetle VOPR](https://github.com/tigerbeetle/tigerbeetle/blob/main/docs/internals/vopr.md) 与 [Linux `fsync(2)`](https://man7.org/linux/man-pages/man2/fsync.2.html)：`std.testing.sim` 多节点确定性仿真与 `SimFs` 掉电持久化模型参考。
* [Rust `std::alloc::handle_alloc_error`](https://doc.rust-lang.org/beta/std/alloc/fn.handle_alloc_error.html) 与 [Rust Integer Overflow Semantics](https://doc.rust-lang.org/book/ch03-02-data-types.html)：`std.mem` / `std.collections` 双轨 OOM 接口与标量显式算术方法族参考。
* [Zig Build System](https://ziglang.org/learn/build-system/) 与 [Bazel Hermeticity](https://bazel.build/basics/hermeticity)：`std.build` 声明式步骤图、`LazyPath` 与可复现构建输入边界参考。
* [Caffeine (ben-manes/caffeine)](https://github.com/ben-manes/caffeine) 与 [Window TinyLFU Efficiency](https://github.com/ben-manes/caffeine/wiki/Efficiency)：`std.cache` 高命中率准入淘汰与异步刷新机制参考。
* [Jakarta Bean Validation](https://beanvalidation.org/) 与 [JSON Schema Draft 2020-12](https://json-schema.org/draft/2020-12)：`std.validate` 声明式字段约束与 `std.schema` 同源契约导出参考。
* [Resilience4j](https://github.com/resilience4j/resilience4j) 与 [Rust Tower (tower-rs/tower)](https://github.com/tower-rs/tower)：`std.resilience` 服务装饰器、限流熔断与尾延迟对冲请求参考。
* [JDK Flight Recorder (JFR) API Guide](https://docs.oracle.com/en/java/javase/25/jfapi/index.html) 与 [Java BigDecimal](https://docs.oracle.com/javase/8/docs/api/java/math/BigDecimal.html)：`std.obs.jfr` 低开销环形事件记录仪与 `std.math.decimal` 精确金融运算参考。
* [Rust thiserror](https://github.com/dtolnay/thiserror)、[Rust anyhow](https://github.com/dtolnay/anyhow)、[Rust bytes](https://github.com/tokio-rs/bytes)、[Rust itertools](https://github.com/rust-itertools/itertools)、[Rust Figment](https://github.com/sergiobenitez/figment)、[Rust jiff](https://github.com/burntsushi/jiff)、[Rust semver](https://github.com/dtolnay/semver) 与 [Rust tempfile](https://github.com/stebalien/tempfile)：跨生态高频工程原语收敛至标准库的设计对照。
* [Python PEP 750 – Template Strings](https://peps.python.org/pep-0750/)、[.NET System.IO.Pipelines](https://learn.microsoft.com/en-us/dotnet/standard/io/pipelines)、[Elixir GenServer](https://hexdocs.pm/elixir/GenServer.html) 与 [Elixir Supervisor](https://hexdocs.pm/elixir/Supervisor.html)：受控标签模板字符串、零拷贝背压流管道与有界信箱状态机参考。
* [Apache Asyncband (Incubating)](https://github.com/apache/asyncband) 与 [Asyncband Loom 模型检查不变式（Issue \#185）](https://github.com/apache/asyncband/issues/185)：运行时无关 `Waker` 同步底座、4 类语义通道与 `Completion`/`Shutdown`/`OnceMap`/`UpgradableRwLock` 原语取舍及队头取消接力等并发正确性不变式参考。
