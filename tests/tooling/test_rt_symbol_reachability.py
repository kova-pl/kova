"""Offline fixtures for the De-C runtime reachability and provider audit."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/audit_rt_symbol_reachability.py"
sys.path.insert(0, str(SCRIPT.parent))
import audit_rt_symbol_reachability as audit


class AuditFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, path, content):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
        return path

    def run_json(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            status = audit.main(["--json", *map(str, arguments)], root=self.root)
        return status, json.loads(output.getvalue())


class ReachabilityTests(AuditFixture):
    def test_all_buckets_and_kova_exports(self):
        self.write("src/runtime/rt_sched.c", """
            void keel_rt_sched_seed(void) {}
            unsigned kova_rt_sched_shared(unsigned n, void (*callback)(int)) { return n; }
            extern void keel_sched_new(void) {}
            void keel_sched_idle(void) {}
            void keel_sched_declared(void);
            static void keel_sched_static(void) {}
            /* void keel_sched_commented(void) {} */
        """)
        self.write("src/runtime/rt_mem_arena.c", """
            int epoch;
            extern struct arena *keel_mem_imported;
            struct arena;
            KEEL_WASM_ABI void borrow_ref(void) {}
        """)
        self.write("rt/sched/c_abi_exports.keel", """
            @export(symbol: "keel_sched_new")
            fn sched_new() -> void {}
            pub extern "C" fn kova_rt_sched_shared(n: i32) -> i32 { return n }
            extern "C" fn imported_only() -> i32
            // @export("commented")
            // fn commented() {}
        """)
        self.write("rt/c_abi_exports.keel", '@export("keel_obs_wire_crc32")\nfn crc() -> u32 { 0 }\n')
        self.write("std/sync/use.keel", """
            extern "C" fn keel_rt_sched_seed() -> void
            extern "C" fn keel_sched_idle() -> void
            fn use() -> void {
                // keel_rt_sched_seed()
                let example = "keel_sched_idle()"
                unsafe { kova_rt_sched_shared(1) }
                unsafe { keel_sched_new() }
                unsafe { keel_sched_idle_suffix() }
            }
        """)
        self.write("tests/runtime/symbols.keel", "fn test() -> void { let read = epoch }")
        self.write("stage1/lowering.keel", 'const CALL: String = "call void @borrow_ref("')
        seed = self.write("seed.txt", """
            _keel_rt_sched_seed U
            U kova_rt_sched_shared
            keel_sched_new T 04 00
            # ignored
        """)
        status, report = self.run_json("--audit-reachability", "--seed-symbols-file", seed)
        self.assertEqual(status, 0)
        expected = {
            "keel_rt_sched_seed": "seed_only",
            "kova_rt_sched_shared": "shared",
            "keel_sched_new": "production_only",
            "keel_sched_idle": "unreferenced_or_internal",
            "epoch": "production_only",
            "borrow_ref": "production_only",
        }
        self.assertEqual({key: value["bucket"] for key, value in report["symbols"].items()}, expected)
        self.assertEqual(report["subsystems"]["sched"], dict.fromkeys(audit.BUCKETS, 1))
        self.assertEqual(report["top_production_only"], [
            {"subsystem": "mem", "count": 2}, {"subsystem": "sched", "count": 1},
        ])
        self.assertEqual(report["kova_exports"], [
            "keel_obs_wire_crc32", "keel_sched_new", "kova_rt_sched_shared",
        ])
        self.assertTrue(report["symbols"]["keel_sched_new"]["kova_exported"])
        self.assertEqual(report["seed_evidence"], [{"method": "symbol_list", "path": "seed.txt"}])

    def test_pinned_bitcode_falls_back_to_kir_and_lowered_symbol_strings(self):
        self.write("src/runtime/rt_sched.c", """
            void keel_sched_import(void) {}
            void keel_sched_lowered(void) {}
            void keel_sched_unseen(void) {}
        """)
        self.write("bootstrap/seed.bc", b"BC\xc0\xdeother_namekeel_sched_loweredmore_names")
        self.write("bootstrap/seed.kir", "KIR 2\nEXT keel_sched_import void\n")
        with patch.object(audit, "nm_commands", return_value=[]):
            status, report = self.run_json()
        self.assertEqual(status, 0)
        self.assertEqual(report["seed_evidence"][0]["method"], "conservative_kir_and_bitcode_strings")
        self.assertEqual(report["totals"], dict(zip(audit.BUCKETS, (2, 0, 0, 1))))

    def test_text_ir_ignores_seed_definitions_and_comments(self):
        self.write("src/runtime/rt_sched.c", """
            void keel_sched_seed(void) {}
            void keel_sched_defined(void) {}
            void keel_sched_comment(void) {}
            int keel_sched_data;
        """)
        seed = self.write("seed.ll", """
            declare void @"keel_sched_seed"()
            define void @keel_sched_defined() { ret void }
            @keel_sched_data = external global i32
            ; call void @keel_sched_comment()
        """)
        status, report = self.run_json("--seed-bc", seed)
        self.assertEqual(status, 0)
        self.assertEqual(report["seed_evidence"], [{"method": "llvm_ir", "path": "seed.ll"}])
        self.assertEqual(report["symbols"]["keel_sched_seed"]["bucket"], "seed_only")
        self.assertEqual(report["symbols"]["keel_sched_data"]["bucket"], "seed_only")
        self.assertEqual(report["symbols"]["keel_sched_defined"]["bucket"], "unreferenced_or_internal")
        self.assertEqual(report["symbols"]["keel_sched_comment"]["bucket"], "unreferenced_or_internal")

    def test_binary_inputs_use_undefined_symbols_instead_of_scanning_keel(self):
        self.write("src/runtime/rt_sched.c", """
            void keel_sched_both(void) {}
            void keel_sched_source_only(void) {}
            void keel_sched_weak(void) {}
        """)
        self.write("std/source.keel", "fn f() -> void { keel_sched_source_only() }")
        seed = self.write("bootstrap/seed.bc", b"BC\xc0\xde")
        prod = self.write("prod.o", b"\xcf\xfa\xed\xfe")
        responses = {
            seed.resolve(): "keel_sched_both U 0 0\nkeel_sched_source_only T 12 4\n",
            prod.resolve(): "_keel_sched_both U\n_keel_sched_weak w\n",
        }

        def fake_nm(command, **kwargs):
            self.assertEqual(command[:3], ["test-nm", "-P", "-g"])
            return subprocess.CompletedProcess(command, 0, responses[Path(command[-1])], "")

        with patch.object(audit.subprocess, "run", side_effect=fake_nm):
            status, report = self.run_json("--seed-bc", seed, "--prod-obj", prod, "--nm", "test-nm")
        self.assertEqual(status, 0)
        self.assertEqual(report["seed_evidence"][0]["method"], "nm_undefined")
        self.assertEqual(report["production_evidence"], {"method": "nm_undefined", "path": "prod.o"})
        self.assertEqual(report["totals"], dict(zip(audit.BUCKETS, (0, 1, 1, 1))))

    def test_real_repository_json(self):
        result = subprocess.run([sys.executable, str(SCRIPT), "--audit-reachability", "--json"],
                                cwd=ROOT, capture_output=True, text=True, check=True, timeout=30)
        report = json.loads(result.stdout)
        self.assertEqual(set(report["totals"]), set(audit.BUCKETS))
        self.assertEqual(sum(report["totals"].values()), len(report["symbols"]))
        self.assertGreater(report["subsystems"]["sched"]["production_only"], 0)
        self.assertIn("keel_obs_wire_crc32", report["kova_exports"])
        self.assertEqual(sum(group["count"] for group in report["top_production_only"]),
                         report["totals"]["production_only"])


if __name__ == "__main__":
    unittest.main()
