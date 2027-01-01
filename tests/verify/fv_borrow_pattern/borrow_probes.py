"""Concrete programs paired with lifetime events, never expected diagnostics."""

if __package__:
    from .borrow import Op
else:
    from borrow import Op


YIELD = "unsafe { keel_coro_yield() }"
RESOURCE = """
@unique
struct Ticket { id: i64 }
impl Drop for Ticket { fn drop(move self) {} }
struct Pair { left: Ticket, right: Ticket }
fn take(move x: Ticket) {}
fn inspect(p: Pair) -> i64 { return p.left.id }
"""
PAIR = "let mut p = Pair { left: Ticket { id: 1 }, right: Ticket { id: 2 } }\n"
LOCAL = """
@thread_bound
struct Local { id: i64 }
"""
ARRAY = "let mut a: [2]i64 = [1, 2]\n"


def probes():
    def case(name, events, body, *, params="", result="void", prefix="", **place):
        source = (prefix + 'extern "C" fn keel_coro_yield()\n'
                  + f"fn probe({params}) -> {result} {{\n{body}\n}}\n"
                  + "fn main() -> i64 { return 0 }\n")
        return name, tuple(Op[e] for e in events.split()), place, source

    # Keep both holders live past the second issue. The shared/shared case
    # exercises a legal overlap on exactly the same storage.
    for first in ("SHARED", "MUT"):
        for second in ("SHARED", "MUT"):
            def issue(mode):
                return "a.as_mut_slice()" if mode == "MUT" else "a.as_slice()"

            yield case(f"{first}_{second}", f"{first} {second} USE_VIEW USE_VIEW",
                       ARRAY + f"let x = {issue(first)}\nlet y = {issue(second)}\n"
                       "return x[0] + y[0]", result="i64")
    yield case("last_use", "MUT USE_VIEW END_MUT SHARED USE_VIEW",
               ARRAY + "let x = a.as_mut_slice()\nx[0] = 5\nlet y = a.as_slice()\nreturn y[0]",
               result="i64")
    yield case("immutable", "MUT", "let a = [1, 2]\nlet x = a.as_mut_slice()\nx[0] = 3",
               writable=False)
    yield case("overwrite_live", "SHARED REPLACE USE_VIEW",
               'let mut s = "old"\nlet v = s.as_bytes()\ns = "new"\nreturn v[0]', result="u8")
    yield case("overwrite_dead", "SHARED USE_VIEW END_SHARED REPLACE",
               'let mut s = "old"\nlet v = s.as_bytes()\nlet n = v[0]\ns = "new"\nreturn n',
               result="u8")

    # Whole and projected moves, moved closure capture and replacement.
    ticket = "let mut x = Ticket { id: 1 }\n"
    yield case("move", "READ MOVE", ticket + "let _ = x.id\ntake(move x)", prefix=RESOURCE)
    yield case("borrowed_move", "MOVE", "take(move x)", params="x: Ticket", external=True,
               prefix=RESOURCE)
    yield case("double_move", "MOVE MOVE", ticket + "take(move x)\ntake(move x)", prefix=RESOURCE)
    yield case("move_capture", "MOVE READ", ticket + "let f = move || x.id\nlet _ = x.id",
               prefix=RESOURCE)
    yield case("partial_parent", "PARTIAL_MOVE READ",
               PAIR + "take(move p.left)\nlet _ = inspect(p)", prefix=RESOURCE)
    yield case("partial_field", "PARTIAL_MOVE READ",
               PAIR + "take(move p.left)\ntake(move p.left)", prefix=RESOURCE)
    yield case("restore_field", "PARTIAL_MOVE REPLACE READ",
               PAIR + "take(move p.left)\np.left = Ticket { id: 3 }\nlet _ = inspect(p)", prefix=RESOURCE)
    for op, method in [("SHARED", "as_slice"), ("MUT", "as_mut_slice")]:
        yield case("moved_" + op, f"MOVE {op}",
                   f"let mut v = Vec[i64].new()\nlet w = move v\nlet _ = v.{method}()",
                   prefix="import std.collections.{Vec}\n")

    yield case("return_stack", "SHARED RETURN_VIEW", ARRAY + "return a[..]", result="[]i64")
    yield case("return_param", "SHARED RETURN_VIEW", "let v = a[0..1]\nreturn v",
               params="a: []i64", external=True, writable=False, result="[]i64")
    yield case("nested_return", "SHARED LEAVE RETURN_VIEW",
               "let mut v: []i64 = []\n{\n" + ARRAY + "v = a[..]\n}\nreturn v", result="[]i64")
    yield case("derived_escape", "SHARED RETURN_VIEW",
               'let s = "local"\nlet v = s.as_bytes()\nreturn v[1..3]', result="[]u8")

    short = 'let s = "short"\nlet v = s.as_bytes()\n'
    for name, point in [("yield", YIELD), ("select", "let _ = select { tick_ns(0) => 0 }"),
                        ("opaque", "cb()")]:
        yield case(name, "SHARED SUSPEND USE_VIEW", short + point + "\nreturn v[0]",
                   params="cb: fn() -> void" if name == "opaque" else "", result="u8")
    yield case("short_closure", "SHARED SUSPEND USE_VIEW",
               short + "let f = || -> u8 { return v[0] }\n" + YIELD + "\nreturn f()", result="u8")
    yield case("scalar_snapshot", "SHARED USE_VIEW END_SHARED SUSPEND",
               short + "let n = v[0]\n" + YIELD + "\nreturn n", result="u8")
    yield case("long_shared", "SHARED SUSPEND USE_VIEW", YIELD + "\nreturn v[0]",
               params="v: []u8", external=True, writable=False, result="u8")
    yield case("entry_mut", "MUT SUSPEND USE_VIEW", YIELD + "\nv[0] = 1",
               params="v: []mut u8", external=True)
    yield case("end_mut", "MUT USE_VIEW END_MUT SUSPEND", "v[0] = 1\n" + YIELD,
               params="v: []mut u8", external=True)

    capture = "let x = Local { id: 1 }\nlet f = move || x.id\n"
    yield case("local_yield", "CAPTURE_LOCAL SUSPEND", capture + YIELD + "\nreturn f()",
               prefix=LOCAL, result="i64")
    yield case("local_spawn", "CAPTURE_LOCAL SPAWN", capture + "let _ = spawn(f)", prefix=LOCAL)
    yield case("plain_callback", "CAPTURE_LOCAL SPAWN", "let _ = spawn(cb)", params="cb: fn() -> void")
    yield case("send_spawn", "CAPTURE_SEND SPAWN",
               "let x: i64 = 1\nlet f = move || x + 2\nlet _ = spawn(f)")
