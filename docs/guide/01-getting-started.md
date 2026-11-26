# 第 1 章：快速上手与工具链导览

本章带你了解 Keel 的设计初衷、在本地编译零动态库依赖的 `keelc` 工具链，并通过单文件示例与多模块工程跑通“编写 — 格式化 — 静态检查 — 原生编译运行”的完整闭环。

## 1.1 为什么诞生 Keel？

现代云基础设施与高并发多租户后端长期面临两难抉择：

- 以 [Go](https://go.dev/doc/) 为代表的托管后端语言拥有极快的编译速度、无染色并发与高覆盖标准库，但进程级追踪式 GC、隐式指针逃逸、缺少代数数据类型（ADT）与无作用域约束的 `go fn()`，在严苛 P999 尾延迟与高安全契约场景下仍需大量人工兜底。
- 以 [Rust](https://doc.rust-lang.org/book/) 为代表的系统语言实现了零 GC 内存安全与极强的表达力，但跨结构体 `<'a>` 生命周期传染、`async/await` 函数染色、过程宏编译税以及标准库碎片化，拉高了日常业务迭代与 AI Coding 一次生成通过的门槛。

**Keel（龙骨）** 取船体底部承重龙骨之意，核心工程判断是：**服务端对象天然遵循“请求级 Arena、连接级会话池、全局共享缓存”的分层生命周期**。因此 Keel 通过 **可变值语义（MVS）+ 正交可组合的 `Manager` 家族 + 池化有栈协程 + 双层隐式 `context`**，在不引入追踪式 GC、不写 `<'a>` 生命周期泛型、不引入 `async/await` 染色的前提下，兼顾开发效率、编译期安全与可控尾延迟。

同时，Keel 从第一天起将 **AI Coding** 视为一等公民：没有宏黑盒、没有隐式 `Deref` 转换链、每个包产出机器可读的 `.bmeta` 公共语义摘要，并提供 `keel inspect --format=json` 让人类与 Agent 精确查询每个对象的托管归属、错误集合与副作用契约。

## 1.2 构建 `keelc` 编译器

当前仓库提供基于 C++23 + **静态内嵌 LLVM 23 与 `lld` 链接器** 的 Stage-0 宿主编译器（以及位于 `stage1/` 的纯 Keel 自举编译器）。编译出的 `keelc` 二进制运行时**不依赖外部 `libLLVM.so`、`cc` 或 `ld`**：

```bash
# 1. 配置并编译 Release 版 keelc（支持 Linux x86_64/aarch64、macOS arm64 等）
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build -j

# 2. 运行前端、编译管线与运行时完整测试套件
ctest --test-dir build --output-on-failure
```

## 1.3 第一个程序：`Hello, Keel!`

新建 `hello.keel`：

```keel
//! 我的第一个 Keel 程序

package app.hello

pub fn main() -> i64 {
    let target = "Keel"
    println("Hello, " ++ target ++ "! 欢迎来到高并发服务端世界。")
    return 0
}
```

阅读这段代码可以立刻看到几处标志性特征：

1. **包声明置顶**：每个源文件以 `package <路径>` 起始，`//!` 为包级文档注释，`///` 为声明级文档注释。
2. **返回类型**：用箭头写明返回类型，例如 `pub fn main() -> i64` 或 `fn cleanup() -> void`。
3. **自动换行终止（ASI）**：与 [Effective Go](https://go.dev/doc/effective_go) 一致，行尾无需手写分号 `;`，由词法器确定性终结语句。
4. **专用字符串拼接符 `++`**：避免 `+` 在数值加法与文本拼接之间产生隐式转换歧义。

直接编译或一键运行：

```bash
# 直接编译并在内存中链接运行
./build/keelc run hello.keel

# 或输出独立原生可执行文件
./build/keelc build hello.keel -o ./hello
./hello

# 仅执行极速类型、借用与错误消费静态检查（支持 --format=json 供 IDE / Agent 调用）
./build/keelc check hello.keel
```

## 1.4 标准工程结构与 `keel.mod`

在真实微服务或库项目中，Keel 遵循“**约定优于配置，复杂场景同语言可编程**”的原则。运行 `keel init --bin order-gateway` 会生成如下目录：

```text
order-gateway/
├── keel.mod            # 纯数据同构包清单（含 64 位防劫持 fingerprint 与能力白名单）
├── keel.lock           # 自动生成的依赖精确版本、BLAKE3 内容哈希与权限审计快照
├── build.keel          # （可选）80% 常规项目免写；需代码生成或 C 交叉编译时按需启用
├── src/
│   ├── lib.keel        # 库根入口（可选）
│   └── main.keel       # 可执行程序根入口
├── tests/              # 外部黑盒集成测试（仅访问 pub 接口）
└── benches/            # P50 / P99 / P999 尾延迟基准测试
```

其中 `keel.mod` 不发明外部 TOML/YAML 语法，直接使用 Keel 自身的匿名结构体字面量子集（天然支持注释、尾随逗号与 `keel fmt` 自动格式化）：

```keel
// keel.mod —— 纯数据清单，零任意代码执行
.{
    name: "order_gateway",
    fingerprint: 0xa4f1_982c_3e71_00b2, // keel init 生成的 64 位全局防抢注指纹
    version: "0.1.0",
    keel: "0.1.0",

    // 包级系统能力白名单：未声明 .fs 则本包及依赖一旦触碰文件系统将在编译期直接阻断！
    capabilities: [.net, .env],

    paths: ["keel.mod", "src", "LICENSE", "README.md"],

    deps: .{
        pg_wire: .{ version: "2.1.0", options: .{ tls: true } },
    },
}
```

## 1.5 多文件包组织实战

Keel 规定**每个目录构成一个独立包**（同一目录下的多个 `.keel` 文件共享包内私有符号，子目录则是独立子包，不隐式穿透父包私有字段）。来看仓库内置的多文件工程案例（对应 `examples/multifile_app/`）：

**`model.keel` —— 定义领域模型与上下文载荷**：

```keel
package model

// 深层不可变值类型：按值自由复制，自动具备 Send + Share

pub struct Money {
    pub currency: i64,
    pub cents: i64,
}

// 强类型隐式上下文扩展槽位


pub struct TenantCtx {
    pub tenant_id: i64,
    pub label: String,
}

// 普通可变受管结构体：既可 let 驻留栈帧，也可 new 分配进 ArenaMgr
pub struct OrderNode {
    pub id: i64,
    pub amount: i64,
}
```

**`pricing.keel` —— 纯函数计算逻辑**：

```keel
package pricing

import model.{Money}

// @pure 编译期保证：函数内部绝不读取时钟、随机数、I/O 或外部可变状态
@pure
pub fn apply_discount(m: Money, off_cents: i64) -> Money {
    // `..m` 展开更新语法：基于旧值构造新不可变值
    return Money { cents: m.cents - off_cents, ..m }
}
```

**`main.keel` —— 组装 Arena 内存池与请求上下文**：

```keel
package app.main

import model.{Money, TenantCtx, OrderNode}
import pricing.{apply_discount}
import std.mem.{ArenaMgr}

const TENANT: Key[TenantCtx] = Key[TenantCtx] {}

pub fn main() -> i64 {
    let m1 = Money { currency: 840, cents: 500 }
    let m2 = apply_discount(m1, 80)
    assert_eq(m2.cents, 420)

    // 创建 4KB 请求级 Arena 内存池，并注册块级 defer 确保函数退出时 O(1) 销毁
    let req_arena = ArenaMgr.create(4096)
    defer req_arena.destroy()

    // 将 req_arena 与租户身份注入当前词法块的双层 context
    let mut total = 0
    with (mem: req_arena) {
        with (TENANT: TenantCtx { tenant_id: 77, label: "acme" }) {
            let ord: ref OrderNode = new OrderNode { id: 1, amount: m2.cents }
            let tenant = context.get(TENANT) orelse TenantCtx { tenant_id: 0, label: "anon" }
            total = ord.amount + tenant.tenant_id
        }
    }

    assert_eq(total, 497)
    println("结算完成，总额含租户校验码：")
    print_i64(total)
    return 0
}
```

运行该多文件应用：

```bash
./build/keelc run examples/multifile_app/main.keel
```

## 1.6 工具链命令速查表

Keel 将构建、包管理、格式化、静态检查、文档与仿真测试全部收敛于单一工具入口（灵感源自 `go` 与 `cargo` CLI）：

| 命令 | 核心用途 |
| :---- | :---- |
| `keel init [--bin \| --lib \| --work]` | 初始化新可执行包、库包或单仓多包工作区（自动生成 64 位 `fingerprint`） |
| `keel check [--changed] [--format=json]` | 极速执行全量类型、MVS 借用、未处理 `Result` 与包能力白名单检查 |
| `keel build [--release=safe\|fast\|small]` | 编译项目（Debug 走极速原生 `-O0` + DWARF；Release 走 LLVM 23 AOT 全量优化） |
| `keel run [target] [-- args...]` | 增量构建并运行目标二进制 |
| `keel test [--filter ...] [--seed N]` | 在隔离 `TestDomain` 中并行运行单测、资源泄漏审计、`doctest` 与 `test.sim` 仿真 |
| `keel fmt [--check]` | 唯一官方规范化代码格式化器（零配置争论） |
| `keel lint` / `keel fix` | 执行尾延迟（如持锁挂起）、并发与安全污点规则审计及可验证自动修复 |
| `keel doc [--open]` | 生成离线 HTML 文档站点与供 AI Agent 查询的结构化 `.bdoc` 语义索引 |
| `keel inspect <symbol\|mgr-graph\|build-graph>` | 输出符号契约、跨 Manager 对象持有拓扑图或构建 Step DAG 的 JSON 摘要 |
| `keel add <pkg>` / `keel update` / `keel audit` | 基于 `MinVer` 管理依赖，并在升级时自动拦截第三方包权限膨胀 |

下一章我们将深入 Keel 的词法规则、安全数值体系、字符串模板与结构化控制流。
