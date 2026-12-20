"""M0d probes. A rejected case must match the intended error at its source site."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    name: str
    source: str
    error: tuple[str, str] | None = None  # source fragment, diagnostic regex
    output: tuple[str, ...] = ()
    library: str = ""


SIGNAL = """import std.collections.{Vec}

struct Signal[T] { value: T }
"""

EDIT = """fn edit(mut left: i64, mut right: i64) {
    right += left
    left = 0
}
"""

CASES = [
    Case("vec_signal", SIGNAL + """
fn main() -> i64 {
    let mut signals = Vec[Signal[i64]].with_capacity(1)
    assert(signals.pop().is_none())
    let mut i: i64 = 0
    while i < 64 {
        signals.push(Signal[i64] { value: i })
        i += 1
    }
    while i > 0 {
        i -= 1
        let Some(move signal) = signals.pop() else { return 1 }
        if signal.value != i { return 2 }
    }
    return if signals.len() == 0 { 42 } else { 3 }
}
"""),
    Case("vec_nested_drop", SIGNAL + """
@unique
struct Ticket { id: i64 }
impl Drop for Ticket {
    fn drop(move self) -> void { println(f"drop {self.id}") }
}

fn main() -> i64 {
    let mut signals = Vec[Signal[Ticket]].with_capacity(1)
    signals.push(Signal[Ticket] { value: Ticket { id: 20 } })
    signals.push(Signal[Ticket] { value: Ticket { id: 22 } })
    let Some(move signal) = signals.pop() else { return 1 }
    let Some(first) = signals.get(0) else { return 2 }
    return first[0].value.id + signal.value.id
}
""", output=("drop 22", "drop 20")),
    Case("vec_after_move", SIGNAL + """
fn main() -> i64 {
    let mut signals = Vec[Signal[i64]].with_capacity(1)
    let other = move signals
    signals.push(Signal[i64] { value: 42 })
    return other.len()
}
""", ("signals.push", "E0208.*moved")),
    Case("scalar", EDIT + """
fn main() -> i64 {
    let mut left: i64 = 20
    let mut right: i64 = 22
    edit(mut left, mut right)
    return if left == 0 { right } else { 1 }
}
"""),
    Case("field", EDIT + """
struct Controller { input: i64, output: i64 }
fn main() -> i64 {
    let mut state = Controller { input: 20, output: 22 }
    edit(mut state.input, mut state.output)
    return if state.input == 0 { state.output } else { 1 }
}
"""),
    Case("overlap", EDIT + """
fn main() -> i64 {
    let mut n: i64 = 21
    edit(mut n, mut n)
    return n
}
""", ("edit(mut n", "overlap")),
    Case("callback", """
fn invoke(cb: fn(mut i64) -> i64) -> i64 {
    let mut n: i64 = 20
    if cb(mut n) != 42 { return 1 }
    return n
}
fn main() -> i64 {
    return invoke(|value| {
        value += 22
        return value
    })
}
"""),
    Case("callback_overlap", """
fn invoke(cb: fn(mut i64, mut i64) -> i64) -> i64 {
    let mut n: i64 = 21
    return cb(mut n, mut n)
}
fn main() -> i64 {
    return invoke(|a, b| { a += b; return a })
}
""", ("cb(mut n", "overlap")),
    Case("write_before_error", """
fn fail(mut n: i64) -> Result[i64, i64] {
    n += 22
    return Err(7)
}
fn main() -> i64 {
    let mut n: i64 = 20
    return match fail(mut n) { Ok(_) => 1, Err(e) => if e == 7 { n } else { 2 } }
}
"""),
    Case("write_before_cancel", """import std.task.{TaskMgr, cancel_current, is_canceled}
import std.time.{Deadline}

