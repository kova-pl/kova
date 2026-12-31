"""Tests for the Core Std manifest and package boundary auditor."""

from __future__ import annotations

import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "audit_std_core_boundaries.py"
MANIFEST = ROOT / "contracts" / "std_core_manifest.json"


class StdCoreBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write_manifest(self):
        target = self.fixture / "contracts" / "std_core_manifest.json"
        target.parent.mkdir(parents=True)
        target.write_text(MANIFEST.read_text(encoding="utf-8"), encoding="utf-8")

    def write(self, relative, source):
        path = self.fixture / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
        return path

    def replace_manifest(self, update):
        path = self.fixture / "contracts" / "std_core_manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        update(manifest)
        path.write_text(json.dumps(manifest), encoding="utf-8")

    def run_audit(self, *arguments):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(self.fixture), *arguments],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def audit_json(self):
        result = self.run_audit("--json")
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            self.fail(
                f"audit did not emit valid JSON: {error}\n"
                f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}"
            )
        return result, report

    def assert_violation(self, report, kind):
        kinds = {violation["kind"] for violation in report["violations"]}
        self.assertIn(kind, kinds, report["violations"])

    def test_config_codecs_depend_on_core_only_for_config(self):
        audit = runpy.run_path(str(SCRIPT))
        packages = set(json.loads(MANIFEST.read_text())["packages"])
        graph = audit["package_graph"](ROOT, packages)
        codecs = {"x.dotenv", "x.toml", "x.yaml"}
        config = {"x.config", "x.config_core"}
        for codec in codecs:
            self.assertEqual(graph[codec] & config, {"x.config_core"}, codec)
        for component in audit["strongly_connected_components"](graph):
            if (config | codecs).intersection(component):
                self.assertEqual(len(component), 1, component)
                self.assertNotIn(component[0], graph[component[0]])

    def test_live_repository_passes_with_json_schema(self):
        live = subprocess.run(
            [sys.executable, str(SCRIPT), "--json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(live.returncode, 0, live.stdout + live.stderr)
        report = json.loads(live.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["schema_version"], 1)
        self.assertIn(report["roots"]["runtime"], {"rt", "runtime"})
        self.assertIn(report["roots"]["compiler"], {"compiler", "stage1"})
        manifest = json.loads(MANIFEST.read_text())
        inventory = report["inventory"]
        total = inventory["top_level_packages"]
        self.assertGreaterEqual(total, 64)
        self.assertEqual(total, len(manifest["packages"]))
        self.assertEqual(inventory["std_packages"] + inventory["x_packages"], total)
        self.assertEqual(sum(inventory["tiers"].values()), total)
        self.assertEqual(report["checks"]["classification"], {"ok": True, "unclassified": []})
        self.assertEqual(manifest["packages"]["std.derive"]["tier"], "STD_EXPERIMENTAL")
        self.assertEqual(manifest["query_files"]["std/derive/derive.kova"], "std.derive")
        for scope in ("std", "x"):
            self.assertEqual(report["inventory"]["keel_files"][scope],
                             len(list((ROOT / scope).rglob("*.kova"))))
        self.assertEqual(report["summary"], {"violations": 0, "warnings": 0})
        self.assertEqual(
            report["checks"]["package_cycles"]["actual"],
            [],
        )
        self.assertEqual(report["checks"]["compiler_boundary"]["x_imports"], [])
        self.assertEqual(report["checks"]["runtime_boundary"]["imports"], [])
        self.assertEqual(len(report["checks"]["internal_opaque"]["imports"]), 19)

    def test_par_is_classified_as_core_concurrency(self):
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(manifest["packages"]["std.par"]["tier"], "TIER1_FREEZE")

    def test_resource_failure_and_policy_contracts(self):
        self.write_manifest()
        self.write("runtime/main.kova", "package rt")
        self.write("compiler/main.kova", "package kova_stage1")
        self.write("std/io/owner.kova", """
            package std.io
            @unique pub struct Owner { handle: i64 }
            pub fn parse_size() -> i64 { return decode() catch { 0 } }
            pub fn read_name() -> String { read() catch { return "" } }
            pub fn read_data() -> []u8 { read() catch { return [] } }
        """)
        self.write("x/resilience/policy.kova", """
            package x.resilience
            pub struct RetryPolicy { pub delay: i64, pub attempts: i64 }
            fn use_policy(mut p: RetryPolicy) -> i64 {
                // ignore p.delay
                let example = "p.delay"
                p.delay = 1
                return p.attempts
            }
        """)
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assertCountEqual([item["kind"] for item in report["violations"]],
                              ["LINT-STD-UNIQUE-DESTROY", "LINT-STD-DEAD-POLICY"] +
                              ["LINT-STD-NO-SILENT-EMPTY"] * 3)

    def test_policy_reads_follow_package_factory_results(self):
        self.write_manifest()
        self.write("runtime/main.kova", "package rt")
        self.write("compiler/main.kova", "package kova_stage1")
        self.write("std/io/access.kova", """
            package std.io
            fn limit() -> i64 { let p = make_policy(); return p.limit }
            fn retries() -> i64 { let p = Builder.build(2); return p.retries }
        """)
        self.write("std/io/factory.kova", """
            package std.io
            struct ReadPolicy { limit: i64, retries: i64 }
            struct Builder {}
            fn make_policy() -> ReadPolicy { return Builder.build(1) }
            impl Builder {
                fn build(n: i64) -> ReadPolicy { return ReadPolicy { limit: 1, retries: n } }
            }
        """)
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, report["violations"])

    def test_unrelated_factory_result_does_not_count_as_policy_read(self):
        self.write_manifest()
        self.write("runtime/main.kova", "package rt")
        self.write("compiler/main.kova", "package kova_stage1")
        self.write("std/io/policy.kova", """
            package std.io
            struct ReadPolicy { limit: i64 }
            struct Other { limit: i64 }
            impl ReadPolicy { fn build() -> ReadPolicy { return ReadPolicy { limit: 1 } } }
            impl Other { fn build() -> Other { return Other { limit: 2 } } }
            fn limit() -> i64 { let p = Other.build(); return p.limit }
        """)
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        violation, = report["violations"]
        self.assertEqual(violation["kind"], "LINT-STD-DEAD-POLICY")
        self.assertIn("ReadPolicy.limit", violation["message"])

    def test_only_decoded_resolv_conf_fields_are_exempt(self):
        self.write_manifest()
        self.write("runtime/main.kova", "package rt")
        self.write("compiler/main.kova", "package kova_stage1")
        self.write("std/net/dns.kova", """
            package std.net
            pub struct DnsResolvConfig {
                pub nameservers: Vec[String], pub search_domains: Vec[String],
                pub ndots: i64, pub timeout_secs: i64, pub attempts: i64,
                pub retry_limit: i64,
            }
        """)
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        violation, = report["violations"]
        self.assertEqual(violation["kind"], "LINT-STD-DEAD-POLICY")
        self.assertIn("DnsResolvConfig.retry_limit", violation["message"])

    def test_policy_reads_are_scoped_to_the_receiver(self):
        self.write_manifest()
        self.write("runtime/main.kova", "package rt")
        self.write("compiler/main.kova", "package kova_stage1")
        self.write("std/io/policy.kova", """
            package std.io
            pub struct ReadPolicy { pub limit: i64, pub retries: i64 }
            pub struct Other { pub limit: i64 }
            fn limit(p: Other) -> i64 { return p.limit }
            impl Other { pub fn get(self) -> i64 { return self.limit } }
            impl ReadPolicy { pub fn attempts(self) -> i64 { return self.retries } }
        """)
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        violation, = report["violations"]
        self.assertEqual(violation["kind"], "LINT-STD-DEAD-POLICY")
        self.assertIn("ReadPolicy.limit", violation["message"])

    def test_named_catch_cannot_hide_an_empty_return(self):
        self.write_manifest()
        self.write("runtime/main.kova", "package rt")
        self.write("compiler/main.kova", "package kova_stage1")
        self.write("std/io/read.kova", """
            package std.io
            pub fn read_name() -> String { return read() catch error { return "" } }
        """)
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        violation, = report["violations"]
        self.assertEqual(violation["kind"], "LINT-STD-NO-SILENT-EMPTY")

    def test_split_cleanup_nested_owner_and_fallible_result(self):
        self.write_manifest()
        self.write("runtime/main.kova", "package rt")
        self.write("compiler/main.kova", "package kova_stage1")
        self.write("std/io/owner.kova", """
            package std.io
            @unique pub struct Owner { ptr: *mut u8 }
            @unique pub struct Parent { child: Owner }
            pub fn parse_size() -> Option[i64] { return None }
            pub fn read_data() -> Result[String, E] { return Err(E.Bad) }
            pub struct Config { pub limit: i64 }
        """)
        self.write("std/io/use.kova", """
            package std.io
            impl Drop for Owner { fn drop(move self) -> void { free(self.ptr) } }
            fn limit(c: Config) -> i64 { return c.limit }
        """)
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, report["violations"])
        self.assertTrue(report["checks"]["std_contracts"]["ok"])

    def test_import_parser_handles_lazy_multiline_comments_and_strings(self):
        source = textwrap.dedent(
            """
            package std.foo

            // import std.comment_line
            /* import std.comment_block /*
               import std.comment_nested
            */
            */
            const STRING = "import std.string_literal"
            const CHAR = 'x'
            fn body() -> i64 {
                let value = (import std.call_argument)
                return value
            }

            import std.good.{ A as B, C }
            lazy import std.lazy_target
            lazy import x.yaml as data
            import std.cross
                . line
            import std.stray . { A,
                B as C }
            """
        )
        fixture = self.write("std/foo/foo.kova", source)
        self.write_manifest()
        self.replace_manifest(
            lambda manifest: manifest["packages"].__setitem__(
                "std.foo",
                {
                    "tier": "TIER1_FREEZE",
                    "target_repo": "kova-pl/kova",
                    "owner": "R08",
                    "allow_internal_opaque": [],
                },
            )
        )
        self.write("x/yaml/yaml.kova", "package x.yaml\n")
        self.write("rt/boot.kova", "package rt\n")
        self.write("stage1/main.kova", "package kova\nimport std.foo\n")

        loaded = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import importlib.util, json, sys; "
                    "spec = importlib.util.spec_from_file_location('auditor', sys.argv[1]); "
                    "auditor = importlib.util.module_from_spec(spec); "
                    "sys.modules[spec.name] = auditor; "
                    "spec.loader.exec_module(auditor); "
                    "print(json.dumps(auditor.imported_packages(__import__('pathlib').Path(sys.argv[2]))))"
                ),
                str(SCRIPT),
                str(fixture),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(loaded.returncode, 0, loaded.stderr)
        self.assertEqual(
            json.loads(loaded.stdout),
            ["std.good", "std.lazy_target", "x.yaml", "std.cross", "std.stray"],
        )

    def test_synthetic_baseline_passes_and_compiler_rename_fallback(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("std/mem/mem.kova", "package std.mem\n")
        self.write("x/yaml/yaml.kova", "package x.yaml\n")
        self.write("rt/boot.kova", "package rt\nimport rt.mem\n")
        self.write("stage1/main.kova", "package kova\nimport std.text\n")
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["roots"]["compiler"], "stage1")

        (self.fixture / "stage1").rename(self.fixture / "compiler")
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["roots"]["compiler"], "compiler")

    def test_synthetic_runtime_rename_fallback(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("rt/boot.kova", "package rt\n")
        self.write("stage1/main.kova", "package kova\nimport std.text\n")
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["roots"]["runtime"], "rt")

        (self.fixture / "rt").rename(self.fixture / "runtime")
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["roots"]["runtime"], "runtime")
        self.assertEqual(report["roots"]["runtime_dirs"], ["runtime"])

    def test_populated_legacy_and_new_runtime_roots_fail_closed(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("rt/boot.kova", "package rt\nimport std.text\n")
        self.write("runtime/live.kova", "package runtime\nimport std.text\n")
        self.write("stage1/main.kova", "package kova\nimport std.text\n")
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "runtime_root_coexistence")
        self.assert_violation(report, "runtime_std_import")
        self.assertEqual(report["roots"]["runtime_dirs"], ["rt", "runtime"])
        self.assertEqual(
            report["checks"]["runtime_boundary"]["imports"],
            [
                {"path": "rt/boot.kova", "imported": "std.text"},
                {"path": "runtime/live.kova", "imported": "std.text"},
            ],
        )

    def test_populated_legacy_and_new_compiler_roots_fail_closed(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("x/yaml/yaml.kova", "package x.yaml\n")
        self.write("rt/boot.kova", "package rt\n")
        self.write("stage1/main.kova", "package kova\nimport x.yaml\n")
        self.write("compiler/live.kova", "package compiler\nimport x.yaml\n")
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "compiler_root_coexistence")
        self.assert_violation(report, "compiler_x_import")
        self.assertEqual(report["roots"]["compiler_dirs"], ["compiler", "stage1"])
        self.assertEqual(
            report["checks"]["compiler_boundary"]["x_imports"],
            [
                {"path": "compiler/live.kova", "imported": "x.yaml"},
                {"path": "stage1/main.kova", "imported": "x.yaml"},
            ],
        )

    def test_empty_legacy_directory_is_ignored(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("runtime/boot.kova", "package rt\n")
        self.write("compiler/main.kova", "package kova\nimport std.text\n")
        (self.fixture / "rt").mkdir()
        (self.fixture / "stage1").mkdir()
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["roots"]["runtime_dirs"], ["runtime"])
        self.assertEqual(report["roots"]["compiler_dirs"], ["compiler"])

    def test_singleton_self_import_fails_closed(self):
        self.write_manifest()
        self.write("std/foo/foo.kova", "package std.foo\nimport std.foo\n")
        self.write("rt/boot.kova", "package rt\n")
        self.write("stage1/main.kova", "package kova\n")
        self.replace_manifest(
            lambda manifest: manifest["packages"].__setitem__(
                "std.foo",
                {
                    "tier": "TIER1_FREEZE",
                    "target_repo": "kova-pl/kova",
                    "owner": "R08",
                    "allow_internal_opaque": [],
                },
            )
        )
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "new_scc_cycle")
        self.assertIn(["std.foo"], report["checks"]["package_cycles"]["new"])

    def test_nested_module_self_import_fails_closed(self):
        self.write_manifest()
        self.write("std/foo/foo.kova", "package std.foo\n")
        self.write(
            "std/foo/parser.kova",
            "package std.foo.parser\nimport std.foo.parser\n",
        )
        self.write("rt/boot.kova", "package rt\n")
        self.write("stage1/main.kova", "package kova\n")
        self.replace_manifest(
            lambda manifest: manifest["packages"].__setitem__(
                "std.foo",
                {
                    "tier": "TIER1_FREEZE",
                    "target_repo": "kova-pl/kova",
                    "owner": "R08",
                    "allow_internal_opaque": [],
                },
            )
        )
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "new_scc_cycle")
        self.assertIn(["std.foo"], report["checks"]["package_cycles"]["new"])

    def test_intra_package_submodule_import_is_not_a_self_edge(self):
        self.write_manifest()
        self.write("std/foo/foo.kova", "package std.foo\n")
        self.write(
            "std/foo/parser.kova",
            "package std.foo.parser\nimport std.foo.lexer\n",
        )
        self.write("std/foo/lexer.kova", "package std.foo.lexer\n")
        self.write("rt/boot.kova", "package rt\n")
        self.write("stage1/main.kova", "package kova\n")
        self.replace_manifest(
            lambda manifest: manifest["packages"].__setitem__(
                "std.foo",
                {
                    "tier": "TIER1_FREEZE",
                    "target_repo": "kova-pl/kova",
                    "owner": "R08",
                    "allow_internal_opaque": [],
                },
            )
        )
        result, report = self.audit_json()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["checks"]["package_cycles"]["new"], [])

    def test_unclassified_package_fails_closed(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("std/foo/foo.kova", "package std.foo\n")
        self.write("rt/boot.kova", "package rt\n")
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(report["ok"])
        self.assert_violation(report, "unclassified_package")
        self.assertEqual(report["checks"]["classification"]["unclassified"], ["std.foo"])

    def test_runtime_import_of_std_text_fails(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("rt/boot.kova", "package rt\nimport std.text\n")
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "runtime_std_import")
        self.assertEqual(
            report["checks"]["runtime_boundary"]["imports"],
            [{"path": "rt/boot.kova", "imported": "std.text"}],
        )

    def test_compiler_import_of_x_yaml_fails(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("x/yaml/yaml.kova", "package x.yaml\n")
        self.write("compiler/main.kova", "package kova\nimport x.yaml\n")
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "compiler_x_import")
        self.assertEqual(
            report["checks"]["compiler_boundary"]["x_imports"],
            [{"path": "compiler/main.kova", "imported": "x.yaml"}],
        )

    def test_new_internal_opaque_import_fails(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\n")
        self.write("rt/boot.kova", "package rt\n")
        self.write("compiler/main.kova", "package kova\n")
        self.replace_manifest(
            lambda manifest: manifest["packages"].__setitem__(
                "std.foo",
                {
                    "tier": "TIER1_FREEZE",
                    "target_repo": "kova-pl/kova",
                    "owner": "R08",
                    "allow_internal_opaque": [],
                },
            )
        )
        for statement in (
            "import std.internal.opaque",
            "import internal.opaque",
            "import std.internal.opaque.secret",
            "lazy import std.internal.opaque.secret",
            "import internal.opaque.secret",
            "lazy import internal.opaque.secret",
        ):
            with self.subTest(statement=statement):
                self.write("std/foo/foo.kova", f"package std.foo\n{statement}\n")
                result, report = self.audit_json()
                self.assertNotEqual(result.returncode, 0)
                self.assert_violation(report, "internal_opaque_import")
                self.assertEqual(
                    report["checks"]["internal_opaque"]["imports"],
                    [{"path": "std/foo/foo.kova", "package": "std.foo"}],
                )

    def test_nested_import_cycle_uses_declared_packages(self):
        audit = runpy.run_path(str(SCRIPT))
        self.write("std/foo/a.kova", "package std.foo.a\nimport std.bar\n")
        self.write("std/foo/b.kova", "package std.foo.b\n")
        self.write("std/bar/bar.kova", "package std.bar\nimport std.foo.b\n")

        def cycles():
            graph = audit["package_graph"](self.fixture, {"std.foo", "std.bar"})
            return [c for c in audit["strongly_connected_components"](graph) if len(c) > 1]

        self.assertEqual(cycles(), [])
        self.write("std/foo/b.kova", "package std.foo.b\nimport std.foo.a\n")
        self.assertEqual(cycles(), [["std.bar", "std.foo.a", "std.foo.b"]])

    def test_new_scc_cycle_fails(self):
        self.write_manifest()
        self.write("std/foo/foo.kova", "package std.foo\nimport std.bar\n")
        self.write("std/bar/bar.kova", "package std.bar\nimport std.foo\n")
        self.write("rt/boot.kova", "package rt\n")

        def classify(manifest):
            for package in ("std.foo", "std.bar"):
                manifest["packages"][package] = {
                    "tier": "TIER1_FREEZE",
                    "target_repo": "kova-pl/kova",
                    "owner": "R08",
                    "allow_internal_opaque": [],
                }

        self.replace_manifest(classify)
        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "new_scc_cycle")
        self.assertEqual(
            report["checks"]["package_cycles"]["new"], [["std.bar", "std.foo"]]
        )

    def test_retired_core_root_and_imports_fail(self):
        self.write_manifest()
        self.write("std/text/text.kova", "package std.text\nimport core.obs.events\n")
        self.write("std/iter/generic/core.kova", "package std.iter.generic\n")
        self.write("std/iter/generic/adapters.kova", "package std.iter.generic\nimport core\n")
        self.write("core/legacy.kova", "package core.legacy\n")
        self.write("runtime/boot.kova", "package rt\n")
        self.write("compiler/main.kova", "package kova_stage1\n")

        result, report = self.audit_json()
        self.assertNotEqual(result.returncode, 0)
        self.assert_violation(report, "legacy_core_root")
        self.assert_violation(report, "legacy_core_import")
        self.assertEqual(
            report["checks"]["core_retirement"]["imports"],
            [{"path": "std/text/text.kova", "package": "std.text", "imported": "core.obs.events"}],
        )


if __name__ == "__main__":
    unittest.main()
