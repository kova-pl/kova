# M11 常驻 LSP 内存验证

## 关闭文档后还保留什么

旧版在每次打开文档时记住路径和 URI。关闭文档只移除正文记录。协议 arena 用量超过 8 MiB 后，`lsp_copy_server` 还会把所有历史 URI 复制到下一轮。因此不断访问不同文件会让可达状态无界增长，即使 macOS `leaks` 报告为零。

`9edfe7c21` 让位置查询优先使用打开文档的 URI。关闭时按规范路径去重，保留最近 64 个无法按原样重建的别名，每对路径和 URI 合计最多 8192 字节，超过限制时回退到规范 URI。这样最近关闭的文档仍能得到客户端原来的拼写。512 KiB 只限制关闭别名的有效字符串内容。活动文档、未读完的帧、容器开销和轮换前的临时分配另计。

## 实测

macOS 27.0.1 arm64，每种模式单独启动一个进程。每轮更改两行无导入的未保存源码，检查诊断、版本、hover 的新函数名和关闭响应。每 100 轮用 `ps` 采 RSS。下表分别给出初始化后、第 2000、第 4000 轮的读数。

| 场景 | 原版 RSS (KiB) | 候选 RSS (KiB) | 候选 malloc 总量 (KB) |
| --- | --- | --- | --- |
| 持续编辑同一文档 | 22848 / 37712 / 38304 | 22880 / 40128 / 39248 | 425 / 4658 / 4658 |
| 同一路径反复开关 | 22832 / 37664 / 37664 | 22832 / 37760 / 38848 | 425 / 7607 / 6389 |
| 每轮开关一个新路径 | 22864 / 38128 / 42576 | 22832 / 40288 / 42016 | 425 / 7735 / 6645 |

两个版本各 9 次进程内 `leaks` 扫描及各 1 次独立的 250 轮新路径退出扫描均报告 0 泄漏字节。退出扫描各有 295 个 malloc 节点，合计 261 KB。候选版另通过 1000 次语义请求、251 个诊断版本的快照测试。

候选版另起进程调用同一脚本的 `probe`，仅跑 `churn` 16000 轮，每 500 轮采样。初始化、第 8000 和第 16000 轮的 RSS 为 22912 / 39120 / 41424 KiB，malloc 总量为 425 / 4658 / 4593 KB，三次扫描均为 0 泄漏字节。

表中候选版新路径后半段 RSS 增加 1728 KiB，同期 malloc 总量减少 1090 KB。RSS 包括已映射代码、分配器保留页等，无法据此分解增长来源。`leaks` 检查不可达分配，无法排除可达缓存增长，也无法逐项检查 arena 子分配。构建间还包含其他提交，表中差值不能单独归因于 URI 修复。本次没有验证大型工作区、CLI 或所有编译路径。

- 原版二进制 SHA-256 为 `41dd0f9990ffa74f48a9a8d1f659bf55f5d213485ec3f266654d81440318aba0`。
- 候选构建来自 `f123e22f49ef34fc619d54e46147c17470eabbe8`，SHA-256 为 `2545f22d897fe9ef38680a82aeff7689fadbf3b35aaf8453513ed065e01c68c1`。

## 复现

在仓库根目录运行。Linux 可去掉 `--leaks` 仅测 RSS 与协议。macOS 扫描发现不可达分配时脚本打印 JSON 并以非零状态退出。

```sh
ulimit -s 32768
python3 tests/lsp/probe_resident_memory.py build/kova --steps 4000 --interval 100 --leaks
python3 tests/lsp/test_snapshot_lifecycle.py build/kova --versions 250
```

另用空诊断回调单独验证 URI 表行为，覆盖 80 个别名、活跃文档、跨拼写关闭、规范路径重开和超长别名。对照使用 `4ec1a3cb1` 的 driver 时在旧别名应被淘汰处失败，修复后通过。

```sh
d=$(mktemp -d "$PWD/build/lsp-closed.XXXXXXXX")
python3 tests/stage_stage1_test_harness.py --checkout-imports "$d/stage" tests/lsp/closed_aliases.kova
KEEL_INSTALLED_ROOT="$PWD" KEEL_SOURCE_ROOT="$PWD" KEEL_STD_DIR="$PWD/std" KOVA_STD_DIR="$PWD/std" \
  KEEL_CGU_JOBS=1 KEEL_CGU_COUNT=1 KEEL_CGU_CACHE=0 KEEL_FRONTEND_CACHE=0 \
  build/kova build "$d/stage/compiler/closed_aliases.kova" --self-link --opt=0 -o "$d/case"
"$d/case"
```

## M11.5 字符串跨域保留

`std.text.copy_string(text)` 在调用点的活动内存域内创建独立快照。它按字节长度复制，保留内嵌 NUL 和 UTF-8，时间与最坏额外空间都随字节数线性增长。短串可内联。调用不会挂起，可能分配，分配失败会触发陷阱。编译器拒绝在 `@no_alloc` 函数中调用它。

