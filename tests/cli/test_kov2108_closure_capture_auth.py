"""KOV-2108 closure permissions, projected loans, and environment storage."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
STATE = "struct State { config: i64, metrics: i64 }"
INIT = "let mut state = State { config: 3, metrics: 0 }"
TICKET = """@unique
struct Ticket { id: i64 }
impl Drop for Ticket {
    fn drop(move self) { println(f"drop {self.id}") }
}"""
RESOURCE = "let t = Ticket { id: 71 }"
INCREMENT = "fn increment(mut x: i64) { x += 1 }"
X = "let mut x: i64 = 7"


def program(body, header=""):
    return f"{header}\nfn main() {{\n{body}\n}}\n"


class ClosureAuthorization(unittest.TestCase):
    def invoke(self, source, *args, module=None):
        with tempfile.TemporaryDirectory(prefix="kov2108-") as directory:
            root = Path(directory)
            if module:
                (root / "snapshot").mkdir()
                (root / "snapshot/snapshot.kova").write_text(module, encoding="utf-8")
            src = root / "main.kova"
            src.write_text(source, encoding="utf-8")
            return subprocess.run(
                [COMPILER, *args, src], cwd=root, text=True, capture_output=True,
                timeout=240, env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT),
                                      KOVA_STD_DIR=str(ROOT / "std")), encoding="utf-8")

    def check(self, source, *flags):
        result = self.invoke(source, "check", "--format=json", *flags)
        self.assertTrue(result.stdout, (source, result.stderr))
        diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
        errors = [d for d in diagnostics if d["severity"] == "error"]
        self.assertEqual(bool(errors), bool(result.returncode), (source, result))
        return errors

    def assert_accept(self, source):
        self.assertEqual(self.check(source), [], source)

    def assert_reject(self, source, code, at, *fragments):
        errors = self.check(source)
        line = source.count("\n", 0, source.index(at)) + 1
        matches = [d for d in errors if d["code"] == code and d["line"] == line]
        self.assertTrue(matches, (source, line, code, errors))
        for fragment in fragments:
            self.assertIn(fragment, matches[0]["message"])

    def assert_run(self, source, expected, module=None):
        for level in ("-O0", "-O2"):
            with self.subTest(level=level):
                result = self.invoke(source, "run", level, "--verify-llvm", module=module)
                self.assertEqual(result.returncode, 0, (source, result.stderr))
                self.assertEqual(result.stdout.splitlines(), expected, source)

    def test_write_authorization(self):
        for binding in ("let f =", "let mut f =", "let mut f: mut fn() =",
                        "let mut f = move"):
            with self.subTest(binding=binding):
                self.assert_reject(program(f"{X}\n{binding} || {{\nx += 1\n}}"),
                                   "E0961", "x +=", "mut ||")
        self.assert_accept(program(f"{X}\nlet mut f: mut fn() -> i64 = || x\nf()"))
        self.assert_reject(program("let x = 0\nlet mut f = mut || { x += 1 }"),
                           "E0203", "x +=")
        self.assert_reject(program(f"{X}\nlet f = mut || {{ x += 1 }}\nf()"),
                           "E0203", "f()")

    def test_raw_pointer_capture_writes(self):
        addr = "unsafe { builtin.stack_addr(x) }"
        self.assert_accept(program(
            f"{X}\nlet p = {addr}\nlet f = || {{ unsafe {{ *p = 9 }} }}\nf()"))
        self.assert_reject(program(
            f"{X}\nlet mut p = {addr}\nlet f = || {{ p = {addr} }}"),
            "E0961", "let f", "captured `p`")

    def test_argument_receiver_and_parameter_permissions(self):
        self.assert_reject(program(f"{X}\nlet f = || increment(mut x)", INCREMENT),
                           "E0961", "increment(mut x)")
        self.assert_reject(program("let mut v = Vec[i64].new()\nlet f = || v.push(1)",
                                   "import std.collections.{Vec}"), "E0961", "v.push")
        self.assert_reject(program(f"{X}\nlet f = |mut n: i64| {{ x += n }}"),
                           "E0961", "x +=")
        self.assert_accept(program("let f = |mut n: i64| { n += 1 }"))
        self.assert_reject(program(f"{X}\nlet f = || identity(x)\nx = 8\nf()",
                                   "fn identity(n: i64) -> i64 { return n }"),
                           "E0944", "x = 8")

    def test_borrowed_consumption(self):
        for expr in ("|| t.drop()", "mut || t.drop()", "|| -> Ticket { return move t }",
                     "|| take(move t)", "|| { let inner = move || t.drop(); inner() }"):
            with self.subTest(expr=expr):
                self.assert_reject(program(f"{RESOURCE}\nlet mut f = {expr}",
                                           TICKET + "\nfn take(move v: Ticket) {}"),
                                   "E0960", "let mut f", "move ||")

    def test_shared_and_exclusive_liveness(self):
        for body, at in [
            ("let f = || x\nx = 9\nf()", "x = 9"),
            ("let f = || x\nlet alias = f\nx = 9\nalias()", "x = 9"),
            ("let mut f = mut || { x += 1 }\nlet y = x\nf()", "let y"),
            ("let mut f = mut || { x += 1 }\nx = 9\nf()", "x = 9"),
            ("let mut f = mut || { x += 1 }\nlet mut g = mut || { x += 2 }\nf()\ng()", "let mut g"),
            ("let f = || x\nlet g = || f()\nx = 9\ng()", "x = 9"),
            ("let f = || x\nwhile x > 0 { f(); x -= 1 }", "x -="),
            ("let mut f: fn() -> i64 = || 0\nif x > 0 { f = || x }\nx = 9\nf()", "x = 9"),
        ]:
            with self.subTest(body=body):
                self.assert_reject(program(f"{X}\n{body}"), "E0944", at)
        self.assert_accept(program(f"{X}\nlet f = || x\nassert_eq(f(), x)\nx = 9"))
        self.assert_accept(program(f"{X}\nlet mut f: fn() -> i64 = || x\nf = || 1\nx = 9\nf()"))
        self.assert_reject(program(f"{RESOURCE}\nlet f = || t.id\nt.drop()\nf()", TICKET),
                           "E0944", "t.drop()")

    def test_projected_loans(self):
        for write in ("state.config = 9", "state = State { config: 4, metrics: 1 }"):
            with self.subTest(write=write):
                self.assert_reject(program(f"{INIT}\nlet f = || state.config\n{write}\nf()", STATE),
                                   "E0944", write, "state.config")
        self.assert_accept(program(f"{INIT}\nlet f = || state.config\nstate.metrics = 9\nf()", STATE))
        header = STATE + "\nstruct App { state: State }"
        start = f"{INIT}\nlet mut app = App {{ state: state }}\nlet f = || app.state.config"
        self.assert_accept(program(start + "\napp.state.metrics = 9\nf()", header))
        self.assert_reject(program(start + "\napp.state = state\nf()", header),
                           "E0944", "app.state =")
        self.assert_accept(program(f"""{INIT}
