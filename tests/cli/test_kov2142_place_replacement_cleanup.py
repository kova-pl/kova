"""KOV-2142 assignment reservations and observable cleanup order."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
HEADER = """
@unique
struct Tracked { id: i64 }
impl Drop for Tracked {
    fn drop(move self) { println(f"drop {self.id}") }
}
struct Inner { value: Tracked }
struct Outer { inner: Inner, sibling: Tracked }
struct Pair { first: Tracked, second: Tracked }
fn replacement(id: i64) -> Tracked {
    println(f"rhs {id}")
    return Tracked { id: id }
}
fn transform(move x: Tracked) -> Tracked {
    println(f"transform {x.id}")
    return move x
}
impl Tracked {
    fn step(move self) -> Tracked { return transform(move self) }
}
fn twice(move x: Tracked, move y: Tracked) -> Tracked { consume(move y); return move x }
fn reject(move x: Tracked) -> Result[Tracked, i64] {
    println(f"reject {x.id}")
    return Err(1)
}
fn inspect(x: Tracked) -> Tracked { return replacement(x.id + 1) }
fn consume(move x: Tracked) { println(f"consume {x.id}") }
fn from_pair(move p: Pair) -> Tracked { return replacement(p.first.id) }
fn mutate(mut p: Pair) -> Tracked { p.second.id = 4; return replacement(3) }
fn index() -> i64 { println("index"); return 0 }
fn change(mut a: [1]i64) -> i64 { a[0] = 5; return 0 }
"""
X = "let mut x = Tracked { id: 1 }\n"
PAIR = "let mut p = Pair { first: Tracked { id: 1 }, second: Tracked { id: 9 } }\n"


def main(body):
    return HEADER + "\nfn main() -> i64 {\n" + body + "\nreturn 0\n}\n"


OUTER = """let mut outer = Outer {
    inner: Inner { value: Tracked { id: 1 } }, sibling: Tracked { id: 9 }
}
"""
ARRAY = "let mut a = [Tracked { id: 1 }]\n"
PARENT = "let mut parent = Parent { value: Tracked { id: 1 } }\n"
NARROW = "let mut a = [1, 2]\nlet mut s = a.as_slice()\ns = s[1..]\n"
HOLDERS = """
struct Counter { n: i64 }
struct Counters { value: Counter }
fn advance(mut c: Counter) -> Counter { c.n += 1; return c }
impl Counter {
    fn bump(mut self) -> Counter { self.n += 1; return self }
}
struct Buffer { items: [1]i64 }
impl Buffer {
    fn as_mut_slice(mut self) -> []mut i64 { return self.items.as_mut_slice() }
}
struct Node { children: []mut Entry }
struct Entry { value: Node, next: []mut Entry }
fn lookup(items: []mut Entry) -> []mut Entry { return items }
struct Holder { data: [1]i64, view: []i64 }
struct Holders { a: Holder, b: Holder }
"""
TWO_HOLDERS = """let mut outer = Holders {
    a: Holder { data: [1], view: [] }, b: Holder { data: [3], view: [] }
}
"""
HELPERS = """
struct Tree { pair: Pair, sibling: Tracked }
@unique
struct Parent { value: Tracked }
impl Drop for Parent {
    fn drop(move self) {
        println(f"parent drop {self.value.id}")
    }
}
fn make_parent() -> Parent {
    println("rhs parent 2")
    return Parent { value: Tracked { id: 2 } }
}
fn make_pair() -> Pair {
    println("rhs pair")
    return Pair { first: Tracked { id: 2 }, second: Tracked { id: 3 } }
}
fn swap_slot(mut slot: Inner, move next: Tracked) -> Tracked {
    let address = unsafe { builtin.stack_addr(slot.value) }
    let previous = unsafe { *address }
    unsafe { *address = move next }
    return move previous
}
fn slice_replace(view: []mut Outer) {
    view[index()].inner.value = replacement(2)
}
"""

# Each case gets a fresh function scope. Its exit marker follows final drops.
CASES = {
    "nested": (OUTER + """
        outer.inner.value = replacement(2)
        println(f"new {outer.inner.value.id}")
    """, "rhs 2|drop 1|new 2|drop 9|drop 2"),
    "repeat": (OUTER + """
        outer.inner.value = replacement(2)
        outer.inner.value = replacement(3)
        println(f"new {outer.inner.value.id}")
    """, "rhs 2|drop 1|rhs 3|drop 2|new 3|drop 9|drop 3"),
    "subtree": ("""
        let mut t = Tree {
            pair: Pair { first: Tracked { id: 1 }, second: Tracked { id: 4 } },
            sibling: Tracked { id: 9 }
        }
        t.pair = make_pair()
    """, "rhs pair|drop 4|drop 1|drop 9|drop 3|drop 2"),
    "element": (ARRAY + """
        a[index()] = replacement(2)
        println(f"new {a[0].id}")
    """, "index|rhs 2|drop 1|new 2|drop 2"),
    "slice": (OUTER + """
        let mut a = [move outer]
        slice_replace(a.as_mut_slice())
        println(f"new {a[0].inner.value.id}")
    """, "index|rhs 2|drop 1|new 2|drop 9|drop 2"),
    "raw_swap": ("""
        let mut slot = Inner { value: Tracked { id: 1 } }
        let previous = swap_slot(mut slot, replacement(2))
        println(f"old {previous.id} new {slot.value.id}")
    """, "rhs 2|old 1 new 2|drop 1|drop 2"),
    "slot_init": ("""
        let mut slot: Option[Tracked] = None
        slot = Some(Tracked { id: 7 })
        let Some(move owner) = move slot else { assert(false); return }
        println(f"live {owner.id}")
    """, "live 7|drop 7"),
    "pointer": (ARRAY + """
        unsafe {
            let p = a.as_mut_slice().as_mut_ptr();
            *p = replacement(2)
        }
        println(f"new {a[0].id}")
    """, "rhs 2|drop 1|new 2|drop 2"),
    "copy_read": ("""
        let mut w = Inner { value: Tracked { id: 1 } }
        w.value = replacement(w.value.id + 1)
        println(f"new {w.value.id}")
    """, "rhs 2|drop 1|new 2|drop 2"),
    "borrow": (X + "x = inspect(x)", "rhs 2|drop 1|drop 2"),
    "local_transform": (X + 'x = transform(move x)\nprintln(f"new {x.id}")',
                        "transform 1|new 1|drop 1"),
    "field_transform": (PAIR + 'p.first = transform(move p.first)\nprintln(f"new {p.first.id}")',
                        "transform 1|new 1|drop 9|drop 1"),
    "builder": (X + 'x = x.step().step()\nprintln(f"new {x.id}")',
                "transform 1|transform 1|new 1|drop 1"),
    "transfer": (PAIR + "p.first = move p.second", "drop 1|drop 9"),
    "reinit": (X + "consume(move x)\nx = replacement(2)", "consume 1|drop 1|rhs 2|drop 2"),
    "field_reinit": (PAIR + "consume(move p.first)\np.first = replacement(2)",
                     "consume 1|drop 1|rhs 2|drop 9|drop 2"),
    "view": ("""
        let mut a = [1]
        let v = a.as_slice()
        println(f"old {v[0]}")
        a = [2]
        let fresh = a.as_slice()
        println(f"new {fresh[0]}")
    """, "old 1|new 2"),
    "whole": (PARENT + """
        parent = make_parent()
        println(f"new parent {parent.value.id}")
    """, "rhs parent 2|parent drop 1|drop 1|new parent 2|parent drop 2|drop 2"),
    "child": (PARENT + """
        parent.value = replacement(2)
        println(f"new {parent.value.id}")
    """, "rhs 2|drop 1|new 2|parent drop 2|drop 2"),
}


HELPERS += """
fn fail_value() -> Result[Tracked, i64] {
    println("fail")
    return Err(1)
}
fn fail_index() -> Result[i64, i64] {
    println("index fail")
    return Err(1)
}
fn reject_local() -> Result[i64, i64] {
    let mut x = Tracked { id: 1 }
    x = reject(move x)?
    return Ok(0)
}
fn reject_field() -> Result[i64, i64] {
    let mut p = Pair { first: Tracked { id: 1 }, second: Tracked { id: 9 } }
    p.first = reject(move p.first)?
    return Ok(0)
}
fn still(id: i64) { println(f"still {id}") }
fn propagate() -> Result[i64, i64] {
    let mut x = Tracked { id: 1 }
    errdefer still(x.id)
    x = fail_value()?
    return Ok(0)
}
fn index_error() -> Result[i64, i64] {
    let mut a = [Tracked { id: 1 }]
    errdefer still(a[0].id)
    a[fail_index()?] = replacement(2)
    return Ok(0)
}
fn independent() -> Result[i64, i64] {
    let mut x = Tracked { id: 1 }
    let other = Tracked { id: 9 }
    errdefer still(x.id)
    x = {
        consume(move other)
        fail_value()?
    }
    return Ok(0)
}
fn partial() -> Result[i64, i64] {
    let mut p = Pair { first: Tracked { id: 1 }, second: Tracked { id: 9 } }
    errdefer still(p.first.id)
    p = Pair { first: replacement(2), second: fail_value()? }
    return Ok(0)
}
fn handled(mut x: Tracked) {
    x = fail_value() catch { println(f"unchanged {x.id}"); return }
}
"""

CASES.update({
    "scalar": ("""
        let mut a = [1]
        a[index()] = { println("rhs"); 42 }
        println(f"stored {a[0]}")
        a[index()] += 1
        println(f"updated {a[0]}")
    """, "index|rhs|stored 42|index|updated 43"),
    "reject_local": ('let _ = reject_local() catch { println("caught"); 0 }',
                     "reject 1|drop 1|caught"),
    "reject_field": ('let _ = reject_field() catch { println("caught"); 0 }',
                     "reject 1|drop 1|drop 9|caught"),
    "propagate": ('let _ = propagate() catch { println("caught"); 0 }',
                  "fail|still 1|drop 1|caught"),
    "early": (ARRAY + """
        a[index()] = fail_value() catch {
            println(f"unchanged {a[0].id}")
            return
        }
    """, "index|fail|unchanged 1|drop 1"),
    "recover": (X + """
        x = fail_value() catch { println(f"recover {x.id}"); replacement(2) }
        println(f"new {x.id}")
    """, "fail|recover 1|rhs 2|drop 1|new 2|drop 2"),
    "index_error": ('let _ = index_error() catch { println("caught"); 0 }',
                    "index fail|still 1|drop 1|caught"),
    "index_recover": (ARRAY + 'a[fail_index() catch { println("fallback"); 0 }] = replacement(2)',
                      "index fail|fallback|rhs 2|drop 1|drop 2"),
    "independent": ('let _ = independent() catch { println("caught"); 0 }',
                    "consume 9|drop 9|fail|still 1|drop 1|caught"),
    "partial": ('let _ = partial() catch { println("caught"); 0 }',
                "rhs 2|fail|drop 2|still 1|drop 9|drop 1|caught"),
    "retry": (X + "handled(mut x)\nx = replacement(2)", "fail|unchanged 1|rhs 2|drop 1|drop 2"),
})


def runtime_suite():
    functions, calls, expected = [], [], []
    for name, (body, trace) in CASES.items():
        functions.append(f"fn case_{name}() {{\n{body}\n}}")
        calls.append(f'println("begin {name}")\ncase_{name}()\nprintln("end {name}")')
        expected.extend([f"begin {name}", *trace.split("|"), f"end {name}"])
    return HELPERS + "\n".join(functions) + main("\n".join(calls)), expected


class Replacement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.source = self.tmp / "replace.kova"
        self.env = dict(os.environ, KOVA_NO_CACHE="1", KEEL_NO_CACHE="1")
        for prefix in ("KOVA", "KEEL"):
            self.env[prefix + "_SOURCE_ROOT"] = str(ROOT)
            self.env[prefix + "_STD_DIR"] = str(ROOT / "std")

    def invoke(self, *args, success=True):
        result = subprocess.run(args, env=self.env, cwd=ROOT, timeout=240,
                                capture_output=True, text=True)
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_valid_replacements(self):
        cases = [
            "let mut a = [1]\na.as_mut_slice()[0] = 42",
            "let mut c = Counter { n: 0 }\nc = advance(c)",
            """let mut c = Counter { n: 0 }
            c = match c.n {
                0 => c.bump(),
                1 => c.bump(),
                _ => c.bump(),
            }""",
            "let mut cs = Counters { value: Counter { n: 0 } }\ncs.value = cs.value.bump()",
            """let mut a = [Counter { n: 0 }]
            unsafe {
                let slot = a.as_mut_slice().as_mut_ptr()
                *slot = advance(*slot)
            }""",
            "let mut b = Buffer { items: [0] }\nb.as_mut_slice()[0] = 42",
            NARROW + 'println(f"{s[0]}")',
            'let mut a = [1, 2]\nlet mut s = a.as_mut_slice()\ns = s[1..]\ns[0] = 42',
            """let mut node = Node { children: [] }
            let entry = lookup(node.children)
            if entry.len() > 0 { node = entry[0].value }""",
            """let mut node = Node { children: [] }
            let mut entry = node.children
            if entry.len() > 0 { entry = entry[0].next }
            if entry.len() > 0 { node = entry[0].value }""",
            TWO_HOLDERS + "outer.a = Holder { data: [2], view: outer.b.data.as_slice() }",
        ]
        for body in cases:
            self.source.write_text(HOLDERS + main(body))
            for opt in ("--opt=0", "--opt=2"):
                with self.subTest(body=body, opt=opt):
                    self.invoke(KOVA, "check", self.source, opt)

    def test_cli_slot_updates(self):
        source = """
