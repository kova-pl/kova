"""Unit tests for Gate D: scripts/check_compiler_mem_hygiene.py."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/check_compiler_mem_hygiene.py"


class CompilerMemHygieneTests(unittest.TestCase):
    def _run_on_tree(self, files: dict[str, str], *extra: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            comp = root / "compiler"
            for rel, content in files.items():
                target = comp / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(SCRIPT), "--compiler-dir", str(comp), *extra],
                text=True,
                capture_output=True,
                check=False,
            )

    def test_repo_passes_gate_d(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DomainBytes.try_with_capacity=0/0", result.stdout)
        self.assertIn("DomainVec_owned_escape=0/0", result.stdout)
        self.assertIn("ArenaMgr.unbounded=0/0", result.stdout)
        self.assertIn("Domain_destroy=0/0", result.stdout)
        self.assertIn("driver_raw_host_close=0/0", result.stdout)

    def test_blocks_domain_bytes_try_with_capacity(self):
        result = self._run_on_tree(
            {"foo.kova": "fn f() { let b = DomainBytes.try_with_capacity(16) }\n"}
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("DomainBytes.try_with_capacity", result.stderr)

    def test_ignores_comments_and_strings(self):
        result = self._run_on_tree(
            {
                "foo.kova": (
                    "// DomainBytes.try_with_capacity(16)\n"
                    "/* ArenaMgr.unbounded() */\n"
                    'let msg = "DomainVec.try_owned_with_capacity(8) keel_fs_os_destroy(x)"\n'
                    "fn f() {\n"
                    "    let xs = DomainVec[i64].new()\n"
                    "    // xs.destroy()\n"
                    "}\n"
                )
            },
            "--arena-unbounded-ceiling",
            "0",
            "--raw-host-close-ceiling",
            "0",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_blocks_domain_vec_owned_outside_allowlist(self):
        ok_res = self._run_on_tree(
            {
                "storage/owned.kova": "fn f() { let v = DomainVec.try_owned_with_capacity(4) }\n",
            }
        )
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

        bad_vec = self._run_on_tree(
            {"storage/vec.kova": "fn g(v: DomainVec[i64]) { let c = v.try_clone_owned() }\n"}
        )
        self.assertEqual(bad_vec.returncode, 1)
        self.assertIn("DomainVec owned escape-hatch", bad_vec.stderr)

        bad_res = self._run_on_tree(
            {"opt/leak.kova": "fn f() { let v = DomainVec.try_owned_with_capacity(4) }\n"}
        )
        self.assertEqual(bad_res.returncode, 1)
        self.assertIn("DomainVec owned escape-hatch", bad_res.stderr)

    def test_blocks_nested_generic_and_multiline_calls(self):
        nested = self._run_on_tree(
            {
                "opt/nested.kova": (
                    "fn f() {\n"
                    "    let v = DomainVec[Option[DomainBytes]].try_owned_with_capacity(4)\n"
                    "}\n"
                )
            }
        )
        self.assertEqual(nested.returncode, 1)
        self.assertIn("opt/nested.kova:2:", nested.stderr)

        deep_nested = self._run_on_tree(
            {
                "opt/deep.kova": (
                    "fn f() {\n"
                    "    let v = DomainVec[Result[Option[DomainBytes], String]].try_owned_with_capacity(8)\n"
                    "}\n"
                )
            }
        )
        self.assertEqual(deep_nested.returncode, 1)
        self.assertIn("opt/deep.kova:2:", deep_nested.stderr)

        multiline_vec = self._run_on_tree(
            {
                "opt/multi_vec.kova": (
                    "fn f() {\n"
                    "    let v = DomainVec[\n"
                    "        Option[DomainBytes]\n"
                    "    ].\n"
                    "        try_owned_with_capacity(\n"
                    "            4\n"
                    "        )\n"
                    "}\n"
                )
            }
        )
        self.assertEqual(multiline_vec.returncode, 1)
        self.assertIn("opt/multi_vec.kova:2:", multiline_vec.stderr)

        multiline_bytes = self._run_on_tree(
            {
                "opt/multi_bytes.kova": (
                    "fn f() {\n"
                    "    let b = DomainBytes\n"
                    "        .try_with_capacity(\n"
                    "            16\n"
                    "        )\n"
                    "}\n"
                )
            }
        )
        self.assertEqual(multiline_bytes.returncode, 1)
        self.assertIn("DomainBytes.try_with_capacity", multiline_bytes.stderr)
        self.assertIn("opt/multi_bytes.kova:2:", multiline_bytes.stderr)

        safe_nested = self._run_on_tree(
            {
                "opt/safe.kova": (
                    "fn f() {\n"
                    "    let v = DomainVec[Option[DomainBytes]].new()\n"
                    "    let w = DomainVec[Option[i64]].with_capacity(4)\n"
                    "}\n"
                )
            }
        )
        self.assertEqual(safe_nested.returncode, 0, safe_nested.stdout + safe_nested.stderr)

    def test_ratchets_arena_unbounded(self):
        region_ok = self._run_on_tree(
            {"storage/region.kova": "fn f() { let a = ArenaMgr.unbounded() }\n"}
        )
        self.assertEqual(region_ok.returncode, 0, region_ok.stdout + region_ok.stderr)

        default_bad = self._run_on_tree(
            {"a.kova": "fn f() { let a = ArenaMgr.unbounded() }\n"}
        )
        self.assertEqual(default_bad.returncode, 1)
        self.assertIn("ArenaMgr.unbounded() outside compiler/storage/region.kova ratchet exceeded", default_bad.stderr)

        ok_res = self._run_on_tree(
            {"a.kova": "fn f() { let a = ArenaMgr.unbounded() }\n"},
            "--arena-unbounded-ceiling",
            "1",
        )
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

        bad_res = self._run_on_tree(
            {"a.kova": "fn f() { let a = ArenaMgr.unbounded(); let b = ArenaMgr.unbounded() }\n"},
            "--arena-unbounded-ceiling",
            "1",
        )
        self.assertEqual(bad_res.returncode, 1)
        self.assertIn("ratchet exceeded", bad_res.stderr)

    def test_blocks_domain_destroy_calls_and_storage_pub_destroy(self):
        bad_call = self._run_on_tree(
            {
                "opt/pass.kova": (
                    "fn f() {\n"
                    "    let xs = DomainVec[i64].new()\n"
                    "    defer xs.destroy()\n"
                    "}\n"
                )
            }
        )
        self.assertEqual(bad_call.returncode, 1)
        self.assertIn("Forbidden Domain*.destroy()", bad_call.stderr)

        bad_pub_def = self._run_on_tree(
            {
                "storage/vec.kova": "pub fn destroy(self) -> void {}\n",
            }
        )
        self.assertEqual(bad_pub_def.returncode, 1)
        self.assertIn("Forbidden Domain*.destroy()", bad_pub_def.stderr)

        ok_non_domain = self._run_on_tree(
            {
                "opt/pass.kova": (
                    "fn f() {\n"
                    "    let xs = DomainVec[i64].new()\n"
                    "    xs.clear()\n"
                    "    let hir = HirPool.new()\n"
                    "    defer hir.destroy()\n"
                    "}\n"
                )
            }
        )
        self.assertEqual(ok_non_domain.returncode, 0, ok_non_domain.stdout + ok_non_domain.stderr)

    def test_blocks_raw_host_close_in_drivers_and_ratchets_elsewhere(self):
        driver_bad = self._run_on_tree(
            {"driver_foo.kova": "fn f(h: i64) { unsafe { keel_rt_host_dir_close(h) } }\n"},
            "--raw-host-close-ceiling",
            "5",
        )
        self.assertEqual(driver_bad.returncode, 1)
        self.assertIn("compiler/driver_*.kova", driver_bad.stderr)

        host_ok = self._run_on_tree(
            {
                "host_platform.kova": "fn f(h: i64) { unsafe { keel_fs_os_destroy(h) } }\n",
                "other.kova": 'extern "C" fn keel_fs_os_destroy(fs: i64)\n',
            },
            "--raw-host-close-ceiling",
            "0",
        )
        self.assertEqual(host_ok.returncode, 0, host_ok.stdout + host_ok.stderr)

        non_host_bad = self._run_on_tree(
            {"other.kova": "fn f(h: i64) { unsafe { keel_fs_os_destroy(h) } }\n"},
            "--raw-host-close-ceiling",
            "0",
        )
        self.assertEqual(non_host_bad.returncode, 1)
        self.assertIn("outside host platform layer exceeded", non_host_bad.stderr)


if __name__ == "__main__":
    unittest.main()
