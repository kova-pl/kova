# 第 9 章：确定性测试、DST 仿真、同语言构建与 C FFI

优秀的后端工程不仅看代码怎么写，更看**边界故障怎么测、复杂项目怎么构建、存量 C 生态怎么安全接入**。Keel 将这三件事全部纳入语言一等设计。

## 9.1 分级隔离测试与零泄漏审计（`keel test`）

无需引入第三方断言库或 Mock 框架，直接在源文件中编写 `test`、`fuzz` 与 `bench` 块（生产 `keel build` 自动剥离所有测试代码）：

- **每个用例独占 `TestDomain`**：自动注入专属 `TestManager`、确定性随机种子、内存文件系统 `MemFs` 与默认拒绝外网拨号的 `DeniedNet`（再也不会单测误连线上库！）。
- **退出自动资源泄漏审计**：用例返回后，运行时自动清点受管堆存活量、未释放读写借用、未汇合后台协程与未调用 `close()` 的文件/连接句柄——**哪怕漏写一行 `defer sess.close()`，单测也会立即判败并打印该句柄的创建调用栈**！
- **局部受控时钟 `ManualClock`**：测 30 分钟会话过期只需微秒级推进虚拟时间，告别脆弱缓慢的真实 `sleep`：

```keel
package session.store_test

import std.testing.{expect_eq, ManualClock}

test "会话空闲超 30 分钟后自动失效且零句柄泄漏" {
    let mut clk = ManualClock.new(start_unix_sec: 1_700_000_000)

    // 注入只读受控时钟视图
    with (clock: clk.view()) {
        let mut store = SessionStore.new(ttl: 30.min)
        defer { store.close() catch |_| {} }

        let token = store.issue(uid: 42)
        try expect_eq(store.is_valid(token), true)

        // 零等待瞬间推进逻辑时钟 31 分钟！
        clk.advance(31.min)
        try expect_eq(store.is_valid(token), false)
    }
}

// 内置覆盖率引导属性模糊测试（迭代间自动 O(1) 复位 Arena 并保存最小崩溃语料）
fuzz "二进制帧解码对任意畸形字节流绝不越界 trap" (raw: []u8) {
    let _ = parse_next_frame(raw, max_len: 4096) catch |_| { None }
}

// 内置尾延迟基准测试（自动输出吞吐量与 P50 / P99 / P99.9 分位数及分配字节统计）
bench "JSON 订单载荷零拷贝解析延迟" (b: Bench) {
    let sample = "{\"sku_id\":\"KEEL-01\",\"qty\":2}".as_bytes()
    b.iter(|| {
        std.testing.black_box(std.encoding.json.unmarshal[CreateOrderReq](sample))
    })
}
```

## 9.2 多节点确定性仿真测试（`test.sim` / DST）

