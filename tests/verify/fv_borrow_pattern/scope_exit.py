"""Run directly with KOVA_BIN set to a compiler rebuilt with the scope fix.

The prebuilt compiler accepts all three dangling reads. A slice assigned to
an outer holder can remain live after a block-local array's storage ends.
Returning a scalar hides the escape from return-view checking. The CFG must
invalidate the owner on fallthrough, break and continue, including Copy arrays
that have no destructor.
"""

import unittest

if __package__:
    from . import live
else:
    import live


class ScopeExit(unittest.TestCase):
    def check_program(self, source, expected):
        diagnostics = live.check(source)
        errors = [d["code"] for d in diagnostics if d["severity"] == "error"]
        self.assertEqual(errors, list(expected), (source, diagnostics))

    def check_probe(self, body, expected=("E0712",), types=""):
        source = f"""{types}
fn probe(flag: bool) -> i64 {{
    let outer: [2]i64 = [3, 4]
    let mut v = outer[..]
    {body}
}}
fn main() -> i64 {{ return 0 }}
"""
        self.check_program(source, expected)

    def test_scope_results(self):
        for name, result in [
            ("block", "{ let a: [2]i64 = [1, 2]; a[..] }"),
            ("reslice", "{ let a: [2]i64 = [1, 2]; let tmp = a[..]; tmp[..] }"),
            ("then", "if flag { let a: [2]i64 = [1, 2]; a[..] } else { outer[..] }"),
            ("else", "if flag { outer[..] } else { let a: [2]i64 = [1, 2]; a[..] }"),
            ("match", "match flag { true => { let a: [2]i64 = [1, 2]; a[..] }, false => outer[..] }"),
        ]:
            with self.subTest(name=name):
                self.check_probe(f"let result = {result}\n    return result[0]")
        self.check_probe("let result = { let a = outer[..]; a[..] }\n    return result[0]", ())

    def test_deep_tuple_result(self):
        self.check_probe("""let result = {
        let inner: [2]i64 = [1, 2]
        (((((inner[..], 0), 0), 0), 0), 0)
    }
    return result.0.0.0.0.0[0]""")

    def test_deep_wrapped_scope_result(self):
        for prefix, suffix in [("Some(", ")"), ("{ ", " }")]:
            with self.subTest(wrapper=prefix):
                tail = prefix * 18 + "inner[..]" + suffix * 18
                self.check_probe(f"""let result = {{
        let inner: [2]i64 = [1, 2]
        {tail}
    }}
    let _ = result
    return 0""")

    def test_tail_before_defer(self):
        for initial, replacement, expected in [
            ("inner", "outer", ("E0712",)),
            ("outer", "inner", ()),
        ]:
            block = f"{{ defer {{ tmp = {replacement}[..] }}; tmp }}"
            for result in [block, f"if flag {block} else {{ outer[..] }}",
                           f"match flag {{ true => {block}, false => outer[..] }}"]:
                with self.subTest(initial=initial, result=result):
                    transfer = f"v = {result}" if expected else f"let saved = {result}; v = saved"
                    self.check_probe(f"""{{
        let inner: [2]i64 = [1, 2]
        let mut tmp = {initial}[..]
        {transfer}
    }}
    return v[0]""", expected)

    def test_tail_storage_during_cleanup(self):
        for target, expected in [("s", ("E0712",)), ("other", ())]:
            with self.subTest(target=target):
                self.check_program(f"""fn probe() -> u8 {{
    let mut s = "old"
    let mut other = "other"
    let saved = {{ defer {{ {target} = "new" }}; s.as_bytes() }}
    return saved[0]
}}
fn main() -> i64 {{ return 0 }}
""", expected)

    def test_mutable_tail_read_during_cleanup(self):
        for target, expected in [("owner", ("E0712",)), ("other", ())]:
            with self.subTest(target=target):
                self.check_program(f"""fn probe() -> i64 {{
    let mut owner: [2]i64 = [1, 2]
    let other: [2]i64 = [3, 4]
    let saved: []mut i64 = {{ defer {{ let _ = {target}[0] }}; owner.as_mut_slice() }}
    return saved[0]
}}
fn main() -> i64 {{ return 0 }}
""", expected)

    def test_loop_mutable_tail_read_during_cleanup(self):
        for target, expected in [("owner", ("E0712",)), ("other", ())]:
            with self.subTest(target=target):
                self.check_program(f"""fn probe() -> i64 {{
    let mut initial: [2]i64 = [1, 2]
    let mut owner: [2]i64 = [3, 4]
    let other: [2]i64 = [5, 6]
    let mut cursor = initial.as_mut_slice()
    for i in 0..2 {{
        let saved = {{ defer {{ let _ = {target}[0] }}; cursor }}
        let _ = saved[0]
        cursor = owner.as_mut_slice()
    }}
    return 0
}}
fn main() -> i64 {{ return 0 }}
""", expected)

    def test_iteration_bindings(self):
        for edge in ("", "break", "continue"):
            with self.subTest(edge=edge):
                self.check_probe(f"""let rows: [1][2]i64 = [[1, 2]]
    for row in rows {{
        v = row[..]
        {edge}
    }}
    return v[0]""")

    def test_match_bindings(self):
        for body in [
            "match item { Some(a) => { v = a[..] }, None => {} }",
            "match item { Some(a) if flag => { v = a[..] }, _ => {} }",
            "v = match item { Some(a) => a[..], None => outer[..] }",
            "if let Some(a) = item { v = a[..] }",
        ]:
            with self.subTest(body=body):
                self.check_probe(f"let item: Option[[2]i64] = Some([1, 2])\n    {body}\n    return v[0]")

    def test_return_unwind(self):
        for path in ("return 0", "if flag { return 0 }"):
            with self.subTest(path=path):
                self.check_probe(f"""defer {{ let _ = v[0] }}
    {{
        let a: [2]i64 = [1, 2]
        v = a[..]
        {path}
        v = outer[..]
    }}
    return 0""")
        self.check_probe("""{
        defer { let _ = v[0] }
        let a: [2]i64 = [1, 2]
        v = a[..]
        return 0
    }""", ())

    def test_try_unwind(self):
        for cleanup, expected in [("", ("E0712",)), ("errdefer { v = outer[..] }", ())]:
            with self.subTest(cleanup=cleanup):
                self.check_program(f"""fn probe(input: Result[i64, i64]) -> Result[i64, i64] {{
    let outer: [2]i64 = [3, 4]
    let mut v = outer[..]
    defer {{ let _ = v[0] }}
    {{
        let inner: [2]i64 = [1, 2]
        v = inner[..]
        {cleanup}
        let _ = input?
        v = outer[..]
    }}
    return Ok(0)
}}
fn main() -> i64 {{ return 0 }}
""", expected)

    def test_loop_try_cleanup(self):
        for params, setup, initial in [
            ("", "let outer: [2]i64 = [3, 4]", "outer[..]"),
            ("outer: []i64", "", "outer"),
        ]:
            self.check_loop_try_cleanup(params, setup, initial)

    def check_loop_try_cleanup(self, params, setup, initial):
        for source, expected in [("inner[..]", ("E0712",)), (initial, ())]:
            with self.subTest(params=params, source=source):
                self.check_program(f"""fn step(i: i64) -> Result[i64, i64] {{
    if i == 0 {{ return Ok(0) }}
    return Err(1)
}}
fn probe({params}) -> Result[i64, i64] {{
    {setup}
    let mut v = {initial}
    defer {{ let _ = v[0] }}
    {{
        let inner: [2]i64 = [1, 2]
        let mut b = {initial}
        for i in 0..2 {{
            errdefer {{ v = b }}
            let _ = step(i)?
            b = {source}
        }}
        v = {initial}
    }}
    return Ok(0)
}}
fn main() -> i64 {{ return 0 }}
""", expected)

    def test_errdefer_bypass(self):
        for cleanup, result, expected in [
            ("errdefer", "Ok(0)", ("E0712",)),
            ("errdefer", "Err(1)", ()),
            ("errdefer", "input", ("E0712",)),
            ("defer", "Ok(0)", ()),
        ]:
            with self.subTest(cleanup=cleanup, result=result):
                self.check_program(f"""fn probe(input: Result[i64, i64]) -> Result[i64, i64] {{
    let outer: [2]i64 = [3, 4]
    let mut v = outer[..]
    defer {{ let _ = v[0] }}
    {{
        let inner: [2]i64 = [1, 2]
        v = inner[..]
        {cleanup} {{ v = outer[..] }}
        return {result}
    }}
}}
fn main() -> i64 {{ return 0 }}
""", expected)

    def test_descriptor_reassignment(self):
        for update, expected in [
            ("tmp = outer[..]", ()),
            ("tmp = outer[..]; tmp = tmp[..]", ()),
            ("if flag { tmp = outer[..] } else { tmp = outer[..] }", ()),
            ("if flag { tmp = outer[..] }", ("E0712",)),
            ("if flag {} else { tmp = outer[..] }", ("E0712",)),
            ("match flag { true => { tmp = outer[..] }, false => {} }", ("E0712",)),
            ("tmp = tmp[..]", ("E0712",)),
            ("tmp = outer[..]; tmp = inner[..]", ("E0712",)),
        ]:
            with self.subTest(update=update):
                self.check_probe(f"""{{
        let inner: [2]i64 = [1, 2]
        let mut tmp = inner[..]
        {update}
        v = tmp
    }}
    return v[0]""", expected)

    def test_loop_reassignment(self):
        self.check_probe("""for i in 0..2 {
        let inner: [2]i64 = [1, 2]
        let mut tmp = inner[..]
        tmp = outer[..]
        v = tmp
    }
    return v[0]""", ())
        self.check_probe("""{
        let inner: [2]i64 = [1, 2]
        let mut tmp = inner[..]
        while flag {
            tmp = outer[..]
            break
        }
        v = tmp
    }
    return v[0]""")

    def test_loop_overwrite(self):
        for update, expected in [
            ("a = outer[..]", ()),
            ("if flag { a = outer[..] }", ("E0712",)),
            ("", ("E0712",)),
        ]:
            with self.subTest(update=update):
                self.check_probe(f"""{{
        let inner: [2]i64 = [1, 2]
        let mut a = outer[..]
        let mut b = outer[..]
        for i in 0..2 {{
            a = b
            {update}
            b = inner[..]
        }}
        v = a
    }}
    return v[0]""", expected)

    def test_loop_tail_before_defer(self):
        self.check_probe("""{
        let inner: [2]i64 = [1, 2]
        let mut a = outer[..]
        let mut b = outer[..]
        for i in 0..2 {
            let saved = { defer { b = outer[..] }; b }
            a = saved
            b = inner[..]
        }
        v = a
    }
    return v[0]""")

    def test_loop_deferred_tail_before_defer(self):
        for edge, expected in [
            ("", ("E0712",)),
            ("if flag { b = outer[..]; continue }", ("E0712",)),
            ("b = outer[..]; if flag { continue }", ()),
        ]:
            with self.subTest(edge=edge):
                rhs = "{ defer { b = outer[..] }; b }"
                # On multiple exits, keep the reset outside a's assignment
                # reservation so the probe isolates the snapshot of b.
                store = f"let saved = {rhs}; a = saved" if edge else f"a = {rhs}"
                self.check_probe(f"""let initial: [2]i64 = [5, 6]
    {{
        let inner: [2]i64 = [1, 2]
        let mut a = initial[..]
        let mut b = outer[..]
        for i in 0..2 {{
            {{
                defer {{ {store} }}
                {edge}
            }}
            b = inner[..]
        }}
        v = a
    }}
    return v[0]""", expected)

    def test_tagged_descriptor(self):
        self.check_program("""enum Tag { A, B }
struct Node { kind: Tag, next: []mut Node }
fn walk(input: []mut Node) -> i64 {
    let mut cursor = input
    while cursor.len() > 0 {
        let node = cursor[0]
        cursor = node.next
    }
    return 0
}
fn main() -> i64 { return 0 }
""", ())

    def test_deep_inline_storage(self):
        types = """struct A { data: [2]i64 }
struct B { a: A }
struct C { b: B }
struct D { c: C }
struct Mixed { view: []i64, d: D }
"""
        self.check_probe("""{
        let m = Mixed { view: outer[..], d: D { c: C { b: B { a: A { data: [1, 2] } } } } }
        v = m.d.c.b.a.data[..]
    }
    return v[0]""", types=types)

    def test_backing_storage(self):
        for edge, start, end in [
            ("fallthrough", "{", "}"),
            ("break", "while again {", "break\n}"),
            ("continue", "while again {", "again = false\ncontinue\n}"),
        ]:
            for case, binding, after, expected in [
                ("dangling", "let a: [2]i64 = [1, 2]", "", ["E0712"]),
                ("replaced", "let a: [2]i64 = [1, 2]", "v = outer[..]", []),
                ("descriptor", "let a = outer[..]", "", []),
            ]:
                source = f"""fn probe(flag: bool) -> i64 {{
    let mut again = flag
    let outer: [2]i64 = [3, 4]
    let mut v = outer[..]
    {start}
        {binding}
        v = a[..]
        let _ = v[0]
        {end}
    {after}
    return v[0]
}}
fn main() -> i64 {{ return 0 }}
"""
                with self.subTest(edge=edge, case=case):
                    self.check_program(source, expected)


if __name__ == "__main__":
    unittest.main()
