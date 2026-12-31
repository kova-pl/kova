#!/usr/bin/env python3
"""Targeted regression tests for Tier B-1:
- Modular split of kova_hir_check_const_eval, kova_hir_lower, kova_query_build_cas
- Semantic index (HirMethodIndex + HirImplCoherenceIndex) parity and scaling
- Single-source stage1_version_shared() consistency
- Non-mutating explicit test_package routing (no keel_rt_set_env("KOVA_TEST_PACKAGE"))
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
KOVA_BIN = os.environ.get("KOVA_BIN", "")


def _read(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


class B1ModularSplitContractsTest(unittest.TestCase):
    def test_split_modules_exist_and_own_extracted_logic(self) -> None:
        const_eval = _read("compiler/kova_hir_check_const_eval.kova")
        hir_check = _read("compiler/kova_hir_check.kova")
        self.assertIn("pub fn hir_eval_const_fn_globals(", const_eval)
        self.assertIn("pub fn ct_check_purity(", const_eval)
        self.assertNotIn("fn hir_eval_const_fn_globals(", hir_check)
        self.assertIn("import kova_hir_check_const_eval.", hir_check)

        hir_lower = _read("compiler/kova_hir_lower.kova")
        hir_borrow = _read("compiler/kova_hir_borrow.kova")
        self.assertIn("fn lower_package_tokens_with_file_origins(", hir_lower)
        self.assertIn("pub fn hir_validate_unsafe_policy(", hir_lower)
        self.assertIn("hir.module.test_package = target.test_package", hir_lower)
        self.assertNotIn("fn lower_package_tokens_with_file_origins(", hir_borrow)
        self.assertNotIn("pub fn hir_validate_unsafe_policy(", hir_borrow)

        qbuild_cas = _read("compiler/kova_query_build_cas.kova")
        qbuild = _read("compiler/kova_query_build.kova")
        self.assertIn("fn qbuild_shard_cache_key_ext(", qbuild_cas)
        self.assertIn("fn qbuild_lower_pkg_cb(", qbuild_cas)
        self.assertIn("fn qbuild_check_abi(", qbuild_cas)
        self.assertNotIn("fn qbuild_shard_cache_key_ext(", qbuild)
        self.assertIn("import kova_query_build_cas", qbuild)

    def test_semantic_index_structures_present(self) -> None:
        pool = _read("compiler/kova_hir_pool.kova")
        self.assertIn("pub fn find_sym(self, text: String) -> SymId", pool)
        self.assertIn('pub test_package: String = ""', pool)

        model = _read("compiler/kova_hir_model.kova")
        self.assertIn("struct HirMethodIndex", model)
        self.assertIn("pub fn invalidate_method_index(self)", model)
        self.assertIn("self.ensure_method_index()", model)
        self.assertNotIn("while i < self.funcs.len()", model.split("pub fn lookup_method_target(", 1)[1].split("\n    }", 1)[0])

        resolve = _read("compiler/kova_hir_resolve.kova")
        self.assertIn("struct HirImplCoherenceIndex", resolve)
        self.assertIn("hir_impl_coherence_find_overlap(", resolve)
        self.assertIn("subst.clear()", resolve)
        self.assertNotIn("while si < seen_impl_heads.len()", resolve)
        self.assertGreaterEqual(resolve.count("hir.invalidate_method_index()"), 2)

        xpkg = _read("compiler/kova_hir_mono_xpkg.kova")
        self.assertIn("dst.invalidate_method_index()", xpkg)
        self.assertIn("hir.invalidate_method_index()", xpkg)

    def test_version_single_source_and_no_test_env_mutation(self) -> None:
        runtime_abi = _read("compiler/runtime_abi.kova")
        kova_s1 = _read("compiler/kova_s1.kova")
        driver_lsp = _read("compiler/driver_lsp.kova")
        self.assertIn('pub fn stage1_version_shared() -> String { return "', runtime_abi)
        self.assertIn("fn stage1_version() -> String { return stage1_version_shared() }", kova_s1)
        self.assertIn("stage1_version_shared()", driver_lsp)

        qbuild = _read("compiler/kova_query_build.kova")
        self.assertNotIn('keel_rt_set_env("KOVA_TEST_PACKAGE"', qbuild)
        self.assertIn("db.set_test_package(", qbuild)

        qcache = _read("compiler/kova_query_cache.kova")
        self.assertIn("pub fn cache_pkg_stem_for_test(", qcache)
        self.assertIn("fn cache_pkg_identity_stem(pkg_name: String, test_package: String)", qcache)
        self.assertIn("cache_pkg_stem_for_test(pkg_name, 0, test_package)", qcache)
        self.assertIn("cache_pkg_identity_stem(pkg.pkg_name, db.config().target.test_package)", qcache)
        self.assertIn("cache_pkg_identity_stem(rec.pkg_name, db.config().target.test_package)", qcache)
        qdag = _read("compiler/kova_query_dag.kova")
        self.assertIn("shared.target_layout.test_package,", qdag)
        derive = _read("compiler/kova_hir_derive.kova")
        self.assertIn("hir.module.test_package", derive)


@unittest.skipUnless(KOVA_BIN and Path(KOVA_BIN).is_file(), "KOVA_BIN not provided")
class B1LiveCompilerTest(unittest.TestCase):
    def _run(self, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [KOVA_BIN, *args],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            timeout=180,
        )

    def test_version_matches_cmake(self) -> None:
        cmake = _read("CMakeLists.txt")
        m = re.search(r"project\(\s*kova\s+VERSION\s+([0-9]+\.[0-9]+\.[0-9]+)", cmake)
        self.assertIsNotNone(m)
        expected = m.group(1)
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run(["--version"], Path(tmp))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(expected, proc.stdout)

    def test_semantic_index_scaling_and_coherence_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "app"
            root.mkdir()
            (root / "mod.kova").write_text('Mod { name: "b1_idx", version: "0.1.0" }\n', encoding="utf-8")
            lines = [
                "trait Score { fn score(self) -> i64 }",
                "trait Tag { fn tag(self) -> i64 }",
            ]
            # 60 structs * 2 trait impls + 2 inherent methods = 120 trait impls & 240 methods.
            sum_parts = []
            for i in range(60):
                lines.append(f"struct S{i} {{ v: i64 }}")
                lines.append(f"impl S{i} {{ pub fn inc(self) -> i64 {{ return self.v + {i} }} }}")
                lines.append(f"impl Score for S{i} {{ fn score(self) -> i64 {{ return self.v + {i * 2} }} }}")
                lines.append(f"impl Tag for S{i} {{ fn tag(self) -> i64 {{ return {i} }} }}")
                sum_parts.append(f"(S{i} {{ v: 1 }}).inc() + (S{i} {{ v: 1 }}).score() + (S{i} {{ v: 1 }}).tag()")
            lines.append("fn main() -> i64 {")
            lines.append("    let mut acc: i64 = 0")
            for part in sum_parts:
                lines.append(f"    acc = acc + ({part})")
            lines.append("    if acc != 7200 { return 1 }")
            lines.append("    return 0")
            lines.append("}")
            (root / "main.kova").write_text("\n".join(lines) + "\n", encoding="utf-8")

            proc = self._run(["run", str(root)], Path(tmp))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            # Negative parity: duplicate concrete trait impl must still report E0721.
            bad = Path(tmp) / "dup"
            bad.mkdir()
            (bad / "mod.kova").write_text('Mod { name: "b1_dup", version: "0.1.0" }\n', encoding="utf-8")
            (bad / "main.kova").write_text(
                "\n".join([
                    "trait Dup { fn get(self) -> i64 }",
                    "struct A { x: i64 }",
                    "impl Dup for A { fn get(self) -> i64 { return 1 } }",
                    "impl Dup for A { fn get(self) -> i64 { return 2 } }",
                    "fn main() -> i64 { return 0 }",
                ]) + "\n",
                encoding="utf-8",
            )
            bad_proc = self._run(["check", str(bad)], Path(tmp))
            self.assertNotEqual(bad_proc.returncode, 0)
            self.assertIn("E0721", bad_proc.stdout + bad_proc.stderr)

            # Negative parity: blanket impl overlapping concrete impl must still report E0721.
            blanket = Path(tmp) / "blanket"
            blanket.mkdir()
            (blanket / "mod.kova").write_text('Mod { name: "b1_blanket", version: "0.1.0" }\n', encoding="utf-8")
            (blanket / "main.kova").write_text(
                "\n".join([
                    "trait Ov { fn get(self) -> i64 }",
                    "struct Boxed { x: i64 }",
                    "impl Ov for Boxed { fn get(self) -> i64 { return 1 } }",
                    "impl[T] Ov for T { fn get(self) -> i64 { return 2 } }",
                    "fn main() -> i64 { return 0 }",
                ]) + "\n",
                encoding="utf-8",
            )
            blanket_proc = self._run(["check", str(blanket)], Path(tmp))
            self.assertNotEqual(blanket_proc.returncode, 0)
            self.assertIn("E0721", blanket_proc.stdout + blanket_proc.stderr)


if __name__ == "__main__":
    unittest.main()
