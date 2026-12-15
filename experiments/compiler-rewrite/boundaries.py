"""Source-level ownership checks. Run alongside the runtime lifecycle tests."""
from collections import Counter
import csv
from pathlib import Path
import re
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
COMPILER = ROOT / "compiler"
STATE = (COMPILER / "state_core.kova").read_text()
SOURCES = {p.relative_to(COMPILER): p.read_text() for p in COMPILER.rglob("*.kova")}


def definition(text, kind, name):
    start = text.index(f"{kind} {name}" + ("(" if kind == "fn" else " {"))
    return text[start:text.index("\n}", start) + 2]


class FrontendBoundaries(unittest.TestCase):
    def test_no_universal_state_argument(self):
        for path, text in SOURCES.items():
            self.assertNotRegex(text, r"\b(?:CompilerState|ST_[A-Z_0-9]+|st_(?:set_)?(?:slot|flag))\b", path)
            for signature in re.findall(r"(?m)^\s*(?:pub )?fn [^{]+\{", text):
                if "FrontendOwners" in signature:
                    self.assertRegex(signature, r"fn (?:st_new|st_new_with_todos|st_free|lsp_semantic_free_state)\(", path)

    def test_field_owners(self):
        with (HERE / "Field-Owners.tsv").open() as stream:
            rows = list(csv.reader(stream, delimiter="\t"))[1:]
        self.assertEqual(len(rows), 311)
        for _, name, _, legacy, _, target, *_ in rows:
            if legacy.startswith("ST_"):
                owner = "Frontend" + target
            else:
                # The six seed adapters still carry the original collections.
                owner, name = legacy.split(".")
            with self.subTest(owner=owner, name=name):
                self.assertRegex(definition(STATE, "struct", owner), rf"\b{re.escape(name)}:")

    def test_scope_allocations_have_a_single_release(self):
        init = definition(STATE, "fn", "st_new_with_todos")
        destroy = definition(STATE, "fn", "st_free")
        lifecycle = (ROOT / "tests/stage1_conformance/driver_lsp_test.kova").read_text()
        audited = definition(lifecycle, "fn", "test_compiler_allocations")
        allocations = []
        releases = []
        for field, scope in re.findall(r"(\w+): (\w+Scope),", definition(STATE, "struct", "FrontendOwners")):
            record = scope + "Records"
            allocations.append(record)
            releases.append(f"st.{field}.records")
            self.assertIn(f"builtin.addr(st.{field}.records)", audited)
            for key, ty in re.findall(r"(\w+): \*mut (\w+),", definition(STATE, "struct", record)):
                allocations.append(ty)
                releases.append(f"{field}.{key}")
                self.assertIn(f"builtin.addr((*st.{field}.records).{key})", audited)
        self.assertTrue(allocations)
        self.assertEqual(Counter(allocations), Counter(re.findall(r"calloc\(1, sizeof\[(\w+)\]", init)))
        self.assertEqual(Counter(releases), Counter(re.findall(r"builtin.addr\(([\w.]+)\)", destroy)))

    def test_products_cannot_retain_frontend_scopes(self):
        for file, name in (("driver_lsp_semantic.kova", "LspSemantic"),
                           ("kova_s1_codegen.kova", "Stage1VerifiedProgram")):
            product = definition(SOURCES[Path(file)], "struct", name)
            self.assertNotRegex(product, r"FrontendOwners|\w+Scope\b|\*mut|CliOptions|ComptimeVM|Lkp\w*|Lil\w*")


    def test_pir_abi_has_no_backend_storage(self):
        abi = SOURCES[Path("pir_abi_image.kova")]
        self.assertNotRegex(abi, r"\b(?:Lkp|Lil|Frontend)\w*|\*mut|\b(?:instructions|blocks|body):")
        driver = SOURCES[Path("kova_s1_codegen.kova")]
        capture = definition(driver, "fn", "stage1_detach_program")
        self.assertNotIn("lil_", capture)
        self.assertIn("pir_capture_declarations", capture)


if __name__ == "__main__":
    unittest.main()