let mut f = mut || {{ state.metrics += 1 }}
let other = state.config
state.config = other
f()""", STATE))

    def test_index_proofs(self):
        start = "let mut a: [4]i64 = [0; 4]\nlet f = || a[0]\n"
        self.assert_accept(program(start + "a[1] = 1\nf()"))
        self.assert_reject(program(start + "a[0] = 1\nf()"), "E0944", "a[0] =")
        self.assert_reject("""fn probe(i: i64, j: i64) {
    let mut a: [4]i64 = [0; 4]
    let f = || a[i]
    a[j] = 1
    f()
}
fn main() { probe(0, 1) }""", "E0944", "a[j]", "split the fields")

    def test_callback_argument_projections(self):
        header = STATE + "\nfn inspect(mut n: i64, cb: fn() -> i64) { n += cb() }"
        start = f"{INIT}\nlet f = || state.config\n"
        self.assert_accept(program(start + "inspect(mut state.metrics, f)", header))
        self.assert_reject(program(start + "inspect(mut state.config, f)", header),
                           "E0944", "inspect(mut state.config")
        self.assert_accept(program(f"{INIT}\nlet f = move || state.config\ninspect(mut state.config, f)", header))
        self.assert_reject(program(f"""{INIT}
let key = field(State.metrics)
let read = || key.get(state)
state.metrics = 1
read()""", STATE), "E0944", "state.metrics =")
        self.assert_reject(program(f"""{INIT}
let key = field(State.metrics)
let mut cb = mut |v: i64| {{ state.metrics += v }}
key.read(state, cb)""", STATE), "E0944", "key.read")

    def test_copy_snapshot_size_independence(self):
        for length in (1, 4096):
            index = length // 2
            with self.subTest(length=length):
                src = program(f"""let mut a: [{length}]i64 = [7; {length}]
