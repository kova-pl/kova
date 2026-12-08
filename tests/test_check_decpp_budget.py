"""Contract tests for the De-C++ C++ retirement budget guard."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_decpp_budget.py"
sys.path.insert(0, str(SCRIPT.parent))

import check_decpp_budget as budget  # noqa: E402


class BudgetCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.write("compiler/backend/llvm/bridge/llvm_bridge.h", "#pragma once\n")
        self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", '#include "llvm_bridge.h"\n')

    def write(self, relative: str, content: str | bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
        return path

    def run_cli(self, *arguments: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *arguments],
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )


class ReportTests(BudgetCase):
    def test_report_counts_cpp_and_hpp_by_directory(self) -> None:
        self.write("src/frontend/parser.cpp", "one\r\n\r\ntwo\n")
        self.write("src/frontend/parser.hpp", "h1\nh2")
        self.write("tests/dwu/probe.cpp", "probe\n")
        self.write("src/frontend/ignore.h", "ignored by report\n")
        self.write("native/other/ignored.cpp", "ignored by report? no\n")
        report = budget.build_report(self.root)
        self.assertEqual(report["mode"], "report")
        self.assertTrue(report["passed"])
        self.assertEqual(report["summary"]["cpp_files"], 4)
        self.assertEqual(report["summary"]["hpp_files"], 1)
        self.assertEqual(report["directories"]["src/frontend"]["cpp_files"], 1)
        self.assertEqual(report["directories"]["src/frontend"]["hpp_files"], 1)
        self.assertEqual(report["directories"]["src/frontend"]["total_lines"], 5)
        self.assertEqual(report["directories"]["src/frontend"]["nonempty_lines"], 4)
        self.assertEqual(report["directories"]["tests/dwu"]["total_lines"], 1)
        self.assertEqual(report["directories"]["native/other"]["cpp_files"], 1)

    def test_report_is_deterministic_and_json_parseable(self) -> None:
        self.write("src/sema/checker.cpp", "line\n" * 2501)
        first = self.run_cli("--root", str(self.root), "--report")
        second = self.run_cli("--root", str(self.root), "--report")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        report = json.loads(first.stdout)
        self.assertEqual(report["mode"], "report")
        self.assertGreater(report["summary"]["total_lines"], 2500)
        self.assertTrue(report["passed"])

    def test_report_resolves_root_against_caller_and_ignores_generated_dirs(self) -> None:
        self.write("build/generated.cpp", "generated\n")
        self.write("cmake-build-debug/generated.cpp", "generated\n")
        self.write("build-unified/CMakeCache.txt", "")
        self.write("build-unified/CMakeFiles/generated.cpp", "generated\n")
        self.write("build-source/source.cpp", "source\n")
        self.write("generated/generated.cpp", "generated\n")
        self.write("third_party/library.cpp", "vendor\n")
        result = self.run_cli("--root", ".", "--report", cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["root"], str(self.root.resolve()))
        self.assertNotIn("build", report["directories"])
        self.assertNotIn("build-unified/CMakeFiles", report["directories"])
        self.assertIn("build-source", report["directories"])
        self.assertNotIn("third_party", report["directories"])
        strict = budget.build_report(self.root, strict=True)
        self.assertEqual([item["path"] for item in strict["violations"]], ["build-source/source.cpp"])

    def test_missing_root_fails_with_json_and_nonzero_status(self) -> None:
        result = self.run_cli("--root", str(self.root / "missing"), "--report")
        self.assertEqual(result.returncode, 2)
        report = json.loads(result.stdout)
        self.assertFalse(report["passed"])
        self.assertEqual(report["error"]["type"], "invalid_input")

    def test_missing_bridge_directory_is_an_input_error_for_bridge_mode(self) -> None:
        bridge = self.root / "compiler" / "backend" / "llvm" / "bridge"
        bridge.rename(self.root / "compiler" / "backend" / "llvm" / "renamed")
        with self.assertRaisesRegex(budget.BudgetInputError, "budget directory is missing"):
            budget.check_bridge(self.root)

    def test_symlinked_inputs_are_rejected(self) -> None:
        with TemporaryDirectory(prefix="decpp-outside-") as outside:
            target = Path(outside) / "escape.cpp"
            target.write_text("int escape;\n", encoding="utf-8")
            link = self.root / "src" / "linked" / "escape.cpp"
            link.parent.mkdir(parents=True)
            link.symlink_to(target)
            with self.assertRaisesRegex(budget.BudgetInputError, "regular file"):
                budget.build_report(self.root)


class BridgeBudgetTests(BudgetCase):
    def test_bridge_line_limit_exact_boundary(self) -> None:
        for loc, expected in ((2499, True), (2500, True), (2501, False)):
            with self.subTest(loc=loc):
                self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", "// unit\n" * loc)
                bridge = budget.check_bridge(self.root)
                header_lines = 1
                self.assertEqual(bridge["cpp_lines"], header_lines + loc)
                self.assertEqual(bridge["limit"], 2500)
                passed = header_lines + loc <= 2500
                self.assertEqual(bridge["passed"], passed)
                if not passed:
                    self.assertEqual(bridge["violations"][-1]["kind"], "bridge-budget")

    def test_bridge_counts_empty_blank_crlf_and_unterminated_final_line(self) -> None:
        self.write("compiler/backend/llvm/bridge/llvm_bridge.h", b"")
        self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", b"int a;\r\n\r\nint b;")
        bridge = budget.check_bridge(self.root)
        self.assertEqual(bridge["cpp_lines"], 3)
        self.assertEqual(bridge["nonempty_lines"], 2)

    def test_markdown_and_non_cpp_files_are_not_counted(self) -> None:
        self.write("compiler/backend/llvm/bridge/RESPONSIBILITY_LEDGER.md", "doc\n" * 3000)
        self.write("compiler/backend/llvm/bridge/notes.txt", "text\n" * 3000)
        bridge = budget.check_bridge(self.root)
        self.assertLessEqual(bridge["cpp_lines"], 2500)
        self.assertTrue(bridge["passed"])
        self.assertNotIn("RESPONSIBILITY_LEDGER.md", [f["path"] for f in bridge["files"]])

    def test_bridge_references_ignore_comments_and_literals(self) -> None:
        self.write(
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            '#include "llvm_bridge.h"\n'
            '#include "keel/codegen/kir_backend.h"\n'
            '#include "../../src/frontend/ast.hpp"\n'
            '// #include "../../src/sema/checker.hpp"\n'
            '/* #include "../../src/ir/ir.hpp" */\n'
            'const char *hint = "#include \\"../../src/obs/obs_client.cpp\\"";\n',
        )
        bridge = budget.check_bridge(self.root)
        tokens = [reference["token"] for reference in bridge["references"]]
        self.assertIn("llvm_bridge.h", tokens)
        self.assertIn("keel/codegen/kir_backend.h", tokens)
        violations = [reference["token"] for reference in bridge["violations"]]
        self.assertEqual(violations, ["../../src/frontend/ast.hpp"])
        self.assertFalse(bridge["passed"])

    def test_bridge_splices_references_and_preserves_physical_line_numbers(self) -> None:
        self.write(
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            "// ignored reference \\\n"
            "#include <keel/sema/types.hpp>\n"
            "#inc\\\r\n"
            "lude \\\r\n"
            '    "keel/frontend/ast.hpp"\r\n'
            "export import \\\n"
            "    <keel/obs/api.hpp>;\n"
            '#include "llvm_bridge.h"\n',
        )
        result = self.run_cli("--root", str(self.root), "--check-bridge")
        self.assertEqual(result.returncode, 1, result.stderr)
        bridge = json.loads(result.stdout)["bridge"]
        self.assertEqual(bridge["total_lines"], 9)
        self.assertEqual(
            [(ref["line"], ref["token"], ref["forbidden"]) for ref in bridge["references"]],
            [
                (3, "keel/frontend/ast.hpp", True),
                (6, "keel/obs/api.hpp", True),
                (8, "llvm_bridge.h", False),
            ],
        )

    def test_bridge_normalizes_reference_paths_for_matching(self) -> None:
        self.write(
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            '#include "../../include/keel/./frontend/ast.hpp"\n'
            '#import "../../include\\keel//temp/../sema/type.hpp"\n'
            '#include "../../include/keel/frontend/../runtime/rt_core.h"\n'
            '#include "../../include/keel/./frontend_extra/ast.hpp"\n',
        )
        bridge = budget.check_bridge(self.root)
        self.assertEqual(
            [ref["token"] for ref in bridge["violations"]],
            [
                "../../include/keel/./frontend/ast.hpp",
                "../../include/keel//temp/../sema/type.hpp",
            ],
        )
        self.assertEqual([ref["forbidden"] for ref in bridge["references"]],
                         [True, True, False, False])

    def test_bridge_ignores_import_examples_in_other_directives(self) -> None:
        self.write(
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            '#define EXAMPLE "import <keel/frontend/ast.hpp>;"\n'
            "#define import <keel/frontend/ast.hpp>\n"
            '#include/**/"llvm_bridge.h"\n',
        )
        bridge = budget.check_bridge(self.root)
        self.assertEqual([ref["token"] for ref in bridge["references"]], ["llvm_bridge.h"])
        self.assertTrue(bridge["passed"])

    def test_bridge_rejects_all_retired_source_trees(self) -> None:
        for tree in ("frontend", "sema", "ir", "comptime", "build", "driver", "obs"):
            with self.subTest(tree=tree):
                self.write(
                    "compiler/backend/llvm/bridge/llvm_bridge.cpp",
                    f'#include "../../src/{tree}/header.hpp"\n',
                )
                bridge = budget.check_bridge(self.root)
                self.assertFalse(bridge["passed"])
                self.assertEqual(len(bridge["violations"]), 1)

    def test_bridge_rejects_cxx20_imports_of_retired_trees(self) -> None:
        self.write(
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            'import "../../src/driver/driver.hpp";\n'
            'import <keel/sema/type.hpp>;\n'
            'import "../../src/driver_extra/driver.hpp";\n',
        )
        bridge = budget.check_bridge(self.root)
        self.assertEqual(
            [reference["token"] for reference in bridge["violations"]],
            ["../../src/driver/driver.hpp", "keel/sema/type.hpp"],
        )
        self.assertFalse(bridge["passed"])

    def test_bridge_reference_tree_match_is_case_sensitive(self) -> None:
        self.write(
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            '#include "../../SRC/frontend/ast.hpp"\n'
            '#include "../../src/Frontend/ast.hpp"\n',
        )
        bridge = budget.check_bridge(self.root)
        self.assertEqual(bridge["references"][1]["forbidden"], False)
        self.assertTrue(bridge["passed"])

    def test_bridge_scope_is_exact(self) -> None:
        self.write("compiler/backend/llvm/bridge_extra/copy.cpp", "// unit\n" * 2600)
        bridge = budget.check_bridge(self.root)
        self.assertTrue(bridge["passed"])

    def test_sibling_of_retired_reference_does_not_match(self) -> None:
        self.write(
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            '#include "../../src/frontend_extra/ast.hpp"\n',
        )
        bridge = budget.check_bridge(self.root)
        self.assertTrue(bridge["passed"])
        self.assertEqual(bridge["violations"], [])

    def test_bridge_cli_entrypoint(self) -> None:
        self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", "// unit\n" * 2501)
        result = self.run_cli("--root", str(self.root), "--check-bridge")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "check_bridge")
        self.assertFalse(report["passed"])
        self.assertEqual(report["bridge"]["limit"], 2500)


class StrictBackflowTests(BudgetCase):
    def test_strict_accepts_clean_tree(self) -> None:
        report = budget.build_report(self.root, mode="strict")
        self.assertTrue(report["passed"])
        self.assertEqual(report["backflow"]["violations"], [])

    def test_strict_allows_only_c_header_suffixes_in_runtime_directories(self) -> None:
        directories = ("runtime/abi/include/keel/runtime", "sdk/runtime", "runtime/native")
        for directory in directories:
            self.write(f"{directory}/rt_core.h", "#pragma once\n")
            self.write(f"{directory}/detail/runtime.INC", "int c_value;\n")
        report = budget.build_report(self.root, mode="strict")
        self.assertTrue(report["passed"])
        self.assertEqual(report["backflow"]["c_header_directories"], list(directories))
        self.assertEqual(report["backflow"]["c_header_suffixes"], [".h", ".inc"])

        forbidden = []
        for directory in directories:
            forbidden.extend((
                f"{directory}/accidental.hpp",
                f"{directory}/rt_core.h.bak",
                f"{directory}_extra/rt_core.h",
            ))
        for path in forbidden:
            self.write(path, "#pragma once\n")
        backflow = budget.check_backflow(self.root)
        self.assertFalse(backflow["passed"])
        self.assertEqual(
            [violation["path"] for violation in backflow["violations"]], sorted(forbidden)
        )

    def test_strict_rejects_cpp_and_hpp_in_each_retired_tree(self) -> None:
        for tree in ("frontend", "sema", "ir", "comptime", "build", "driver", "obs"):
            with self.subTest(tree=tree):
                self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", '#include "llvm_bridge.h"\n')
                for sibling in ("frontend", "sema", "ir", "comptime", "build", "driver", "obs"):
                    for suffix in ("cpp", "hpp"):
                        (self.root / "src" / sibling / f"new.{suffix}").unlink(missing_ok=True)
                self.write(f"src/{tree}/new.cpp", "int value;\n")
                self.write(f"src/{tree}/new.hpp", "#pragma once\n")
                report = budget.build_report(self.root, mode="strict")
                self.assertFalse(report["passed"])
                paths = [violation["path"] for violation in report["backflow"]["violations"]]
                self.assertEqual(paths, [f"src/{tree}/new.cpp", f"src/{tree}/new.hpp"])

    def test_strict_rejects_tests_cpp_and_hpp(self) -> None:
        self.write("tests/new_test.cpp", "int test;\n")
        self.write("tests/new_test.hpp", "#pragma once\n")
        report = budget.build_report(self.root, mode="strict")
        self.assertFalse(report["passed"])
        self.assertEqual(
            [violation["kind"] for violation in report["backflow"]["violations"]],
            ["tests-cpp", "tests-cpp"],
        )

    def test_strict_rejects_adjacent_cpp_suffixes_and_root_headers(self) -> None:
        cases = (
            ("tests/legacy.cc", "tests-cpp-adjacent"),
            ("src/frontend/legacy.hxx", "retired-cpp-adjacent"),
            ("src/frontend/legacy.inc", "retired-cpp-adjacent"),
            ("runtime/native/stray.cxx", "unexpected-cpp-adjacent"),
            ("stray.h", "unexpected-cpp-adjacent"),
            ("runtime/native/stray.C", "unexpected-cpp"),
        )
        for relative, kind in cases:
            with self.subTest(relative=relative):
                for existing in (case[0] for case in cases):
                    (self.root / existing).unlink(missing_ok=True)
                self.write(relative, "int value;\n")
                report = budget.build_report(self.root, mode="strict")
                self.assertFalse(report["passed"])
                self.assertEqual(
                    [violation["kind"] for violation in report["backflow"]["violations"]],
                    [kind],
                )

    def test_strict_rejects_unexpected_cpp_outside_bridge_or_shim(self) -> None:
        self.write("runtime/native/accidental.cpp", "int value;\n")
        self.write("src/shim/sibling.cpp", "int allowed;\n")
        report = budget.build_report(self.root, mode="strict")
        self.assertFalse(report["passed"])
        self.assertEqual(report["backflow"]["violations"][0]["kind"], "unexpected-cpp")

    def test_strict_one_shot_allows_exactly_an_allowed_shim_file(self) -> None:
        self.write("src/shim/llvm_lld_shim.cpp", "int shim;\n")
        report = budget.build_report(self.root, mode="strict")
        self.assertTrue(report["passed"])

    def test_strict_near_match_does_not_inherit_directory_allowlist(self) -> None:
        self.write("src/shim_extra/escaped.cpp", "int escape;\n")
        report = budget.build_report(self.root, mode="strict")
        self.assertFalse(report["passed"])
        self.assertEqual(report["backflow"]["violations"][0]["kind"], "unexpected-cpp")

    def test_report_ignores_headers_that_strict_rejects(self) -> None:
        self.write("src/frontend/new.h", "report scope only\n")
        report = budget.build_report(self.root)
        self.assertTrue(report["passed"])
        self.assertNotIn("src/frontend", report["directories"])
        strict = budget.build_report(self.root, mode="strict")
        self.assertFalse(strict["passed"])
        self.assertEqual(strict["backflow"]["violations"][0]["kind"], "retired-cpp-adjacent")
        self.write("src/frontend/new.hpp", "#pragma once\n")
        strict = budget.build_report(self.root, mode="strict")
        self.assertEqual(
            [violation["path"] for violation in strict["backflow"]["violations"]],
            ["src/frontend/new.h", "src/frontend/new.hpp"],
        )

    def test_strict_allowlist_is_an_exact_file_not_a_prefix(self) -> None:
        self.write("src/shim/llvm_lld_shim.cpp.bak", "int backup;\n")
        self.write("src/shim/LLVM_LLD_SHIM.cpp", "int case_variant;\n")
        report = budget.build_report(self.root, mode="strict")
        self.assertFalse(report["passed"])
        self.assertEqual(
            [violation["path"] for violation in report["backflow"]["violations"]],
            ["src/shim/LLVM_LLD_SHIM.cpp", "src/shim/llvm_lld_shim.cpp.bak"],
        )

    def test_strict_allowlist_does_not_cover_sibling_extensions(self) -> None:
        self.write("src/shim/llvm_lld_shim.h", "#pragma once\n")
        report = budget.build_report(self.root, mode="strict")
        self.assertFalse(report["passed"])
        self.assertEqual(report["backflow"]["violations"][0]["kind"], "unexpected-cpp-adjacent")

    def test_strict_violation_exits_one_with_json(self) -> None:
        self.write("tests/legacy.cpp", "int test;\n")
        result = self.run_cli("--root", str(self.root), "--strict")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "strict")
        self.assertFalse(report["passed"])
        self.assertTrue(report["strict"])


if __name__ == "__main__":
    unittest.main()