```kova
import std.mem.{ArenaMgr, ByteSize}
import std.text.{copy_string}

fn main() {
    let old = ArenaMgr.new(ByteSize.b(4096))
    let fresh = ArenaMgr.new(ByteSize.b(4096))
    defer fresh.destroy()
    let name = with (mem: old) { copy_string("file:///workspace/unsaved_document.kova") }
    let saved = with (mem: fresh) { copy_string(name) }
    old.destroy()
    assert_eq(saved, "file:///workspace/unsaved_document.kova")
}
```

复制时源数据必须仍然有效，使用快照期间目标域也要保持存活。目标域由调用方选择。LSP 轮换 Arena 时，将工作区、已打开文件的 URI 和正文、保留的别名以及尚未接收完整的帧一起复制进新域，完成后才回收旧域。复制字符串不会自动迁移包含它的整个结构。若要从嵌套 Arena 递归迁出受支持的值，可参照 [前端快照](../../compiler/kova_s1_driver.kova) 中的 `frontend.evacuate(rows)`，其目标由外层作用域提供。

语言层的 `String.clone()` 在当前域内复制，锁定的引导种子尚不识别该方法。自举源码和普通应用都可直接调用 `copy_string`。请勿依赖空串拼接强制复制。生成器内部对 `String.clone()` 和隔离陷阱消息使用的 KIR 拼接仅涉及代码生成，用户无需模仿。

- [公共接口验收](../../tests/cli/test_copy_string.py)覆盖目标域分配、销毁源域后的内容、空串、内嵌 NUL 以及禁分配反例。
- [LSP 原生协议验收](../../tests/lsp/test_snapshot_lifecycle.py)在保留未保存文档时分块接收 512 KiB 通知，使不完整帧跨过 8 MiB 的协议临时内存阈值。后续语义查询核对文件内容和 URI。

## M11.5 原生 Arena 与迁移计量

普通程序和编译器使用同一套运行时计数器。以下命令将报告写到本地文件。每次运行使用独立路径，避免父子进程互相覆盖。优化构建需要在链接时用 `KEEL_BENCH_BUILD=1` 选择完整原生运行库。紧凑运行库与最小 Wasm 运行库都不自动导出此报告。

```sh
KEEL_BENCH_BUILD=1 build/kova build program.kova --opt=2 -o ./program
KEEL_BENCH_COUNTERS_OUT="$PWD/program.json" ./program
KEEL_BENCH_COUNTERS_OUT="$PWD/lint.json" build/kova lint program.kova --format=json
KOVA_BIN="$PWD/build/kova" python3 -m pytest -q tests/cli/test_arena_retirements.py
```

|JSON 字段|单位与边界|
|---|---|
|`arena_retirements.count`|计量窗口内已回收的原生 bump Arena 次数，包括运行时根域和 Island 后端。复用同一地址时按不同生命周期分别计数|
|`arena_retirements.used_bytes_total`|这些域回收时的 `used` 之和，单位为字节，包括域内计费的头部和对齐开销。已回收的内存可能再利用|
|`arena_retirements.single_arena_peak_bytes`|最大单域高水位，单位为字节。域内计费用量单调增长，回收时采集即可。多个同时存活的域不会相加|
|`logical_counters.evacuate_calls`|原生字符串及字节缓冲区 ABI 迁移调用次数，包括直接复用内联或静态字符串的调用|
|`logical_counters.evacuate_bytes`|上述操作成功复制的有效载荷字节，不计容量、尾零、普通切片复制、容器本身和自定义搬迁逻辑。嵌套字符串逐次计数|

正在使用的域可读取 `ArenaMgr.used()`。进程的峰值 RSS 可单独用编译器的 `KOVA_STAGE_MEM_TRACE=1` 查看。回收计数不包含尚未回收的域，不能据此推导同时存活总量、断言泄漏为零或替代退出扫描。重置时仍存活的域若在下个窗口退休，按其完整生命周期计入下个窗口。未修改原有 C 快照布局。

macOS arm64 定向复验使用 `f123e22f4` 冻结的编译器对象及 SDK，重链 `e29f70dd6`、`a25e5ebdf` 的运行库。普通程序 O0 和 O2 的一次动态字符串迁移均计 40 字节。字节缓冲区 ABI 的两字汉字迁移从漏计修正为 6 字节。对相同字符串示例的独立 lint 进程记录 333 次回收，累计 65,347,296 字节，最大单域 51,705,712 字节，显式迁移 270 字节。前三项与 `KOVA_ARENA_WARN_BYTES=1` 输出的逐域记录逐项核对。路径、工具链和输入均会影响具体数值，回归测试检查同次运行的一致性。该定向重链未验证完整自举固定点。