fn cancel(mut n: i64) {
    n += 22
    cancel_current()
}
fn main() -> i64 {
    let manager = TaskMgr.local(1)
    defer manager.destroy()
    assert(manager.spawn(move || {
        let mut n: i64 = 20
        cancel(mut n)
        assert(is_canceled())
        println(f"updated {n}")
    }).is_ok())
    assert(manager.join(Deadline.none()))
    return 42
}
""", output=("updated 42",)),
]

# All four bounds have the same forwarding shape. No hand-written marker trait
# could exercise the compiler's structural capability rules for i64.
for capability in ("Copy", "Clone", "Send", "Sync"):
    prefix = f"fn require[T: {capability}](move x: T) -> T {{ return move x }}\n"
    for visibility in ("private", "public"):
        export = "pub " if visibility == "public" else ""
        CASES.append(Case(
            f"missing_{capability}_{visibility}",
            prefix + export + """fn relay[T](move x: T) -> T {
    return require(move x)
}
fn main() -> i64 { return 42 }
""", ("return require", rf"\b{capability}\b")))
    CASES.append(Case(
        f"explicit_{capability}",
        prefix + f"fn relay[T: {capability}](move x: T) -> T {{ return require(move x) }}\n"
        "fn main() -> i64 { return relay[i64](42) }\n"))

LIBRARY = """package v051.lib
pub trait Read { fn read(self) -> i64 }
pub fn apply_read[T: Read](x: T) -> i64 { return x.read() }
"""
CONDITIONAL = """trait Read { fn read(self) -> i64 }
struct Wrapper[T] { item: T }
impl[T: Read] Read for Wrapper[T] {
    fn read(self) -> i64 { return self.item.read() }
}
struct Reading { n: i64 }
struct Opaque { n: i64 }
impl Read for Reading { fn read(self) -> i64 { return self.n } }
"""
ASSOCIATED = """trait Source {
    type Item
    fn read(self) -> Self.Item
}
struct Slot { n: i64 }
impl Source for Slot {
    type Item = i64
    fn read(self) -> i64 { return self.n }
}
"""

CASES += [
    Case("cross_package", """package v051.main
import lib
struct Reading { n: i64 }
impl Read for Reading { fn read(self) -> i64 { return self.n } }
fn relay[T: Read](x: T) -> i64 { return apply_read(x) }
fn main() -> i64 { return relay(Reading { n: 42 }) }
""", library=LIBRARY),
    Case("cross_package_missing", """package v051.main
import lib
fn relay[T](x: T) -> i64 { return apply_read(x) }
fn main() -> i64 { return 42 }
""", ("apply_read", "bound.*Read"), library=LIBRARY),
    Case("conditional_impl", CONDITIONAL + """
fn main() -> i64 {
    let x = Wrapper[Reading] { item: Reading { n: 42 } }
    return x.read()
}
"""),
    Case("conditional_impl_missing", CONDITIONAL + """
fn relay[T](x: Wrapper[T]) -> i64 { return x.read() }
fn main() -> i64 { return 42 }
""", ("return x.read()", r"\bRead\b")),
    Case("associated_type", ASSOCIATED + """
fn read(slot: dyn Source[Item = i64]) -> i64 { return slot.read() }
fn main() -> i64 { return read(Slot { n: 42 }) }
"""),
    Case("associated_type_mismatch", ASSOCIATED + """
fn read(slot: dyn Source[Item = bool]) -> bool { return slot.read() }
fn main() -> i64 { return if read(Slot { n: 42 }) { 42 } else { 1 } }
""", ("read(Slot", "associated binding")),
]

TASK = """import std.task.{TaskMgr, scope, monotonic_now_ns}
import std.io.{Reactor}
import std.time.{Deadline, Duration}

fn wait_for_timer() {
    let reactor = Reactor.create()
    defer reactor.destroy()
    let start = monotonic_now_ns()
    assert(reactor.sleep(Duration.from_ms(10)).is_ok())
    assert(monotonic_now_ns() >= start + 10000000)
}
"""

SCOPED = TASK + """
fn main() -> i64 {
    let manager = TaskMgr.isolated(2, 0)
    defer manager.destroy()
    let items: [2]i64 = [20, 22]
    let source = items[..]
    let result = scope[i64](manager, Deadline.none(), |children| {
        assert(children.spawn(move || {
            defer { println("child released") }
            wait_for_timer()
            println(f"read {source[0] + source[1]}")
        }).is_ok())
        return 42
    })
    println("drained")
    return result catch { return 1 }
}
"""

CASES += [
    Case("timer_owned", SCOPED.replace("let source = items[..]", "let source = items"),
         output=("read 42", "child released", "drained")),
    Case("timer_borrow", SCOPED, output=("read 42", "child released", "drained")),
    Case("timer_escape", TASK + """
fn launch(manager: TaskMgr) {
    let items: [2]i64 = [20, 22]
    let source = items[..]
    assert(manager.spawn(move || {
        wait_for_timer()
        println(f"read {source[0] + source[1]}")
    }).is_ok())
}
fn main() -> i64 {
    let manager = TaskMgr.isolated(2, 0)
    defer manager.destroy()
    launch(manager)
    assert(manager.join(Deadline.none()))
    return 42
}
""", ("manager.spawn", "E0712")),
]

# A local executor must let the parent resume while the shielded child waits.
# Cancellation takes effect before the final read, and drain must follow defer.
CANCEL = """import std.task.{TaskMgr, scope, with_cancel_shield}
import std.sync.{Completion}
import std.io.{Reactor}
import std.time.{Deadline, Duration}

