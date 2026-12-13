"""W-04 conformance against the compiler and stdlib in this checkout."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = os.environ.get("KOVA", ROOT / "build/kova")


class VecBytesTests(unittest.TestCase):
    def compile(self, command, path):
        return subprocess.run(
            [COMPILER, command, path], cwd=ROOT, timeout=280,
            capture_output=True, text=True,
            env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT),
                     KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std")),
        )

    def test_capacity_storage_and_recursive_drops(self):
        run = self.compile("run", "tests/fixtures/vec_bytes_unique.kova")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        # clear, popped owner, explicit destroy, nested drop, then stored and
        # rejected values. Repeated or missing releases must fail the test.
        self.assertEqual(run.stdout.splitlines(),
                         [f"drop {n}" for n in (2, 1, 4, 5, 3, 6, 8, 7)])

    @unittest.skipUnless(Path("/bin/echo").exists(), "needs /bin/echo")
    def test_native_byte_counts(self):
        run = self.compile("run", "tests/fixtures/native_byte_counts.kova")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_memfs_read_returns_independent_bytes(self):
        run = self.compile("run", "tests/fixtures/memfs_byte_copy.kova")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_mutation_and_consumption_are_checked(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "build") as directory:
            path = Path(directory) / "owner.kova"
            for constructor, mutation in (("Vec[i64].new()", "push(1)"),
                                          ("Bytes.new()", "reserve(1)")):
                for body, code in ((f"v.{mutation}", "E0203"),
                                   ("v.destroy()\n    v.destroy()", "E0208")):
                    with self.subTest(constructor=constructor, body=body):
                        path.write_text("import std.collections\nimport std.bytes\n"
                                        f"fn main() {{\n    let v = {constructor}\n    {body}\n}}\n")
                        run = self.compile("check", path.relative_to(ROOT))
                        self.assertNotEqual(run.returncode, 0)
                        self.assertIn(code, run.stdout + run.stderr)

    def assert_rejected(self, source, code):
        with tempfile.TemporaryDirectory(dir=ROOT / "build") as directory:
            path = Path(directory) / "reject.kova"
            path.write_text("import std.collections\nimport std.bytes\n" + source)
            run = self.compile("check", path.relative_to(ROOT))
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(code, run.stdout + run.stderr)

    def test_live_buffer_loans(self):
        for owner, push in (("Vec[i64]", "push(1)"), ("Bytes", "reserve(1)")):
            for borrow in ("as_slice", "as_mut_slice"):
                for operation in (f"v.{push}", "v.clear()", "v.destroy()", "let other = move v"):
                    with self.subTest(owner=owner, borrow=borrow, operation=operation):
                        self.assert_rejected(f"""fn main() {{
    let mut v = {owner}.with_capacity(1)
    let view = v.{borrow}()
    {operation}
    println(view.len())
}}
""", "E0712")

    def test_container_relocation_loans(self):
        for owner, push, change in (("Deque[i64]", "push_back(1)", "reserve(32)"),
                                    ("SmallVec[i64, 1]", "push(1)", "push(2)")):
            for operation in (change, "destroy()"):
                with self.subTest(owner=owner, operation=operation):
                    self.assert_rejected(f"""import std.collections.inline_vec.small_vec.{{SmallVec}}
fn main() {{
    let mut v = {owner}.new()
    v.{push}
    let Some(view) = v.get(0) else {{ return }}
    let retained = view
    v.{operation}
    assert(retained[0] == 1)
}}
""", "E0712")

    def test_unique_iteration_rejected(self):
        for owner in ("Deque", "RingBuf"):
            with self.subTest(owner=owner):
                self.assert_rejected(f"""import std.collections.ring_buf.{{RingBuf}}
import std.fmt.{{Buf}}
fn main() {{
    let mut v = {owner}[Buf].with_capacity(1)
    v.push_back(Buf.with_capacity(64))
    let duplicate = v.iter_get(0)
    duplicate.destroy()
    v.destroy()
}}
""", "E0713")

    def test_unique_tree_projections(self):
        for projection in ("first()", "last()", "values()", "range(0, 2)"):
            with self.subTest(projection=projection):
                self.assert_rejected(f"""import std.collections.btree.{{BTreeMap}}
import std.fmt.{{Buf}}
fn main() {{
    let mut tree = BTreeMap[i64, Buf].new()
    let _ = tree.insert(1, Buf.with_capacity(64))
    let duplicate = tree.{projection}
    tree.destroy()
}}
""", "E0713")

    def test_nested_assignment_keeps_outer_loan(self):
        for operation in ("clear()", "push(2)", "destroy()"):
            with self.subTest(operation=operation):
                self.assert_rejected(f"""fn main() {{
    let mut v = Vec[i64].new()
    v.push(1)
    let other = Vec[i64].new()
    let mut s = other.as_slice()
    {{ s = v.as_slice() }}
    v.{operation}
    assert(s[0] == 1)
}}
""", "E0712")

    def test_projected_and_deferred_loans(self):
        for body in ("let Some(s) = v.get(0) else { return }; v.clear(); assert(s.len() == 1)",
                     "let s = v.as_slice(); let alias = s; v.destroy(); assert(alias.len() == 1)",
                     "let s = v.as_slice(); defer assert(s.len() == 1); v.clear()"):
            with self.subTest(body=body):
                self.assert_rejected(f"""fn main() {{
    let mut v = Vec[i64].new()
    v.push(1)
    {body}
}}
""", "E0712")

    def test_unique_elements_cannot_be_copied(self):
        for access in ("v[0]", "v.index_get(0)", "v.as_slice()[0]",
                       "v.set(2, Ticket { id: 2 })"):
            with self.subTest(access=access):
                self.assert_rejected(f"""@unique
struct Ticket {{ id: i64 }}
fn main() {{
    let mut v = Vec[Ticket].new()
    v.push(Ticket {{ id: 1 }})
    let copy = {access}
}}
""", "E0713")

    def test_shadow_methods_retired(self):
        deleted = {"try_owned_with_capacity", "try_clone_owned", "owned_with_capacity",
                   "owned_from_str", "slice_owned", "recv_owned_bytes"}
        for path in (ROOT / "std").rglob("*.kova"):
            methods = set(re.findall(r"(?:\bfn\s+|\.\s*)(\w+)\s*\(", path.read_text(), re.M))
            self.assertFalse(deleted & methods, path)
        self.assertIn("pub fn slice_copy(", (ROOT / "std/bytes/bytes.kova").read_text())
        self.assertIn("pub fn from_owned(", (ROOT / "std/sys/verified_frame.kova").read_text())
        for file in ("net/tcp", "tls/tls"):
            source = (ROOT / "std" / (file + ".kova")).read_text()
            recv = source.split("fn recv_into_buffer(", 1)[1].split("\n    }", 1)[0]
            self.assertIn("data.try_reserve_total(", recv)
            self.assertLess(recv.index("OutOfMemory"), recv.index("_recv_buffer("))
            self.assertIn("data.set_len(count)", recv)