let f = move || a[{index}]
a[{index}] = 9
assert_eq(f(), 7)
assert_eq(f(), 7)
assert_eq(a[{index}], 9)
println("snapshot")""")
                self.assert_run(src, ["snapshot"])
                self.assert_reject(src.replace("move ||", "||"), "E0944", f"a[{index}] =")

    def test_write_through_and_owned_state(self):
        for mode, binding, after in (("mut", "let mut", 9), ("move mut", "let", 7)):
            with self.subTest(mode=mode):
                self.assert_run(program(f"""{binding} x: i64 = 7
let mut f = {mode} || -> i64 {{
    increment(mut x)
    return x
}}
assert_eq(f(), 8)
assert_eq(f(), 9)
assert_eq(x, {after})
println("ok")""", INCREMENT), ["ok"])

    def test_mixed_capture_storage(self):
        self.assert_run(program(f"""{INIT}
let config: i64 = 2
let mut metrics: i64 = 0
let mut bump = mut || {{
    state.metrics += state.config
    metrics += config
}}
bump()
assert_eq(state.config, 3)
assert_eq(config, 2)
bump()
assert_eq(state.metrics, 6)
assert_eq(metrics, 4)
println("mixed")""", STATE), ["mixed"])

    def test_unique_ownership(self):
        self.assert_reject(program(f"{RESOURCE}\nlet f = move || t.id\nt.drop()", TICKET),
                           "E0208", "t.drop()")
        self.assert_reject(program("let v = Vec[i64].new()\nlet f = move || v.len()\nv.drop()",
                                   "import std.collections.{Vec}"), "E0208", "v.drop()")
        self.assert_run(program(f"""{RESOURCE}
let read = move |flag: bool| -> i64 {{ if flag {{ return t.id }}; return 0 }}
assert_eq(read(true), 71)
assert_eq(read(false), 0)
let other = Ticket {{ id: 1 }}
let mut bump = move mut || -> i64 {{ other.id += 1; return other.id }}
assert_eq(bump(), 2)
assert_eq(bump(), 3)
let last = Ticket {{ id: 9 }}
let once = move mut || {{ last.id += 1; last.drop() }}
once()""", TICKET), ["drop 10", "drop 3", "drop 71"])

    def test_nested_permissions_and_storage(self):
        self.assert_reject(program(f"""{X}
let f = || {{
    let mut g = mut || {{ x += 1 }}
    g()
}}"""), "E0961", "let mut g")
        self.assert_run(program(f"""{X}
let f = || {{
    let mut g = move mut || -> i64 {{ x += 1; return x }}
    return g()
}}
assert_eq(f(), 8)
assert_eq(f(), 8)
let mut outer = mut || {{
    let mut inner = mut || {{ x += 1 }}
    inner()
}}
outer()
outer()
assert_eq(x, 9)
println("nested")"""), ["nested"])

    def test_once_flow(self):
        for init, calls in [
            ("move || { let inner = move || t.drop(); inner() }", "f()\nf()"),
            ("move |b: bool| { if b { t.drop() } }", "f(false)\nf(true)"),
        ]:
            with self.subTest(init=init):
                source = program(f"{RESOURCE}\nlet f = {init}\n{calls} // again", TICKET)
                self.assert_reject(source, "E0941", "// again")
        self.assert_reject(program(f"{RESOURCE}\nlet f = move || t.drop()\nfor i in 0..2 {{ f() }}",
                                   TICKET), "E0941", "for i")

    def test_generic_snapshot(self):
        generic = """pub fn snapshot_value[T: Copy](move x: T) -> T {
    let f = move || x
    let y = x
    return f()
}"""
        body = 'assert_eq(snapshot_value(7), 7)\nprintln("generic")'
        self.assert_run(program(body, generic), ["generic"])
        self.assert_run(program(body, "package main\nimport snapshot.{snapshot_value}"),
                        ["generic"], "package snapshot\n" + generic)
        self.assert_reject("""fn bad[T](move x: T) {
    let f = move || x
    let y = x
}
fn main() {}""", "E0208", "let y")

    def test_escape(self):
        make = "fn make(x: i64) -> fn() -> i64 { return || x }"
        self.assert_reject(program("", make), "E0713", "return ||")
        self.assert_run(program('assert_eq(make(7)(), 7)\nprintln("owned")',
                                make.replace("||", "move ||")), ["owned"])
        self.assert_reject(program("", TICKET + f"""
