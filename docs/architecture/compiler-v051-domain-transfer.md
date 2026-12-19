# M11.5 跨域复制与字段来源

同一层作用域可以有多个 Arena。生命周期检查必须回答某个值的哪些字段仍然依赖某个 Arena，包括最后一次读取、通过函数返回的值和隐式析构。只比较词法深度无法识别同一作用域中提前销毁的实例。

## 普通 Kova 示例

`with (mem: ...)` 选择当前内存域。退出块时 Arena 仍由创建者管理。下面的函数把返回记录的两个字段分别分配到当前域和显式的目标域。

```kova
import std.mem.{ArenaMgr, ByteSize}
import std.text.{copy_string}

struct Report[T] {
    scratch: String,
    published: T,
}

fn prepare(target: ArenaMgr) -> Report[String] {
    let text = "a dynamic string with over 23 bytes" + "!"
    let published = with (mem: target) { copy_string(text) }
    return Report[String]{scratch: text, published: published}
}

fn main() -> i64 {
    let target = ArenaMgr.new(ByteSize.b(65536))
    defer target.destroy()
    let scratch = ArenaMgr.new(ByteSize.b(65536))
    let report = with (mem: scratch) { prepare(target) }
    scratch.destroy()
    assert_eq(report.published, "a dynamic string with over 23 bytes!")
    return 42
}
```

把最后的 `report.published` 改成 `report.scratch` 会触发 E0707。在目标域提前销毁时，读取 `report.published` 也会触发 E0707。先读取并结束所有依赖，或在源域仍然有效时显式复制。值中即使只有一个字段仍依赖源域，也不能在销毁后继续按整体使用。

## 选择迁移操作

|目的|操作|目标与代价|
|---|---|---|
|复制指定字符串|在目标域内调用 `std.text.copy_string(text)`|按字节长度复制，保留内嵌零字节。短字符串可能内联|
|整条记录迁出当前 Arena|在 `with (mem: scratch)` 内调用 `scratch.evacuate(record)`|递归复制可迁移的缓冲区到进入块前的域。外层也是 Arena 时，复制结果仍依赖外层域|
|显式创建带域的唯一容器|`Vec[T].new_in(owner)` 或 `Bytes.new_in(owner)`|必须先释放或移交容器，再销毁 owner。移交容器的所有权仍保留原先的存储依赖|
|把字节内容独立保存|`bytes.evacuate()` 或 `bytes.slice_copy(start, end)`|返回 Result，成功后副本独立拥有堆缓冲区，原对象仍由原所有者管理|

普通 `Vec` 和 `Bytes` 具有唯一所有权。直接把此类值交给 `scratch.evacuate` 会触发 E0905。为避免隐式深复制和双重释放，显式选择容器提供的操作。即使复制了容器本身，元素中引用的存储也可能另有来源。

## 验证范围

检查器在构造、投影和调用时记录来源关系。函数摘要以负数表示显式形参，零表示隐式当前域，正数表示新建实例的来源位置。调用时分开代入各项来源并保留字段路径。无法核实的包装和调用保守合并依赖。递归投影超过分析预算时拒绝，不能据此假定字段独立。

普通程序的可执行正反例见 [test_domain_sources.py](../../tests/cli/test_domain_sources.py)。[test_arena_escape_and_budget_lint.py](../../tests/cli/test_arena_escape_and_budget_lint.py) 覆盖词法逃逸与字节所有者， [domain_sources.kova](../../tests/conformance/domain_sources.kova) 覆盖约束传播与递归预算。覆盖这些调用路径不能证明任意动态调用、FFI 或所有递归对象图都安全。切换编译器还需要独立通过自举与业务验收。
