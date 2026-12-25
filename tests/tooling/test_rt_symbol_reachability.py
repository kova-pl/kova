"""Offline fixtures for the De-C runtime reachability and provider audit."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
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
        self.write("runtime/native/rt_sched.c", """
            void keel_rt_sched_seed(void) {}
            unsigned kova_rt_sched_shared(unsigned n, void (*callback)(int)) { return n; }
            extern void keel_sched_new(void) {}
            void keel_sched_idle(void) {}
            void keel_sched_declared(void);
            static void keel_sched_static(void) {}
            /* void keel_sched_commented(void) {} */
        """)
        self.write("runtime/native/rt_mem_arena.c", """
            int epoch;
            extern struct arena *keel_mem_imported;
            struct arena;
            KEEL_WASM_ABI void borrow_ref(void) {}
        """)
        self.write("runtime/sched/c_abi_exports.kova", """
            @export(symbol: "keel_sched_new")
            fn sched_new() -> void {}
            pub extern "C" fn kova_rt_sched_shared(n: i32) -> i32 { return n }
            extern "C" fn imported_only() -> i32
            // @export("commented")
            // fn commented() {}
        """)
        self.write("runtime/c_abi_exports.kova", '@export("keel_obs_wire_crc32")\nfn crc() -> u32 { 0 }\n')
        self.write("std/sync/use.kova", """
            extern "C" fn keel_rt_sched_seed() -> void
            extern "C" fn keel_sched_idle() -> void
            fn use() -> void {
                // keel_rt_sched_seed()
                let example = "keel_sched_idle()"
                unsafe { kova_rt_sched_shared(1) }
                unsafe { keel_sched_idle_suffix() }
            }
        """)
        self.write("runtime/obs/use.kova", "fn use() -> void { unsafe { keel_sched_new() } }")
        self.write("tests/runtime/symbols.kova", "fn test() -> void { let read = epoch }")
        self.write("compiler/lowering.kova", 'const CALL: String = "call void @borrow_ref("')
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
        which = shutil.which
        with patch.object(audit.shutil, "which", side_effect=lambda name: None if name == "rg" else which(name)):
            self.assertEqual(self.run_json("--seed-symbols-file", seed), (0, report))

    def test_pinned_bitcode_falls_back_to_kir_and_lowered_symbol_strings(self):
        self.write("runtime/native/rt_sched.c", """
            void keel_sched_import(void) {}
            void keel_sched_lowered(void) {}
            void keel_sched_unseen(void) {}
            int cos;
            int cosh;
        """)
        self.write("bootstrap/seed.bc", b"BC\xc0\xdeother_namekeel_sched_loweredmore_namescosh")
        self.write("bootstrap/seed.kir", "KIR 2\nEXT keel_sched_import void\n")
        with patch.object(audit, "nm_commands", return_value=[]):
            status, report = self.run_json()
        self.assertEqual(status, 0)
        self.assertEqual(report["seed_evidence"][0]["method"], "conservative_kir_and_bitcode_strings")
        self.assertEqual(report["totals"], dict(zip(audit.BUCKETS, (4, 0, 0, 1))))

    def test_text_ir_ignores_seed_definitions_and_comments(self):
        self.write("runtime/native/rt_sched.c", """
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
        self.write("runtime/native/rt_sched.c", """
            void keel_sched_both(void) {}
            void keel_sched_source_only(void) {}
            void keel_sched_weak(void) {}
        """)
        self.write("std/source.kova", "fn f() -> void { keel_sched_source_only() }")
        seed = self.write("bootstrap/seed.bc", b"BC\xc0\xde")
        prod = self.write("prod.o", b"\xcf\xfa\xed\xfe")
        responses = {
            seed.resolve(): "keel_sched_both U 0 0\nkeel_sched_source_only T 12 4\n",
            prod.resolve(): "_keel_sched_both U\n_keel_sched_weak w\n",
        }

        def fake_nm(command, **kwargs):
            self.assertEqual(command[:-1], ["test-nm", "-P", "-g", "-u"])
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


