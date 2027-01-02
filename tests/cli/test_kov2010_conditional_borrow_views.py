"""Exercise conditional read-only view provenance through the public compiler."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova"))
LIB = """\
pub struct View { pub bytes: []u8 }
pub fn choose(a: View, b: View, flag: bool) -> View {
    let x = a
    let y = b
    if flag { return x }
    return y
}
pub fn select_view(a: View, b: View, flag: bool) -> View {
    return if flag { a } else { b }
}
pub fn rebind(a: View, b: View, flag: bool) -> View {
    let mut result = a
    if flag { result = a } else { result = b }
    return result
}
pub fn tail(a: View, b: View, flag: bool) -> View {
    if flag { a } else { b }
}
pub fn forward(a: View, b: View, flag: bool) -> View {
    return choose(b, a, flag)
}
"""
SETUP = """\
    let mut left: [2]u8 = [1, 2]
    let mut right: [2]u8 = [3, 4]
    let a = View { bytes: left[..] }
    let b = View { bytes: right[..] }
"""
READ = "return v.bytes[0]"


class ConditionalViews(unittest.TestCase):
    def check(self, body, reject=False, *, extra="", remote=False, reason=None, args="flag: bool"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (root / "mod.kova").write_text('Mod { name: "view_test", paths: ["src"] }\n')
            definitions = LIB
            if remote:
                (src / "views").mkdir()
                (src / "views/views.kova").write_text("package views\n" + LIB)
                definitions = "import views.{View, choose, select_view, rebind, tail, forward}\n"
            main = src / "main.kova"
            main.write_text(
                f"package main\n{definitions}\n{extra}\nfn probe({args}) -> u8 {{\n"
                f"{SETUP}{body}\n}}\nfn main() -> i64 {{ return 0 }}\n"
            )
            result = subprocess.run(
                [str(KOVA), "check", str(main)], cwd=root, text=True, capture_output=True,
                timeout=90, env={**os.environ, "KOVA_SOURCE_ROOT": str(ROOT),
                                 "KOVA_STD_DIR": str(ROOT / "std"), "KOVA_NO_CACHE": "1"},
            )
            log = result.stdout + result.stderr
            if reject:
                self.assertGreater(result.returncode, 0, log)
                self.assertIn("E0712", log)
                if reason:
                    self.assertIn(reason, log)
            else:
                self.assertEqual(result.returncode, 0, log)

    def test_selection(self):
        for remote in (False, True):
            for callee in ("choose", "select_view", "rebind", "tail", "forward"):
                for flag in ("true", "false", "flag"):
                    for owner in ("left", "right"):
                        with self.subTest(remote=remote, callee=callee, flag=flag, owner=owner):
                            selected_left = (flag == "true") != (callee == "forward")
                            reject = flag == "flag" or selected_left == (owner == "left")
                            self.check(f"let v = {callee}(a, b, {flag})\n{owner}[0] = 9\n{READ}",
                                       reject, remote=remote)

    def test_live_ranges(self):
        self.check(f"let v = choose(a, b, flag)\n{READ}")
        self.check(f"let v = choose(a, a, flag)\nright[0] = 9\n{READ}")
        self.check(f"let v = choose(a, a, flag)\nif flag {{ left[0] = 9 }}\n{READ}", True)
        self.check("let v = choose(a, b, flag)\nlet x = v.bytes[0]\nleft[0] = 9\nreturn x")
        self.check("let mut v = a\nv = choose(a, b, false)\nleft[0] = 9\nreturn v.bytes[0]")
        for owner in ("left", "right"):
            self.check(f"let x = choose(a, b, flag)\nlet v = x\n{owner}[0] = 9\n{READ}", True)
            self.check(f"let v = Box {{ view: choose(a, b, flag) }}\n{owner}[0] = 9\nreturn v.view.bytes[0]",
                       True, extra="struct Box { view: View }")

    def test_branch_evidence(self):
        self.check("if flag { let v = choose(a, b, flag)\nright[0] = 9\nreturn v.bytes[0] }\nreturn 0")
        before = "let x = choose(a, b, flag)\nlet v = x\n"
        self.check(before + "if flag { right[0] = 9 } else { left[0] = 9 }\n" + READ)
        self.check(before + "if flag { left[0] = 9 }\n" + READ, True)
        self.check(before + "if other { right[0] = 9 }\n" + READ, True, args="flag: bool, other: bool")
        self.check("let mut f = flag\nlet v = choose(a, b, f)\nf = true\nif f { right[0] = 9 }\n" + READ, True)
        self.check("if flag { let _ = a }\nlet v = choose(a, b, flag)\nright[0] = 9\n" + READ, True)

    def test_escape(self):
        for origin in ("p[..]", "local[..]"):
            self.check("return 0", True, extra=f"""
fn bad(a: View, p: [2]u8, flag: bool) -> View {{
    let local: [2]u8 = [3, 4]
    return if flag {{ a }} else {{ View {{ bytes: {origin} }} }}
}}""")

        for result, reject in (("if flag { return v }\nreturn a", False), ("return v", True)):
            self.check("return 0", reject, extra=f"""
