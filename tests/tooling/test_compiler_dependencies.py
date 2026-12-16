"""Exercise dependency policy and resolution with synthetic compiler trees."""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "compiler_dependencies", ROOT / "experiments/compiler-rewrite/dependencies.py"
)
deps = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deps)


class CompilerDependencies(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def module(self, name, text=""):
        path = self.root / (name + ".kova")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_public_driver_can_use_analysis_and_emitter(self):
        self.module("driver_main", "import analysis.loan\nimport llvm_ir_lower")
        self.module("analysis/loan", """package stage1.analysis
/* import llvm_ir_lower
   /* nested */ import driver_main
*/
import std.collections.{Vec}
import stage1.storage.vec.{
    DomainVec as Rows,
}
fn example() -> String { return "import driver_main" }
""")
        self.module("storage/vec")
        self.module("llvm_ir_lower")
        graph = deps.graph(self.root)
        self.assertEqual(len(graph["driver_main"]), 2)
        self.assertEqual(graph["analysis/loan"],
                         [deps.Edge("analysis/loan", 6, "storage/vec")])
        self.assertEqual(list(deps.violations(graph)), [])

    def test_cycle_does_not_hide_indirect_edges_or_duplicate_paths(self):
        self.module("hir_facts/fact_query", "import helper; import stage1.bridge")
        self.module("hir_facts/helper", "import bridge")
        self.module("bridge", """import hir_facts.fact_query
import stage1 /* qualified */ . driver_cli as cli
import backend.codegen.{emit as write}
""")
        self.module("driver_cli")
        self.module("backend/codegen")
        failures = list(deps.violations(deps.graph(self.root)))
        self.assertEqual(failures, [
            [deps.Edge("hir_facts/fact_query", 1, "bridge"),
             deps.Edge("bridge", 2, "driver_cli")],
            [deps.Edge("hir_facts/fact_query", 1, "bridge"),
             deps.Edge("bridge", 3, "backend/codegen")],
        ])

    def test_sibling_before_root_and_logical_stage1_before_sibling(self):
        self.module("pir/pir_borrow", "import rows\nimport stage1.rows\nimport stage1.llvm_kir_types")
        self.module("rows", "import host_test_runner")
        self.module("host_test_runner")
        self.module("pir/rows")
        self.module("llvm_kir_types")
        graph = deps.graph(self.root)
        self.assertEqual([e.target for e in graph["pir/pir_borrow"]],
                         ["pir/rows", "rows", "llvm_kir_types"])
        self.assertEqual([path[-1].target for path in deps.violations(graph)],
                         ["llvm_kir_types", "host_test_runner"])

    def test_unresolved_edge_cannot_disappear(self):
        self.module("move_flow", "package kova_stage1\nimport stage1.missing")
        with self.assertRaisesRegex(ValueError, r"move_flow.kova: line 2: unresolved"):
            deps.graph(self.root)

    def test_empty_tree_or_no_roots_is_not_a_pass(self):
        with self.assertRaisesRegex(ValueError, "no Kova modules"):
            deps.graph(self.root)
        self.module("driver_cli")
        with self.assertRaisesRegex(ValueError, "no compiler analysis"):
            list(deps.violations(deps.graph(self.root)))


if __name__ == "__main__":
    unittest.main()