借鉴 [FoundationDB](https://apple.github.io/foundationdb/engineering.html) 与 [TigerBeetle VOPR](https://github.com/tigerbeetle/tigerbeetle/blob/main/docs/internals/vopr.md) 的工程经验，由于 Keel 的网络、DNS、TLS、HTTP、定时器、随机源（含 `Map` 哈希种子）与文件系统全部建立在 `DomainScope` 之上，**同一份未经修改的业务服务代码**可以直接放进 `test.sim` 单线程确定性宇宙中接受极端混沌考验：

- **跨域强隔离 `NodeProxy[Svc]`**：编译器静态禁止虚拟节点 A 与节点 B 之间直接共享受管堆引用，强制走模拟网络与独立域内存池。
- **分层网络与 POSIX 4KB 掉电模型 `SimStorage`**：不仅能注入丢包、非对称网络分区和节点间时钟漂移，还能精确模拟 Linux “**文件数据未 `fsync` 或父目录 `rename` 后未 `fsync` 导致断电重启丢失**”的一致性漏洞；一旦失败，凭单个 `--seed` 即可在任意机器上 **100% 逐事件重现**！

```keel
test.sim "主从账本在网络分区与节点掉电重启下保持不丢账" (u: sim.Universe) {
    u.set_max_clock_drift(150.ms)

    let primary = u.spawn_node("node-a", || LedgerNode.boot())
    let replica = u.spawn_node("node-b", || LedgerNode.boot())

    try primary.append_entry(tx_id: 101, delta_cents: 500_00)

    // 注入非对称网络分区，随后对主节点触发模拟拔电源崩溃（随机丢弃未 fsync 脏页）
    u.net.partition("node-a", "node-b")
    u.crash_and_recover("node-a")
    u.net.heal_all()

    u.advance(5.sec)
    try expect_eq(primary.committed_balance(), replica.committed_balance())
}
```

## 9.3 同语言可编程构建（`build.keel`）与供应链安全

吸收 [Zig Build System](https://ziglang.org/learn/build-system/)、[Go Modules MinVer](https://go.dev/ref/mod) 与 [Bazel Hermeticity](https://bazel.build/basics/hermeticity) 的优点，Keel 彻底告别了黑盒 `build.rs` 与脆弱的 `mtime` 缓存：

1. **密封求值域 `BuildEvalDomain`**：`build.keel` 的 `pub fn build(mut b: Build) -> void` 运行在编译器受限 `comptime` 求值器中（禁联网、禁启动宿主 Shell、禁污染源码树），用类型安全的 `LazyPath` 连接代码生成器与主程序，IDE 和 AI Agent 执行 `keel inspect build-graph --format=json` 即可秒级获取完整构建图。
2. **强类型选项双分支全检（`b.option[T]` → `build_cfg`）**：业务代码里的 `if build_cfg.use_uring { ... } else { ... }` **两侧分支都会接受完整的名称与类型检查**，彻底消灭 `#ifdef` / `#[cfg]` 未激活分支烂掉多年才发现的顽疾。
3. **同主版本 `MinVer` + 跨主版本免改源码并存 + 权限膨胀阻断**：同一依赖图允许 `pg_wire` 的 `1.x` 与 `2.x` 按 `(name, fingerprint, major)` 隔离并存而无需把全仓源码改成 `import ".../v2"`；执行 `keel update` 时，如果某个小版本升级悄悄在 `keel.mod` 新增了 `.net` 或 `.ffi` 权限，工具链默认**直接拦截告警**！

```keel
// build.keel —— 仅在涉及代码生成、自定义选项或 C 混合编译时按需编写
package build

import std.build.{Build, LazyPath}

pub fn build(mut b: Build) -> void {
    let target = b.standard_target()
    let optimize = b.standard_optimize()

    // 1. 声明强类型构建选项（自动生成 keel build --help 中的 -Dmax_conns=[u32]）
    let max_conns = b.option[u32]("max_conns", "Max connections per worker") orelse 65536
    let mut cfg = b.add_options()
    cfg.add("max_conns", max_conns)

    // 2. 编译运行于宿主机 b.host 的纯 Keel 代码生成器，经 LazyPath 连入主服务
    let proto_gen = b.add_exe(
        name: "order-proto-gen",
        root: b.path("tools/proto_gen.keel"),
        target: b.host,
        optimize: .release_fast,
    )
    let mut gen_step = b.add_run_artifact(proto_gen)
    gen_step.add_file_arg(b.path("api/order_v1.proto"))
    let order_pb: LazyPath = gen_step.add_output_file("order_v1.pb.keel")

    // 3. 组装主服务可执行目标（支持 macOS ARM64 一键交叉编译 Linux x86_64/ARM64）
    let mut srv = b.add_exe(name: "order-gateway", root: b.path("src/main.keel"), target: target, optimize: optimize)
    srv.add_options("build_cfg", cfg)
    srv.add_generated_module("order_pb", order_pb)
    b.install_artifact(srv)
}
```

## 9.4 原生 C 互操作（`extern "c"`）与局部 `unsafe` 护栏

当需要复用成熟 C 高性能库（包须在 `keel.mod` 显式声明 `capabilities: [.ffi, .unsafe]`）时，Keel 通过 `@repr(.c)` 与 `@extern` 跳板保护有栈协程安全：

- **默认自动切回 OS 原生线程栈**：普通 `@extern(abi: .c)` 调用自动切至当前 Worker 的数 MB 系统栈执行，绝不撑爆 512KB 协程栈；阻塞型遗留 C 函数可标 `@extern(abi: .c, blocking: true)`（或调用 `ffi.offload_blocking`）自动卸载至阻塞线程池，不饿死协程调度器；极小纯计算函数可标 `fast_leaf: true` 直接在协程栈零开销直调。
- **内存池严格隔离与禁跨边界栈展开**：C `malloc` 的指针必须通过配对的 C 释放函数包裹在受管资源结构体的 `close(mut self)` 中释放，严禁混入 Keel `MemManager`；严禁 `trap` 或 C++ 异常跨越 `extern "c"` 边界展开。

```keel
package compress.c_lz4

@repr(.c)
pub struct CBufferStats {
    pub raw_len: usize,
    pub compressed_len: usize,
}

@extern(abi: .c, symbol: "LZ4_compress_default")
extern "c" fn lz4_compress(src: *const u8, dst: *mut u8, src_size: i32, dst_cap: i32) -> i32

pub fn compress_block(src: []u8, mut dst: []mut u8) -> Result[usize, CompressErr] {
    let src_i32 = try i32.try_from(src.len)
    let dst_i32 = try i32.try_from(dst.len)

    // unsafe 作用域最小化：仅局部放行 extern "c" 裸指针调用，块外借用检查丝毫不减！
    // 调用期间编译器静态维持 src 与 dst 底层缓冲活跃借用保活。
    let written = unsafe {
        lz4_compress(src.as_ptr(), dst.as_mut_ptr(), src_i32, dst_i32)
    }
    if written <= 0 {
        return Err(CompressErr.DstTooSmall)
    }
    return Ok(written as usize)
}
```