@derive(Copy)
struct Slot { count: i64 }
impl Slot {
    fn record(mut self, n: i64) -> Slot { self.count += n; return self }
}
struct Table { data: []mut Slot }
fn merge(n: i64, table: Table) -> Result[Table, i64] { return Ok(table) }
fn update(mut table: Table, index: i64) -> Result[Table, i64] {
    let mut slot = table.data[index]
    table.data[index] = slot.record(1)
    let mut updated = table
    updated = merge(index, updated)?
    return Ok(updated)
}
fn main() -> i64 { return 0 }
"""
        for opt in ("--opt=0", "--opt=2"):
            with self.subTest(opt=opt):
                self.source.write_text(source)
                self.invoke(KOVA, "check", self.source, opt)
                # A nested call may not mutate the reserved destination.
                self.source.write_text(source.replace("slot.record(1)", "table.data[index].record(1).record(2)"))
                result = self.invoke(KOVA, "check", self.source, opt, success=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("E0944", result.stderr + result.stdout)

    def test_conflicts(self):
        cases = [
            ('let mut s = "old"\nlet v = s.as_bytes()\ns = "new"\nprintln(f"{v[0]}")', "E0712"),
            ('let mut s = "old"\nlet mut v: []u8 = []\n{ v = s.as_bytes() }\ns = "new"\nprintln(f"{v[0]}")', "E0712"),
            ("let mut a = [1]\nlet v = a.as_mut_slice()\na[0] = { v[0] = 3; 4 }", "E0944"),
            (X + PARENT + "x = move parent.value", "E0713"),
            ('let mut a = Holder { data: [1], view: [] }\na = Holder { data: [2], view: a.data.as_slice() }', "E0712"),
            (NARROW + 'a = [3, 4]\nprintln(f"{s[0]}")', "E0712"),
            (TWO_HOLDERS + "outer.a = Holder { data: [2], view: outer.a.data.as_slice() }", "E0712"),
            ("let mut c = Counter { n: 0 }\nc = advance(mut c)", "E0944"),
            ("let mut c = Counter { n: 0 }\nc = match c.n { 0 => advance(mut c), _ => c }", "E0944"),
            ("let mut c = Counter { n: 0 }\nc = match c.bump().n { 0 => c, _ => c }", "E0944"),
            (X + "x = twice(move x, move x)", "E0208"),
            (PAIR + "p.first = twice(move p.first, move p.first)", "E0208"),
            (PAIR + "p.first = from_pair(move p)", "E0944"),
            (PAIR + "p.first = mutate(mut p)", "E0944"),
            (X + "let mut cb = mut || { x = replacement(2); return replacement(3) }\nx = cb()", "E0944"),
            (X + "x = { x = replacement(2); replacement(3) }", "E0944"),
            ("let mut a = [1]\na.as_mut_slice()[change(mut a)] = 2", "E0944"),
            ("let mut a = [1]\na.as_mut_slice()[0] = change(mut a)", "E0944"),
            ("let mut a = [1]\na[change(mut a)] = 2", "E0944"),
            ("let mut a = [Tracked { id: 1 }]\nlet y = move a[0]", "E0713"),
            ("let mut a = [Tracked { id: 1 }]\na[0] = move a[0]", "E0713"),
            (X + "let y = Tracked { id: 9 }\nx = transform(move y)\nconsume(move y)", "E0208"),
            (PAIR + "let y = move p\np.first = replacement(2)", "E0208"),
            ("let x = Tracked { id: 1 }\nx.id = 2", "E0203"),
        ]
        for body, code in cases:
            self.source.write_text(HELPERS + HOLDERS + main(body))
            for opt in ("--opt=0", "--opt=2"):
                with self.subTest(body=body, opt=opt):
                    result = self.invoke(KOVA, "check", self.source, opt, success=False)
                    output = result.stderr + result.stdout
                    self.assertNotEqual(result.returncode, 0, output)
                    codes = set(re.findall(r"E\d{4}", output))
                    self.assertIn(code, codes, output)
                    if code == "E0713":
                        self.assertEqual(codes, {code}, output)
                    if code == "E0944":
                        self.assertIn("separate statement", output)

    def test_runtime(self):
        source, expected = runtime_suite()
        exe = self.tmp / "trace"
        self.source.write_text("fn main() -> i64 { return 0 }")
        modes = [("--backend=llvm", "--verify-llvm"), ()]
        direct_mode = ("--backend=direct" if os.name == "nt" else "--backend=direct-strict",)
        direct_opts = []
        for opt in ("--opt=0", "--opt=2"):
            direct = self.invoke(KOVA, "build", self.source, *direct_mode, opt, "-o", exe, success=False)
            if direct.returncode == 0:
                self.invoke(exe)
                direct_opts.append(opt)
            else:
                self.assertRegex(direct.stderr + direct.stdout, r"(?i)unsupported|unavailable|not supported|requires|only available|pending")
        self.source.write_text(source)
        for mode in [*modes, direct_mode]:
            for opt in (direct_opts if mode == direct_mode else ("--opt=0", "--opt=2")):
                with self.subTest(mode=mode, opt=opt):
                    self.invoke(KOVA, "build", self.source, *mode, opt, "-o", exe)
                    result = self.invoke(exe)
                    self.assertEqual(result.stdout.splitlines(), expected)

    def test_memory_sanitizer(self):
        self.source.write_text(main(ARRAY + "a[index()] = replacement(2)"))
        result = self.invoke(KOVA, "run", self.source, "--backend=llvm", "--sanitize=mem", "--verify-llvm")
        self.assertEqual(result.stdout.splitlines(), ["index", "rhs 2", "drop 1", "drop 2"])

    def test_panics(self):
        helpers = """
        fn bad_index() -> i64 { assert_msg(false, "index panic"); return 0 }
        fn bad_rhs() -> Tracked { println("rhs entered"); assert_msg(false, "rhs panic"); return replacement(3) }
        """
        for dest, rhs, marker in [("bad_index()", "replacement(2)", "index panic"),
                                  ("index()", "bad_rhs()", "rhs panic")]:
            with self.subTest(marker=marker):
                self.source.write_text(helpers + main(ARRAY + f'a[{dest}] = {rhs}\nprintln("committed")'))
                exe = self.tmp / "trap"
                self.invoke(KOVA, "build", self.source, "--backend=llvm", "--verify-llvm", "-o", exe)
                result = self.invoke(exe, success=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(marker, result.stderr + result.stdout)
                self.assertNotIn("committed", result.stdout)
                self.assertNotIn("rhs 2", result.stdout)
                if dest == "index()":
                    self.assertEqual(result.stdout.splitlines()[:2], ["index", "rhs entered"])
                self.assertEqual(result.stdout.splitlines().count("index"), int(dest == "index()"))

    def test_pir(self):
        self.source.write_text(HEADER + """
        fn fail_value() -> Result[Tracked, i64] { return Err(1) }
        pub fn probe_replacement() -> i64 {
            let mut a = [Tracked { id: 1 }]
            a[index()] = replacement(2)
            let mut w = Inner { value: Tracked { id: 1 } }
            w.value.id = w.value.id + 1
            w.value = fail_value() catch { return 0 }
            return 0
        }
        """)
        blob = self.tmp / "replace.cbpir"
        self.invoke(KOVA, "check", self.source, "--emit-cbpir", blob)
        path = self.tmp / "replace.hex"
        path.write_text(blob.read_bytes().hex())
        self.env["KOV2142_HEX"] = str(path)
        self.invoke(KOVA, "test", "--opt=0",
                    ROOT / "tests/object_storage/kov2142_place_replacement_test.kova")

    def test_bounds(self):
        self.source.write_text(main("""
            let mut a = [1]
            a[index() + 2] = { println("unexpected rhs"); 42 }
        """))
        exe = self.tmp / "bounds"
        self.invoke(KOVA, "build", self.source, "--opt=0", "--verify-llvm", "-o", exe)
        result = self.invoke(exe, success=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("unexpected rhs", result.stdout)

    def test_generic_and_read_only(self):
        for source, code in [
            ("fn bad[T](x: T, mut y: (T, T)) { y = (x, x) }", "E0208"),
            ("fn bad(x: ref frozen Tracked) { x.id = 2 }", "E0203"),
            ("fn bad(a: []Tracked) { a[0] = replacement(1) }", "E0203"),
        ]:
            self.source.write_text(HEADER + source)
            for opt in ("--opt=0", "--opt=2"):
                result = self.invoke(KOVA, "check", self.source, opt, success=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(code, result.stderr + result.stdout)

    def test_observations(self):
        self.source.write_text(main(X + """
            x = inspect(x)
            let read = || { return replacement(x.id) }
            x = read()
            let mut y: i64 = 4
            let mut cb = mut || { y += 1; return replacement(y) }
            x = cb()
        """))
        self.invoke(KOVA, "check", self.source)
        self.invoke(KOVA, "check", self.source, "--target=wasm32-unknown-unknown")


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        KOVA = Path(sys.argv.pop(1)).resolve()
    unittest.main()