fn make() -> fn() -> i64 {{
    {RESOURCE}
    return || t.id
}}"""), "E0713", "return ||", "non-Copy")
        view = """fn make() -> fn() -> i64 {
    let a: [2]i64 = [1; 2]
    let view = a.as_slice()
    return move || view[0]
}"""
        self.assert_reject(program("", view), "E0712", "return move")
        self.assert_reject(program("", view.replace("return move || view[0]",
            "let inner = move || view[0]\n    return move || inner()")), "E0712", "return move")

    def test_retained_callback(self):
        header = "struct Holder { cb: fn() -> i64 }\nfn make(x: i64) -> Holder { return Holder { cb: || x } }"
        self.assert_reject(program("", header), "E0713", "return Holder")
        self.assert_accept(program("", header.replace("|| x", "move || x")))
        self.assert_accept(program("", header.replace("|| x", "|| 1")))

        retain = """struct Holder { cb: fn() -> i64 }
fn retain(cb: fn() -> i64) -> Holder { return Holder { cb: cb } }"""
        self.assert_reject(program(f"{X}\nlet box = retain(|| x)", retain), "E0713", "let box")
        self.assert_accept(program(f"{X}\nlet box = retain(move || x)", retain))

    def test_aggregate_holders(self):
        header = "struct Holder { cb: fn() -> i64 }"
        self.assert_reject(program(f"""{X}
let mut h = Holder {{ cb: || 0 }}
h.cb = || x
x = 8
(h.cb)()""", header), "E0944", "x = 8")
        self.assert_reject(program(f"""{X}
let (f, y) = (|| x, 1)
x = 8
f()"""), "E0944", "x = 8")

    def test_snapshot_does_not_clone(self):
        self.assert_run(program("""let x = Tracked { n: 7 }
let read = move || x.n
assert_eq(read(), 7)
assert_eq(x.n, 7)
println("snapshot")""", """struct Tracked { n: i64 }
impl Clone for Tracked {
    fn clone(self) -> Tracked { println("clone"); return Tracked { n: self.n } }
}"""), ["snapshot"])

    def test_first_call_of_owned_exclusive_capture(self):
        self.assert_accept(program("""let mut n: i64 = 0
let bump = move mut || { n += 1 }
let mut outer = move mut || { bump() }
outer()"""))

    def test_moved_aggregate_keeps_callback_loan(self):
        self.assert_reject(program(f"""{X}
let h = Holder {{ cb: || x }}
let outer = move || (h.cb)()
x = 8
outer()""", "struct Holder { cb: fn() -> i64 }"), "E0944", "x = 8")

    def test_invocation_local_cannot_escape_through_capture(self):
        body = """let mut saved: fn() -> i64 = || 0
let mut install = mut || {
    let n: i64 = 7
    saved = || n
}
install()
saved()"""
        self.assert_reject(program(body), "E0713", "saved = || n", "store")
        self.assert_accept(program(body.replace("|| n", "move || n")))

    def test_indirect_callback_transfer(self):
        header = """struct Holder { cb: fn() -> i64 }
fn retain(cb: fn() -> i64) -> Holder { return Holder { cb: cb } }"""
        body = f"{X}\nlet save: fn(fn() -> i64) -> Holder = retain\nlet h = save(|| x)"
        self.assert_reject(program(body, header), "E0713", "save(||", "transfer")
        self.assert_accept(program(body.replace("|| x", "move || x"), header))

    def test_retained_aggregate_transfer(self):
        header = """struct Holder { cb: fn() -> i64 }
fn forward(h: Holder) -> Holder { return h }"""
        body = f"{X}\nlet h = Holder {{ cb: || x }}\nlet result = forward(h)"
        self.assert_reject(program(body, header), "E0713", "let result", "transfer")
        self.assert_accept(program(body.replace("|| x", "move || x"), header))

    def test_loop_exit_invalidates_captured_locals(self):
        for edge in ("break", "continue"):
            with self.subTest(edge=edge):
                body = f"""let mut f: fn() -> i64 = || 0
for i in 0..2 {{
    let n: i64 = i
    f = || n
    if i == 0 {{ {edge} }}
    f = || 0
}}
f()"""
                self.assert_reject(program(body), "E0944", edge)
                self.assert_accept(program(body.replace("|| n", "move || n")))

    def test_owned_slot_replacement_drops_after_rhs(self):
        self.assert_run(program(f"""let mut t = Ticket {{ id: 71 }}
