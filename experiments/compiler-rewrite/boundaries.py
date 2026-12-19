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
                    self.assertRegex(signature, r"fn (?:st_new|st_open|st_free|lsp_semantic_free_state)\(", path)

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
        init = definition(STATE, "fn", "st_open")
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
                           ("v2_program.kova", "Stage1VerifiedProgram")):
            product = definition(SOURCES[Path(file)], "struct", name)
            self.assertNotRegex(product, r"FrontendOwners|FrontendCachePort|\w+Scope\b|\*mut|CliOptions|ComptimeVM|Lkp\w*|Lil\w*")


    def test_pir_abi_has_no_backend_storage(self):
        abi = SOURCES[Path("pir_abi_image.kova")]
        self.assertNotRegex(abi, r"\b(?:Lkp|Lil|Frontend)\w*|\*mut|\b(?:instructions|blocks|body):")
        driver = SOURCES[Path("kova_s1_codegen.kova")]
        capture = definition(driver, "fn", "stage1_detach_program")
        self.assertNotIn("lil_", capture)
        self.assertIn("pir_capture_declarations", capture)


class V2Interfaces(unittest.TestCase):
    def test_module_signatures(self):
        with (HERE / "Interfaces.tsv").open(encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream, delimiter="\t"))
        owners = {"caller", "driver", "close", "snapshot", "frontend", "program",
                  "exclusive", "transfer", "borrow", "staging"}
        modules = {"contracts", "memory", "frontend", "ide", "lower", "optimizer",
                   "verify", "formal", "cache", "llvm", "direct", "artifact", "program"}
        self.assertEqual({row["module"] for row in rows}, modules)
        seen = set()
        for row in rows:
            path = Path(row["file"])
            signature = row["signature"]
            name = signature.split("(")[0].removeprefix("fn ")
            with self.subTest(path=path, name=name):
                self.assertIn(row["owner"], owners)
                self.assertNotIn(name, seen)
                seen.add(name)
                self.assertIn(path, SOURCES)
                pattern = rf"(?m)^(?:pub )?(fn {re.escape(name)}\([^{{}}]*?)\s*\{{"
                matches = re.findall(pattern, SOURCES[path])
                self.assertEqual([" ".join(s.split()) for s in matches], [signature])

    def test_handoff_contains_only_independent_tables(self):
        contracts = SOURCES[Path("v2_contracts.kova")]
        program = SOURCES[Path("v2_program.kova")]
        for text, name in ((contracts, "V2PirImage"), (contracts, "V2Cgu"),
                           (contracts, "V2Artifact"), (contracts, "V2CodegenConfig"),
                           (program, "Stage1VerifiedProgram")):
            with self.subTest(name=name):
                product = definition(text, "struct", name)
                self.assertNotRegex(product, r"\b(?:\w*Scope|\w*Mgr|Frontend\w*|Hir\w*|V2TypedHir|"
                                             r"V2SemanticSite|CliOptions|Lkp\w*|Lil\w*|fn)\b|\*|Vec\[String\]")
        for text, name in ((contracts, "V2PirImage"), (program, "Stage1VerifiedProgram")):
            product = definition(text, "struct", name)
            for field in ("pir: PirModule", "declarations: PirAbiImage", "thread_local: bool",
                          "digests: DomainMap[String, PirDigest]"):
                self.assertIn(field, product)
        self.assertIn("identity: String", definition(program, "struct", "Stage1VerifiedProgram"))

    def test_v2_direction_and_read_only_consumers(self):
        for name in ("lower", "verify", "optimize", "formal", "cache", "llvm", "direct", "artifact", "ide"):
            with self.subTest(module=name):
                source = SOURCES[Path(f"v2_{name}.kova")]
                code = re.sub(r"//[^\n]*", "", source)
                self.assertNotRegex(code, r"\b(?:CliOptions|FrontendOwners|FrontendCachePort|\w+Scope|st_\w+|llvm_forms)\b")
                self.assertNotRegex(code, r"\b(?:forms|kir_lines|lil_project_compat_forms)\b")
                self.assertNotRegex(code, r"(?m)^import (?:v2_frontend|state|parser|lexer)\b")
                if name not in {"llvm", "direct"}:
                    self.assertNotRegex(code, r"\b(?:Lkp\w*|lkp_\w*|lil_project_compat_forms)\b")
                if name not in {"lower", "ide"}:
                    self.assertNotRegex(code, r"\b(?:V2TypedHir|HirFrontend\w+|V2SemanticSite)\b")
                if name not in {"lower", "verify", "optimize"}:
                    self.assertNotRegex(code, r"\.(?:pools|store_pools|mark_lowered|mark_publishable)\(")
                if name != "verify":
                    self.assertNotRegex(code, r"\bStage1VerifiedProgram\s*\{")
                if name == "ide":
                    self.assertNotRegex(code, r"\b(?:PirModule|Stage1VerifiedProgram|V2PirImage|LilBackend)\b")
        verify = definition(SOURCES[Path("v2_verify.kova")], "fn", "v2_verify")
        self.assertLess(verify.index("pir_verify_and_publish_v2("), verify.index("Stage1VerifiedProgram {"))
        publish = SOURCES[Path("pir/pir_publish.kova")]
        self.assertLess(publish.index("try pir_validate_lowered("), publish.index(".mark_publishable("))
        self.assertNotIn("pub fn mark_publishable(", SOURCES[Path("pir/pir_model.kova")])


if __name__ == "__main__":
    unittest.main()