fn main() -> i64 {
    let manager = TaskMgr.local(8)
    defer manager.destroy()
    assert(manager.spawn(move || {
        let ready = Completion.create()
        defer ready.destroy()
        let canceled = Completion.create()
        defer canceled.destroy()
        let items: [2]i64 = [20, 22]
        let source = items[..]
        let result = scope[i64](manager, Deadline.none(), |children| {
            assert(children.spawn(move || {
                defer { println("child released") }
                with_cancel_shield[void](Duration.from_ms(3000), || {
                    ready.complete()
                    assert(canceled.wait().is_ok())
                    let reactor = Reactor.create()
                    defer reactor.destroy()
                    assert(reactor.sleep(Duration.from_ms(10)).is_ok())
                    println(f"last read {source[0] + source[1]}")
                })
            }).is_ok())
            assert(ready.wait().is_ok())
            children.cancel()
            println("cancel requested")
            canceled.complete()
            return 7
        })
        assert(result.is_err())
        println("drained")
    }).is_ok())
    assert(manager.join(Deadline.none()))
    return 42
}
"""
EVENTS = ("cancel requested", "last read 42", "child released", "drained")
CASES += [
    Case("cancel_owned", CANCEL.replace("let source = items[..]", "let source = items"),
         output=EVENTS),
    Case("cancel_borrow", CANCEL, output=EVENTS),
]

SNAPSHOT = """package v051.lib
pub struct Snapshot { pub view: []i64, pub total: i64 }
pub fn summarize(items: []i64) -> Snapshot {
    return Snapshot { view: items, total: items[0] + items[1] }
}
"""

CASES += [
    Case("controller", """package v051.main
import lib

struct Signal[T] { value: T }
struct Store { input: Signal[i64], output: Signal[i64] }

fn update(mut state: Store, callback: fn(i64, mut i64) -> i64) -> i64 {
    return callback(state.input.value, mut state.output.value)
}

fn snapshot_total(left: i64, right: i64) -> i64 {
    let values: [2]i64 = [left, right]
    let result = summarize(values[..])
    assert(result.view[0] == left && result.view[1] == right)
    return result.total
}

fn main() -> i64 {
    let mut state = Store { input: Signal[i64] { value: 20 }, output: Signal[i64] { value: 2 } }
    let readback = update(mut state, |input, output| {
        output += input
        return output
    })
    if readback != 22 || state.output.value != 22 { return 1 }
    return snapshot_total(state.input.value, state.output.value)
}
""", library=SNAPSHOT),
    Case("controller_escape", """package v051.main
import lib
fn escape() -> Snapshot {
    let values: [2]i64 = [20, 22]
    return summarize(values[..])
}
fn main() -> i64 { return 42 }
""", ("return summarize", "E0712"), library=SNAPSHOT),
]

# Real background delivery, with explicit generation checks supplied by the
# caller until an Owner API exists. The worker cannot reply before remount.
CASES.append(Case("controller_remount", """import std.task.{TaskMgr}
import std.sync.{Channel, Completion}
import std.time.{Deadline}

