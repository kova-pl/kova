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
""", output=("drop 20", "drop 22")),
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
