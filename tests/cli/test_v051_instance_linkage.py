"""M8.4 independent package objects, real native linkage and instance identity."""

from collections import Counter
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


KOVA = Path(os.environ.get("KOVA_BIN", Path(__file__).resolve().parents[2] / "build/kova")).resolve()
TEMPLATE = """package shared
pub fn ident[T: Copy](x: T) -> T { return x }
"""
RUNNER = """extern "C" fn first() -> i64
extern "C" fn second() -> i64
fn main() -> i64 { return unsafe { first() + second() } }
"""


class InstanceLinkage(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = dict(os.environ, KEEL_GLOBAL_CACHE_DIR=str(self.root / "cache"),
                        KEEL_CGU_COUNT="1", KEEL_CGU_JOBS="1")
        self.runner = self.root / "runner.kova"
        self.runner.write_text(RUNNER)
        self.nm = shutil.which("llvm-nm") or shutil.which("nm")
        self.assertTrue(self.nm, "instance linkage requires nm or llvm-nm")

    def invoke(self, *cmd, status=0):
        run = subprocess.run(cmd, cwd=self.root, env=self.env, timeout=120,
                             text=True, capture_output=True)
        self.assertEqual(run.returncode, status, (cmd, run.stdout, run.stderr))
        return run.stdout

    def symbols(self, path):
        return Counter(re.findall(r"kova_fn_ident\$[^\s]*\$instance\$[0-9a-f]{64}",
                                  self.invoke(self.nm, path)))

    def build_object(self, name, body, template=TEMPLATE, level=0, decl="", emit=False):
        # A shared import may be checked out in two different directories.
        directory = self.root / name
        directory.mkdir(exist_ok=True)
        (directory / "shared.kova").write_text(template)
        client = directory / "caller.kova"
        client.write_text(f"package {name}\nimport shared.{{ident}}\n{decl}\n"
                          f'@export("{name}")\nfn {name}() -> i64 {{ {body} }}\n')
        obj = directory / "caller.o"
        opts = [f"--emit-cbpir={directory / 'caller.kir'}"] if emit else []
        self.invoke(KOVA, "build", client, "--verify-llvm", f"--opt={level}",
                    "--emit-obj", *opts, "-o", obj)
        return obj

    def link(self, *objects):
        exe = self.root / "app"
        self.invoke(KOVA, "build", self.runner, "--verify-llvm",
                    *(f"--link-lib={obj}" for obj in objects), "-o", exe)
        self.invoke(exe, status=42)
        return exe

    def test_relocation_and_specialization_order_do_not_duplicate_code(self):
        for level in (0, 2):
            with self.subTest(opt=level):
                left = self.build_object("first", "return ident(20)", level=level, emit=True)
                right = self.build_object("second", "if ident(true) { return ident(22) }; return 0",
                                          level=level)
                a, b = self.symbols(left), self.symbols(right)
                self.assertEqual(sum(a.values()), 1)
                self.assertEqual(sum(b.values()), 2)
                self.assertEqual(a & b, a)
                self.assertEqual(len({s.split("$instance$")[1] for s in b}), 2)
                exe = self.link(right, left)
                # Optimized calls may have disappeared by the final link.
                if level == 0:
                    self.assertEqual(self.symbols(exe), b)

    def test_same_spelling_in_different_packages_remains_distinct(self):
        args = dict(decl="struct Row { field: i64 }")
        left = self.build_object("first", "return ident(Row { field: 11 }).field", **args)
        right = self.build_object("second", "return ident(Row { field: 31 }).field", **args)
        a, b = self.symbols(left), self.symbols(right)
        self.assertEqual(sum(a.values()), 1)
        self.assertEqual(sum(b.values()), 1)
        self.assertFalse(a & b)
        self.assertEqual(self.symbols(self.link(left, right)), a + b)

    def test_vector_mutation_and_drop_from_two_independent_objects(self):
        # The generated mutation shims remain local. Their parent methods
        # have one content-addressed identity despite disjoint callers.
        objects = []
        for name in ("first", "second"):
            objects.append(self.build_object(
                name, "let mut v = Vec[i64].new()\nv.push(21)\nreturn v.index_get(0)",
                decl="import std.collections.{Vec}"))
        symbols = [re.findall(r"kova_fn_\$impl\.Vec\.new\$i64\$\$instance\$[0-9a-f]{64}",
                              self.invoke(self.nm, obj)) for obj in objects]
        self.assertEqual(len(symbols[0]), 1)
        self.assertEqual(*symbols)
        exe = self.link(*objects)
        self.assertEqual(self.invoke(self.nm, exe).count(symbols[0][0]), 1)

    def test_synthesized_implementations_inherit_the_receiver_owner(self):
        template = TEMPLATE + "@derive(Clone)\npub struct Row[T] { pub value: T }\n"
        objects = []
        for name in ("first", "second"):
            objects.append(self.build_object(
                name, "let x = Row[i64] { value: 21 }\nreturn x.clone().value",
                template=template, decl="import shared.{Row}"))
        symbols = [re.findall(r"kova_fn_\$method\.Row\$i64\$\.clone\$instance\$[0-9a-f]{64}",
                              self.invoke(self.nm, obj)) for obj in objects]
        self.assertEqual(len(symbols[0]), 1)
        self.assertEqual(*symbols)
        exe = self.link(*objects)
        self.assertEqual(self.invoke(self.nm, exe).count(symbols[0][0]), 1)

    def test_imported_body_changes_are_transitive(self):
        template = ("package shared\nimport helper.{offset}\n"
                    "pub fn ident[T: Copy](x: T) -> i64 { return offset() }\n")
        objects = []
        for name, value in (("first", 20), ("second", 22)):
            directory = self.root / name
            directory.mkdir()
            (directory / "helper.kova").write_text(
                f"package helper\npub fn offset() -> i64 {{ return {value} }}\n")
            objects.append(self.build_object(name, "return ident(0)", template=template))
        combined = self.symbols(objects[0]) + self.symbols(objects[1])
        self.assertEqual(len(combined), 2)
        self.assertEqual(self.symbols(self.link(*objects)), combined)
        self.assertEqual(self.symbols(self.link(*reversed(objects))), combined)

    def test_changing_body_cannot_replace_an_existing_instance(self):
        left = self.build_object("first", "return ident(20)")
        right = self.build_object("second", "return ident(20)")
        self.assertEqual(self.symbols(right), self.symbols(left))
        right = self.build_object("second", "return ident(20)",
                                  template=TEMPLATE.replace("return x", "return if true { x } else { x }"))
        self.assertFalse(self.symbols(left) & self.symbols(right))
        # A semantically different template with the same mangled name must
        # also behave identically under either link order.
        template = "package shared\npub fn ident[T: Copy](x: T) -> i64 { return 22 }\n"
        right = self.build_object("second", "return ident(20)", template=template)
        combined = self.symbols(left) + self.symbols(right)
        self.assertEqual(len(combined), 2)
        self.assertEqual(self.symbols(self.link(left, right)), combined)
        self.assertEqual(self.symbols(self.link(right, left)), combined)


if __name__ == "__main__":
    unittest.main()
