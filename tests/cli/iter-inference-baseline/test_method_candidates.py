from assoc_support import AssocCase


ROWS = """struct Rows { n: i64 }
trait First { fn iter(self) -> i64 }
trait Second { fn iter(self) -> i64 }
impl First for Rows { pub fn iter(self) -> i64 { return self.n } }
impl Second for Rows { pub fn iter(self) -> i64 { return self.n + 1 } }
"""


class MethodCandidates(AssocCase):
    def test_receiver_excludes_static_method(self):
        receiver = """trait Read { fn iter(self) -> i64 }
impl Read for Rows { pub fn iter(self) -> i64 { return self.n } }
"""
        static = """trait Make { fn iter(n: i64) -> i64 }
impl Make for Rows { pub fn iter(n: i64) -> i64 { return n + 1 } }
"""
        for methods in (receiver + static, static + receiver):
            with self.subTest(methods=methods):
                self.check('struct Rows { n: i64 }\n' + methods + """
fn main() {
    let xs = Rows { n: 42 }
    assert_eq(xs.iter(), 42)
    assert_eq(xs.iter(1), 2)
    assert_eq(Rows.iter(xs), 42)
    assert_eq(Rows.iter(1), 2)
}
""")
                self.invoke('run', self.project / 'main.kova')

    def test_associated_call_through_value_without_receiver_method(self):
        self.check("""struct Rows { n: i64 }
impl Rows { pub fn offset(n: i64) -> i64 { return n + 1 } }
fn main() {
    let xs = Rows { n: 10 }
    assert_eq(xs.offset(41), 42)
}
""")
        self.invoke('run', self.project / 'main.kova')

    def test_unary_from_ranking(self):
        rows = 'struct Rows { n: i64 }\n'
        first = """trait First { fn from(n: i64) -> Rows }
impl First for Rows { pub fn from(n: i64) -> Rows { return Rows { n: n } } }
"""
        second = """trait Second { fn from(n: i64) -> Rows }
impl Second for Rows { pub fn from(n: i64) -> Rows { return Rows { n: 2 } } }
"""
        inherent = 'impl Rows { pub fn from(n: i64) -> Rows { return Rows { n: 42 } } }\n'
        main = """fn main() {
    let value: i64 = 1
    assert_eq(Rows.from(value).n, 42)
}
"""
        for methods in (first + second, second + first):
            with self.subTest(methods=methods):
                out = self.check(rows + methods + main, 'E0201')
                self.assertIn('ambiguous method `from`', out)
                for source in (methods + inherent, inherent + methods):
                    self.check(rows + source + main)
                    self.invoke('run', self.project / 'main.kova')

        string = second.replace('n: i64', 'n: String')
        for methods in (first + string, string + first, inherent + string, string + inherent):
            with self.subTest(methods=methods):
                self.check(rows + methods + """
fn main() {
    assert_eq(Rows.from(42).n, 42)
    assert_eq(Rows.from("text").n, 2)
}
""")
                self.invoke('run', self.project / 'main.kova')

    def test_contextual_from_literals(self):
        rows = 'struct Rows { n: i64 }\n'
        string = """trait Text { fn from(n: String) -> Rows }
impl Text for Rows { pub fn from(n: String) -> Rows { return Rows { n: 2 } } }
"""
        byte = """trait Byte { fn from(n: u8) -> Rows }
impl Byte for Rows { pub fn from(n: u8) -> Rows { return Rows { n: 1 } } }
"""
        for numeric, literal in ((byte, '1'), (byte.replace('u8', 'f32'), '1.5')):
            for methods in (string + numeric, numeric + string):
                with self.subTest(methods=methods):
                    self.check(rows + methods + f"""fn main() {{
    assert_eq(Rows.from({literal}).n, 1)
    assert_eq(Rows.from("text").n, 2)
}}
""")
                    self.invoke('run', self.project / 'main.kova')

        wide = string.replace('String', 'u16')
        for methods in (byte + wide, wide + byte):
            with self.subTest(methods=methods):
                source = rows + methods + 'fn main() { assert_eq(Rows.from(1).n, 1) }\n'
                self.assertIn('ambiguous method `from`', self.check(source, 'E0201'))
                self.check(source.replace('from(1)', 'from(1u8)'))
                self.invoke('run', self.project / 'main.kova')

    def test_conflict_and_inherent_priority(self):
        inherent = 'impl Rows { pub fn iter(self) -> i64 { return 42 } }\n'
        for call in ('xs.iter()', 'Rows.iter(xs)'):
            main = 'fn main() { let xs = Rows { n: 1 }\nassert_eq(' + call + ', 42) }\n'
            self.assertIn('ambiguous method `iter`', self.check(ROWS + main, 'E0201'))
            for source in (ROWS + inherent, inherent + ROWS):
                self.check(source + main)
                self.invoke('run', self.project / 'main.kova')

    def test_import_collision_and_explicit_aliases(self):
        for package, value in [('left', 1), ('right', 2)]:
            (self.project / (package + '.kova')).write_text(
                f'package {package}\npub fn take() -> i64 {{ return {value} }}\n')
        for a, b in [('left', 'right'), ('right', 'left')]:
            out = self.check(f'import {a}.{{take}}\nimport {b}.{{take}}\nfn main() {{ take() }}\n', 'E0201')
            for message in ('ambiguous import `take`', 'left.take', 'right.take'):
                self.assertIn(message, out)
        self.check("""import left.{take as ltake}
import right.{take as rtake}
fn main() {
    assert_eq(ltake(), 1)
    assert_eq(rtake(), 2)
}
""")
        self.invoke('run', self.project / 'main.kova')