struct Ticket { key: i64, generation: i64 }
struct Component { ticket: Ticket, output: i64 }
fn apply(mut state: Component, request: Ticket, value: i64) -> bool {
    if request.key != state.ticket.key || request.generation != state.ticket.generation {
        return false
    }
    state.output = value
    return true
}
fn main() -> i64 {
    let manager = TaskMgr.isolated(2, 0)
    defer manager.destroy()
    let remounted = Completion.create()
    defer remounted.destroy()
    let replies = Channel.create(1)
    defer replies.destroy()
    let old = Ticket { key: 7, generation: 1 }
    let mut state = Component { ticket: old, output: 0 }
    assert(manager.spawn(move || {
        assert(remounted.wait().is_ok())
        assert(replies.send(99).is_ok())
    }).is_ok())
    let current = Ticket { key: 7, generation: 2 }
    state = Component { ticket: current, output: 20 }
    remounted.complete()
    let stale = replies.recv() catch { return 1 }
    assert(manager.join(Deadline.none()))
    if apply(mut state, old, stale) || state.output != 20 { return 2 }
    assert(apply(mut state, current, 42))
    return state.output
}
"""))

# M5. A snapshot cannot become an implicit write-back slot. Scoped callback
# parameters, on the other hand, must update the original storage immediately.
CALLBACK_SORT = """import std.collections.{Vec}
fn main() -> i64 {
    let mut values = Vec[i64].with_capacity(3)
    values.push(5)
    values.push(42)
    values.push(7)
    let direction: i64 = 1
    values.sort_by(|a: i64, b: i64| -> bool { return a * direction < b * direction })
    return values.pop() ?? 1
}
"""
MEASURE = """struct Size { width: i64, height: i64 }
fn measure(mut out: Size, compute: fn(mut Size) -> i64) -> i64 {
    return compute(mut out)
}
fn main() -> i64 {
    let mut out = Size { width: 20, height: 0 }
    let spacing = 2
    let result = measure(mut out, |size| {
        size.height = size.width + spacing
        return size.height
    })
    return if result == 22 { out.width + out.height } else { 1 }
}
"""
ENTITY_PAIR = """import std.collections.entity_store.{EntityStore, LeaseErr}
struct Node { width: i64 }
fn main() -> i64 {
    let mut nodes = EntityStore[Node].new()
    let a = nodes.insert(Node { width: 20 })
    let b = nodes.insert(Node { width: 18 })
    let delta = 2
    let same = nodes.modify_pair(a, a, |l, r| -> i64 { assert(false); return 0 })
    let Err(LeaseErr.SameEntityPairForbidden) = same else { return 1 }
    let result = nodes.modify_pair(a, b, |l, r| -> Result[i64, i64] {
        l.width += delta
        r.width += delta
        return Err(7)
    }) catch _ { return 2 }
    let Err(7) = result else { return 3 }
    let left = nodes.remove(a) ?? { return 4 }
    let right = nodes.remove(b) ?? { return 5 }
    return left.width + right.width
}
"""
MIXED_CALLBACK = """fn apply(cb: fn(mut i64, i64) -> i64) -> i64 {
    let mut value: i64 = 21
    return cb(mut value, value)
}
fn main() -> i64 { return apply(|a,b| { a += b; return a }) }
"""
CASES += [
    Case("callback_sort", CALLBACK_SORT),
    Case("callback_entity_pair", ENTITY_PAIR),
    Case("callback_measure", MEASURE),
    Case("callback_measure_capture", MEASURE.replace("size.width + spacing", "out.width + spacing"),
         ("measure(mut out, |size|", "E0909.*capture")),
    Case("callback_measure_reverse", MEASURE.replace(
        "mut out: Size, compute: fn(mut Size) -> i64", "compute: fn(mut Size) -> i64, mut out: Size"
    ).replace("measure(mut out, |size|", "measure(|size|").replace(
        "size.width + spacing", "out.width + spacing").replace("    })", "    }, mut out)"),
         ("}, mut out)", "E0909.*capture")),
    Case("callback_measure_indirect_write", "@no_suspend\nfn update(mut n: i64) { n += 1 }\n" +
         MEASURE.replace("let spacing", "let mut spacing").replace(
             "size.height =", "update(mut spacing)\n        size.height ="),
         ("update(mut spacing)", "E0203.*captured")),
    Case("callback_measure_method_write", MEASURE.replace("fn measure", """impl Size {
    @no_suspend
    fn inc(mut self) { self.width += 1 }
}
fn measure""").replace("let spacing = 2", "let mut other = Size { width: 2, height: 0 }").replace(
        "size.height = size.width + spacing", "other.inc()\n        size.height = size.width + other.width"),
         ("other.inc()", "E0203.*captured")),
    Case("callback_view_escape", """fn loan(cb: fn(mut [2]i64) -> []i64) -> []i64 {
    let mut pair: [2]i64 = [20, 22]
    return cb(mut pair)
}
fn main() -> i64 {
    let view = loan(|items| { return items[..] })
    return view[0] + view[1]
}
""", ("return items", "E0707|E0712|E0943")),
    Case("callback_shorthand_escape", """struct Point { x: i64 }
fn apply(cb: fn(mut i64) -> i64) -> i64 {
    let mut x: i64 = 42
    return cb(mut x)
}
fn main() -> i64 {
    return apply(|x| {
        let getter = || -> Point { return Point { x } }
        return 42
    })
}
""", ("return Point", "E0943.*scoped mutable")),
    Case("callback_mixed", MIXED_CALLBACK, ("return cb", "E0909.*overlap")),
    Case("callback_mixed_reverse", MIXED_CALLBACK.replace("mut i64, i64", "i64, mut i64").replace(
        "mut value, value", "value, mut value").replace("a += b; return a", "b += a; return b"),
         ("return cb", "E0909.*overlap")),
    Case("callback_disjoint_fields", """struct Pair { x: i64, y: i64 }
fn apply(cb: fn(mut i64, i64) -> i64) -> i64 {
    let mut p = Pair { x: 20, y: 22 }
    return cb(mut p.x, p.y)
}
fn main() -> i64 { return apply(|a,b| { a += b; return a }) }
"""),
]