let mut replace = move mut || {{
    t = next_ticket(t.id)
}}
replace()
replace()""", TICKET + """
fn next_ticket(n: i64) -> Ticket {
    println(f"next {n}")
    return Ticket { id: n + 1 }
}"""), ["next 71", "drop 71", "next 72", "drop 72", "drop 73"])

    def test_return_reaching_callback_definitions(self):
        def make(update):
            return program("", f"""fn make(x: i64) -> fn() -> i64 {{
    let mut f: fn() -> i64 = || x
    {update}
    return f
}}""")

        self.assert_accept(make("f = || 1"))
        self.assert_accept(make("if x > 0 { f = || 1 } else { f = || 2 }"))
        for update in ("if x > 0 { f = || 1 }", "f = f",
                       "while x > 0 { f = || 1; break }"):
            with self.subTest(update=update):
                self.assert_reject(make(update), "E0713", "return f")
        self.assert_reject(make("let saved = move || f()\n    f = || 1").replace(
            "return f", "return saved"), "E0713", "return saved")

    def test_immediate_callback_returning_callable_snapshot(self):
        header = """struct Batch { records: []i64, dropped: i64 }
struct Snapshot { cb: fn() -> i64 }
struct Lock { value: i64 }
impl Lock {
    @effects_of(f)
    fn with_lock[R](self, f: fn(mut i64) -> R) -> R {
        let mut state = self.value
        return f(mut state)
    }
}
fn snapshot(lock: Lock, batch: Batch) -> Snapshot {
    return lock.with_lock(|mut s| -> Snapshot {
        s = batch.dropped
        return Snapshot { cb: || 1 }
    })
}"""
        self.assert_accept(program("", header))
        self.assert_accept(program("", header.replace("batch.dropped", "batch.records[0]")))

    def test_escape_checks_projected_fields(self):
        header = """struct Batch { records: []i64, dropped: i64 }
fn snapshot(batch: Batch) -> fn() -> i64 {
    return move || batch.dropped
}"""
        self.assert_accept(program("", header))
        self.assert_reject(program("", header.replace("batch.dropped",
            "batch.dropped + batch.records[0]")), "E0712", "return move")
        self.assert_reject(program("", header.replace("move ||", "||")), "E0713", "return ||")

    def test_generic_borrowed_consumption(self):
        header = """struct Record[K, V] { key: K, value: V }
fn take[T](move item: T) {}
fn store[K, V](record: Record[K, V]) {
    let f = || take(record)
    f()
}"""
        self.assert_accept(program("store(Record[i64, i64] { key: 1, value: 2 })", header))
        self.assert_reject(program("", header.replace("take(record)", "take(move record)")),
                           "E0960", "let f")
        self.assert_reject(program('store(Record[i64, String] { key: 1, value: "x" })', header),
                           "E0960", "let f")

    def test_concrete_non_copy_borrowed_consumption(self):
        header = """struct Record { text: String }
fn take(move item: Record) {}"""
        self.assert_reject(program('let r = Record { text: "line" }\nlet f = || take(r)', header),
                           "E0960", "let f")

    def test_implicit_string_argument_and_explicit_move(self):
        header = "fn take(move text: String) {}"
        body = 'let text = "line"\nlet f = || take(text)'
        self.assert_accept(program(body, header))
        self.assert_reject(program(body.replace("take(text)", "take(move text)"), header),
                           "E0960", "let f")

    def test_borrowed_capture_in_dispatch_payload(self):
        header = """struct Scope { cache: String }
fn dispatch(scope: Option[Scope], plan: i64) -> i64 { return plan }"""
        body = """let frontend = Scope { cache: "" }
let compile = |plan: i64| { return dispatch(Some(frontend), plan) }
let _ = compile(1)
let _ = compile(2)
let _ = frontend.cache"""
        self.assert_accept(program(body, header))
        self.assert_reject(program(body.replace("Some(frontend)", "Some(move frontend)"), header),
                           "E0960", "let compile")

    def test_borrowed_capture_value_uses(self):
        header = """struct Services { compiler: String }
fn inspect(services: Services, snapshot: String, workspace: Option[Services]) {
    let f = || -> Result[String, String] {
        let mut request = services
        request.compiler = snapshot
        let member = if snapshot == "" { workspace } else { None }
        return Ok(snapshot)
    }
    let _ = f()
}"""
        self.assert_accept(program("", header))

    def test_generic_capture_value_and_move_parameter(self):
        header = """struct Record { text: String }
fn take[T](move item: T) {}
fn store[T](item: T) {
    let f = || Some(item)
    let _ = f()
}"""
        body = 'store(Record { text: "x" })'
        self.assert_accept(program(body, header))
        self.assert_reject(program("store(Ticket { id: 1 })", TICKET + "\n" + header),
                           "E0960", "let f")
        move_header = header.replace("Some(item)", "take(item)")
        self.assert_accept(program('store("x")', move_header))
        self.assert_reject(program(body, move_header), "E0960", "let f")