class FinalLinkTests(AuditFixture):
    symbol = "keel_sched_switch"

    def setup_link(self, macho=False, c_objects=False):
        magic = b"\xcf\xfa\xed\xfe" if macho else b"\x7fELF"
        archive_bytes = b"!<arch>\n" + b"sched.o/        0           0     0     100644  4         `\n" + magic
        self.kova = self.write("libkova_rt_core.a", archive_bytes)
        self.c = self.write("c runtime/rt_sched.o" if c_objects else "libkeel_runtime.a",
                            magic if c_objects else archive_bytes)
        self.binary = self.write("program", magic)
        self.prefix = "_" if macho else ""
        prefix = self.prefix
        self.outputs = {
            self.kova.resolve(): f"sched.o:\n{prefix}{self.symbol} T 0 8\n{prefix}keel_seed_sched T 8 8\n"
                                 f"{prefix}keel_archived_only T 10 8\n{prefix}keel_imported U\n",
            self.c.resolve(): f"rt_sched.o:\n{prefix}{self.symbol} T 0 8\n{prefix}keel_c_only T 8 8\n",
            self.binary.resolve(): f"{prefix}{self.symbol} T 1000 8\n{prefix}keel_seed_sched T 1008 8\n"
                                   f"{prefix}keel_imported U\n",
        }
        mock = patch.object(audit.subprocess, "run", side_effect=self.fixture_nm)
        mock.start()
        self.addCleanup(mock.stop)
        self.arguments = ["--verify-final-link", "--nm", "fixture-nm", "--rt-core-archive", self.kova,
                          "--binary", self.binary]
        self.arguments += ["--c-objects", self.c.parent] if c_objects else ["--c-runtime-archive", self.c]

    def fixture_nm(self, command, **kwargs):
        self.assertEqual(command[:3], ["fixture-nm", "-P", "-g"])
        return subprocess.CompletedProcess(command, 0, self.outputs[Path(command[-1])], "")

    def verify(self, fmt, map_provider, address="1000", *, seed=None):
        kova = self.kova.name + "(sched.o)"
        if fmt == "macho":
            map_text = f"""
                # Path: program
                # Arch: arm64
                # Object files:
                [  0] linker synthesized
                [  1] {map_provider}
                [  2] {kova}
                # Sections:
                0x1000 0x10 __TEXT __text
                # Symbols:
                # Address Size File Name
                0x{address} 0x8 [  1] _{self.symbol}
                # Dead Stripped Symbols:
                0x1000 0x8 [  2] _{self.symbol}
            """
        elif fmt == "gnu":
            map_text = f"""
                Archive member included to satisfy reference by file (symbol)
                {kova} main.o ({self.symbol})

                Discarded input sections
                 .text.{self.symbol}
                                0x00001000 0x8 {kova}
                                0x00001000 {self.symbol}

                Linker script and memory map

                .text           0x00001000       0x8
                 .text.{self.symbol}
                                0x{address} 0x8 {map_provider}
                                0x{address} {self.symbol}
            """
        else:
            map_text = f"""
                     VMA      LMA     Size Align Out     In      Symbol
                    1000     1000       10     8 .text
                 {address}     {address}        8     8         {map_provider}:(.text.{self.symbol})
                 {address}     {address}        8     1                 {self.symbol}
                    1008     1008        8     8         {kova}:(.text.keel_seed_sched)
                    1008     1008        8     1                 keel_seed_sched
            """
        link_map = self.write("program.map", map_text)
        arguments = [*self.arguments, "--link-map", link_map]
        if seed is not None:
            arguments.extend(["--seed-symbols-file", seed])
        else:
            arguments.extend(["--expect-kova", self.symbol])
        return self.run_json(*arguments)

    def assert_provider_wins(self, fmt):
        kova = "libkova_rt_core.a(sched.o)"
        code, report = self.verify(fmt, kova)
        self.assertEqual(code, 0)
        self.assertTrue(report["passed"])
        self.assertEqual(report["duplicates"], [self.symbol])
        self.assertEqual(report["symbols"][self.symbol], {"status": "verified", "providers": [kova]})
        self.assertNotIn("keel_imported", report["kova_providers"])

    def assert_c_shadows(self, fmt, c_provider):
        code, report = self.verify(fmt, c_provider)
        self.assertEqual(code, 1)
        self.assertFalse(report["passed"])
        self.assertEqual(report["symbols"][self.symbol]["status"], "shadowed")
        self.assertEqual(report["symbols"][self.symbol]["providers"], [c_provider])

    def test_macos_link_map_proves_kova_or_exposes_archive_shadow(self):
        self.setup_link(macho=True)
        self.assert_provider_wins("macho")
        self.assert_c_shadows("macho", "libkeel_runtime.a(rt_sched.o)")

    def test_gnu_link_map_ignores_discarded_kova_member_when_c_wins(self):
        self.setup_link()
        self.assert_provider_wins("gnu")
        self.assert_c_shadows("gnu", "libkeel_runtime.a(rt_sched.o)")

    def test_lld_link_map_also_supports_loose_c_objects(self):
        self.setup_link(c_objects=True)
        self.assert_provider_wins("lld")
        self.assert_c_shadows("lld", "c runtime/rt_sched.o")

    def test_default_expectations_skip_seed_and_inactive_kova_exports(self):
        self.setup_link()
        seed = self.write("seed.txt", "keel_seed_sched\n")
        status, report = self.verify("lld", "libkova_rt_core.a(sched.o)", seed=seed)
        self.assertEqual(status, 0)
        self.assertEqual(list(report["symbols"]), [self.symbol])

    def test_explicit_list_reports_exact_missing_and_unproven_providers(self):
        self.setup_link()
        names = f"{self.symbol},keel_archived_only,keel_imported"
        code, report = self.run_json(*self.arguments, "--expect-kova", names)
        self.assertEqual(code, 1)
        self.assertEqual(report["symbols"], {
            self.symbol: {"status": "unproven", "detail": "no live link map entry proves the provider"},
            "keel_archived_only": {"status": "missing", "detail": "absent from final binary"},
            "keel_imported": {"status": "missing", "detail": "absent from Kova archive and final binary"},
        })
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            status = audit.main([*map(str, self.arguments), "--expect-kova", names], root=self.root)
        self.assertEqual(status, 1)
        self.assertIn("- expected keel_archived_only <- libkova_rt_core.a", stdout.getvalue())
        self.assertIn("+ missing keel_archived_only — absent from final binary", stdout.getvalue())

    def test_map_with_wrong_address_or_same_archive_basename_cannot_pass(self):
        self.setup_link()
        code, report = self.verify("gnu", "libkova_rt_core.a(sched.o)", address="1010")
        self.assertEqual(code, 1)
        self.assertEqual(report["symbols"][self.symbol], {
            "status": "unproven", "detail": "binary address 0x1000 differs from link map address 0x1010",
        })
        self.assert_c_shadows("gnu", "different/libkova_rt_core.a(sched.o)")


if __name__ == "__main__":
    unittest.main()