fn project(a: View, flag: bool) -> View {{
    let local: [2]u8 = [3, 4]
    let v = choose(a, View {{ bytes: local[..] }}, flag)
    {result}
}}""")

    def test_initializer_exit(self):
        self.check("let v = nested(a, b, flag)\nright[0] = 9\n" + READ, True,
                   extra="""fn nested(a: View, b: View, flag: bool) -> View {
    let unused = if flag { return b } else { a }
    return a
}""")

    def test_unselected_argument_effects(self):
        for body in (
            "return choose(a, if flag { return b } else { a }, true)",
            "let mut v = a\nlet unused = choose(a, if flag { v = b\n a } else { a }, true)\nreturn v",
        ):
            self.check("let v = nested(a, b, true)\nright[0] = 9\n" + READ, True,
                       extra="fn nested(a: View, b: View, flag: bool) -> View {\n" + body + "\n}")

    def test_unselected_argument_assignment_target_exit(self):
        for op in ("=", "+="):
            with self.subTest(op=op):
                self.check("let v = nested(a, b, true)\nright[0] = 9\n" + READ, True,
                           extra=f"""fn nested(a: View, b: View, flag: bool) -> View {{
    let mut arr: [2]u8 = [0, 0]
    return choose(a, {{
        arr[if flag {{ return b }} else {{ 0 }}] {op} 1
        a
    }}, true)
}}""")

    def test_while_and_scalar_try_sources(self):
        extra = """enum Failure { Invalid }
fn inspect_views(a: View, b: View) -> Result[i64, Failure] {
    return Ok(1)
}
fn advance(a: View, b: View) -> Result[View, Failure] {
    let mut i = 0
    while i < 2 {
        let x = a
        i += inspect_views(x, b)?
    }
    return Ok(a)
}"""
        for owner in ("left", "right"):
            with self.subTest(owner=owner):
                self.check(f"""let v = advance(a, b)
{owner}[0] = 9
return match v {{ Ok(x) => x.bytes[0], Err(_) => 0 }}""", owner == "left", extra=extra)

        self.check("""let v = advance(a, b)
right[0] = 9
return match v { Ok(x) => x.bytes[0], Err(_) => 0 }""", True,
                   extra=extra.replace("inspect_views(x, b)", "inspect_views(x, { return Ok(b)\na })"))

    def test_while_carried_return_source(self):
        self.check("let v = rotate(a, b)\nright[0] = 9\n" + READ, True,
                   extra="""fn rotate(a: View, b: View) -> View {
    let mut x = a
    let mut y = a
    let mut i = 0
    while i < 2 {
        y = x
        x = b
        i += 1
    }
    return y
}""")

    def test_try_error_survives_reassignment(self):
        self.check("""let r: Result[View, View] = Err(b)
let v = propagate(a, r, true)
right[0] = 9
return match v { Ok(x) => x.bytes[0], Err(y) => y.bytes[0] }""", True,
                   extra="""fn propagate(a: View, r: Result[View, View], flag: bool) -> Result[View, View] {
    let mut v = r?
    if flag { v = a }
    return Ok(v)
}""")

    def test_condition_and_guard_exits(self):
        guard = "(if flag { return b } else { false })"
        for body in (
            f"if {guard} {{ return a }}\nreturn a",
            f"return match flag {{ true if {guard} => a, _ => a }}",
            f"match flag {{ true if {guard} => {{ return a }}, _ => {{}} }}\nreturn a",
        ):
            with self.subTest(body=body):
                self.check("let v = guarded(a, b, true)\nright[0] = 9\n" + READ, True,
                           extra="fn guarded(a: View, b: View, flag: bool) -> View {\n" + body + "\n}")

    def test_loop_carried_owners(self):
        for copies in ("v = x", "v = y\ny = x", "let z = x\nv = z"):
            for flag in ("true", "false", "flag"):
                with self.subTest(copies=copies, flag=flag):
                    self.check(f"""let mut x = a
let mut y = a
let mut v = a
for i in 0..3 {{
    {copies}
    x = choose(a, b, {flag})
}}
right[0] = 9
{READ}""", flag != "true")

    def test_copy_of_narrowed_view(self):
        for remote in (False, True):
            for owner in ("left", "right"):
                self.check(f"let x = choose(a, b, false)\nlet y = x\nlet v = y\n{owner}[0] = 9\n{READ}",
                           owner == "right", remote=remote)

    def test_dependency_free_reassignment(self):
        extra = """fn maybe(a: View, b: View, flag: bool) -> Option[View] {
    let mut v: Option[View] = Some(a)
    if flag { v = None } else { v = Some(b) }
    return v
}"""
        for flag in ("true", "false", "flag"):
            for owner in ("left", "right"):
                self.check(f"""let v = maybe(a, b, {flag})
{owner}[0] = 9
return match v {{ Some(x) => x.bytes[0], None => 0 }}""",
                           owner == "right" and flag != "true", extra=extra)

    def test_nested_scalar_exits(self):
        for expr in ("a.bytes[if flag { return b } else { 0 }] == 1",
                     "Gate { open: if flag { return b } else { false } }.open"):
            with self.subTest(expr=expr):
                self.check("let v = guarded(a, b, true)\nright[0] = 9\n" + READ, True,
                           extra=f"""struct Gate {{ open: bool }}
fn guarded(a: View, b: View, flag: bool) -> View {{
    if ({expr}) {{ return a }}
    return a
}}""")

    def test_loop_overwrite_kills_previous_loan(self):
        self.check("""let mut v = a
for i in 0..3 {
    v = b
    left[0] = 9
    let x = v.bytes[0]
}
return 0""")

    def test_opaque(self):
        self.check("let v = recur(a, b, true)\nright[0] = 9\n" + READ, True, reason="recursive",
                   extra="""fn recur(a: View, b: View, flag: bool) -> View {
    if flag { return a }
    return recur(b, a, true)
}""")
        self.check("let v = picker.pick(a, b, true)\nright[0] = 9\n" + READ, True,
                   reason="dynamic dispatch", args="flag: bool, picker: dyn Picker",
                   extra="trait Picker { fn pick(self, a: View, b: View, flag: bool) -> View }")


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        KOVA = Path(sys.argv.pop(1)).resolve()
    unittest.main()
