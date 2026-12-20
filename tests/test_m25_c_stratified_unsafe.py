"""M25-C deterministic verification suite: stratified unsafe(ffi)/unsafe(mem),
mod.kova allow_unsafe policy (E0980/E0981/E0982), std.mem.audit, and anti-misuse lints.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def kova_bin() -> Path:
    override = os.environ.get("KOVA_BIN")
    if override:
        return Path(override).resolve()
    candidate = REPO_ROOT / "build" / "kova"
    assert candidate.exists(), f"missing compiled binary at {candidate}"
    return candidate


def run_kova(
    args: list[str],
    *,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["KEEL_SOURCE_ROOT"] = str(REPO_ROOT)
    env["KOVA_STD_DIR"] = str(REPO_ROOT / "std")
    env["KEEL_NO_CACHE"] = "1"
    env.pop("KOVA_ZERO_KIR", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(kova_bin()), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def combined(res: subprocess.CompletedProcess[str]) -> str:
    return (res.stdout or "") + "\n" + (res.stderr or "")


class M25CStratifiedUnsafeTests(unittest.TestCase):
    def test_audit_test_normal_and_sanitize_mem(self):
        test_file = str(REPO_ROOT / "tests" / "m25_c_audit_test.kova")
        normal = run_kova(["run", test_file])
        self.assertEqual(normal.returncode, 0, combined(normal))
        self.assertIn("PASS", normal.stdout)

        san = run_kova(["run", "--sanitize=mem", test_file])
        self.assertEqual(san.returncode, 0, combined(san))
        self.assertIn("PASS", san.stdout)

    def test_stratified_unsafe_ffi_and_mem_compile_and_run(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            src = tmp_path / "stratified.kova"
            src.write_text(
                'import std.bytes.{Bytes}\n'
                'extern "C" fn keel_monotonic_now_ns() -> i64\n'
                'fn main() -> i64 {\n'
                '    let t = unsafe(ffi) { keel_monotonic_now_ns() }\n'
                '    assert(t >= 0)\n'
                '    let mut buf = Bytes.from_str("0123456789abcdef") catch { return 1 }\n'
                '    let addr = builtin.lossy_to[i64](builtin.addr(buf.as_mut_ptr()))\n'
                '    let v = unsafe(mem) {\n'
                '        ptr_store[i64](addr, 0, 42)\n'
                '        ptr_load[i64](addr, 0)\n'
                '    }\n'
                '    assert_eq(v, 42)\n'
                '    let compat = unsafe { keel_monotonic_now_ns() }\n'
                '    assert(compat >= 0)\n'
                '    println("STRATIFIED_OK")\n'
                '    return 0\n'
                '}\n',
                encoding="utf-8",
            )
            res = run_kova(["run", str(src)], cwd=tmp_path)
            self.assertEqual(res.returncode, 0, combined(res))
            self.assertIn("STRATIFIED_OK", res.stdout)

    def test_stratified_unsafe_capability_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            ffi_doing_mem = tmp_path / "ffi_mem.kova"
            ffi_doing_mem.write_text(
                'import std.bytes.{Bytes}\n'
                'fn main() -> i64 {\n'
                '    let mut buf = Bytes.from_str("01234567") catch { return 1 }\n'
                '    let addr = builtin.lossy_to[i64](builtin.addr(buf.as_mut_ptr()))\n'
                '    let _ = unsafe(ffi) { ptr_load[i64](addr, 0) }\n'
                '    return 0\n'
                '}\n',
                encoding="utf-8",
            )
            r1 = run_kova(["check", str(ffi_doing_mem)], cwd=tmp_path)
            self.assertNotEqual(r1.returncode, 0, combined(r1))
            self.assertIn("E0223", combined(r1))

            mem_doing_ffi = tmp_path / "mem_ffi.kova"
            mem_doing_ffi.write_text(
                'extern "C" fn keel_monotonic_now_ns() -> i64\n'
                'fn main() -> i64 {\n'
                '    let _ = unsafe(mem) { keel_monotonic_now_ns() }\n'
                '    return 0\n'
                '}\n',
                encoding="utf-8",
            )
            r2 = run_kova(["check", str(mem_doing_ffi)], cwd=tmp_path)
            self.assertNotEqual(r2.returncode, 0, combined(r2))
            self.assertIn("E0224", combined(r2))

    def test_invalid_unsafe_category_parse_error(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            for bad_cat in ("invalid", "bogus"):
                src = tmp_path / f"bad_{bad_cat}.kova"
                src.write_text(
                    f'fn main() -> i64 {{\n    let x = unsafe({bad_cat}) {{ 1 }}\n    return x\n}}\n',
                    encoding="utf-8",
                )
                res = run_kova(["check", str(src)], cwd=tmp_path)
                self.assertNotEqual(res.returncode, 0, combined(res))
                self.assertIn("expected 'ffi' or 'mem'", combined(res))

                res_zk = run_kova(["check", str(src)], cwd=tmp_path, extra_env={"KOVA_ZERO_KIR": "1"})
                self.assertNotEqual(res_zk.returncode, 0, combined(res_zk))
                self.assertIn("expected 'ffi' or 'mem'", combined(res_zk))

    def test_mod_kova_allow_unsafe_empty_rejects_all(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "mod.kova").write_text(
                'Mod {\n    name: "strict_safe_pkg",\n    version: "0.1.0",\n    allow_unsafe: [],\n}\n',
                encoding="utf-8",
            )
            # Safe code importing std.mem.audit (which itself uses unsafe internally) must still work!
            safe_main = tmp_path / "safe_main.kova"
            safe_main.write_text(
                'package strict_safe_pkg\n'
                'import std.mem.audit.{audit_set_enabled, audit_reset, audit_record_alloc, audit_record_free, audit_assert_zero_leaks}\n'
                'fn main() -> i64 {\n'
                '    audit_set_enabled(true)\n'
                '    audit_reset()\n'
                '    audit_record_alloc(16)\n'
                '    audit_record_free(16)\n'
                '    assert(audit_assert_zero_leaks().is_ok())\n'
                '    println("SAFE_PKG_OK")\n'
                '    return 0\n'
                '}\n',
                encoding="utf-8",
            )
            ok = run_kova(["run", str(safe_main)], cwd=tmp_path)
            self.assertEqual(ok.returncode, 0, combined(ok))
            self.assertIn("SAFE_PKG_OK", ok.stdout)

            for label, block in [
                ("ffi", "unsafe(ffi) { 1 }"),
                ("mem", "unsafe(mem) { 1 }"),
                ("bare", "unsafe { 1 }"),
            ]:
                sub = tmp_path / f"case_{label}"
                sub.mkdir()
                (sub / "mod.kova").write_text(
                    'Mod {\n    name: "strict_safe_pkg",\n    version: "0.1.0",\n    allow_unsafe: [],\n}\n',
                    encoding="utf-8",
                )
                bad = sub / "main.kova"
                bad.write_text(
                    f'package strict_safe_pkg\nfn main() -> i64 {{\n    return {block}\n}}\n',
                    encoding="utf-8",
                )
                res = run_kova(["check", str(bad)], cwd=sub)
                self.assertNotEqual(res.returncode, 0, f"{label} should fail: {combined(res)}")
                self.assertIn("E0980", combined(res))

                res_zk = run_kova(["check", str(bad)], cwd=sub, extra_env={"KOVA_ZERO_KIR": "1"})
                self.assertNotEqual(res_zk.returncode, 0, f"{label} zero-kir should fail: {combined(res_zk)}")
                self.assertIn("E0980", combined(res_zk))

    def test_mod_kova_allow_unsafe_ffi_only(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "mod.kova").write_text(
                'Mod {\n    name: "ffi_only_pkg",\n    version: "0.1.0",\n    allow_unsafe: ["ffi"],\n}\n',
                encoding="utf-8",
            )
            good = tmp_path / "good_ffi.kova"
            good.write_text(
                'package ffi_only_pkg\n'
                'extern "C" fn keel_monotonic_now_ns() -> i64\n'
                'fn main() -> i64 {\n'
                '    let t = unsafe(ffi) { keel_monotonic_now_ns() }\n'
                '    return if t >= 0 { 0 } else { 1 }\n'
                '}\n',
                encoding="utf-8",
            )
            ok = run_kova(["run", str(good)], cwd=tmp_path)
            self.assertEqual(ok.returncode, 0, combined(ok))

            for label, block in [("mem", "unsafe(mem) { 1 }"), ("bare", "unsafe { 1 }")]:
                sub = tmp_path / f"case_{label}"
                sub.mkdir()
                (sub / "mod.kova").write_text(
                    'Mod {\n    name: "ffi_only_pkg",\n    version: "0.1.0",\n    allow_unsafe: ["ffi"],\n}\n',
                    encoding="utf-8",
                )
                bad = sub / "main.kova"
                bad.write_text(
                    f'package ffi_only_pkg\nfn main() -> i64 {{\n    return {block}\n}}\n',
                    encoding="utf-8",
                )
                res = run_kova(["check", str(bad)], cwd=sub)
                self.assertNotEqual(res.returncode, 0, combined(res))
                out = combined(res)
                self.assertIn("E0981", out)
                self.assertIn("Top-Down Managers", out)

                res_zk = run_kova(["check", str(bad)], cwd=sub, extra_env={"KOVA_ZERO_KIR": "1"})
                self.assertNotEqual(res_zk.returncode, 0, combined(res_zk))
                self.assertIn("E0981", combined(res_zk))

    def test_mod_kova_allow_unsafe_mem_only(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "mod.kova").write_text(
                'Mod {\n    name: "mem_only_pkg",\n    version: "0.1.0",\n    allow_unsafe: ["mem"],\n}\n',
                encoding="utf-8",
            )
            good = tmp_path / "good_mem.kova"
            good.write_text(
                'package mem_only_pkg\nfn main() -> i64 {\n    let x = unsafe(mem) { 0 }\n    return x\n}\n',
                encoding="utf-8",
            )
            ok = run_kova(["check", str(good)], cwd=tmp_path)
            self.assertEqual(ok.returncode, 0, combined(ok))

            sub_bad = tmp_path / "case_bad_ffi"
            sub_bad.mkdir()
            (sub_bad / "mod.kova").write_text(
                'Mod {\n    name: "mem_only_pkg",\n    version: "0.1.0",\n    allow_unsafe: ["mem"],\n}\n',
                encoding="utf-8",
            )
            bad_ffi = sub_bad / "main.kova"
            bad_ffi.write_text(
                'package mem_only_pkg\nfn main() -> i64 {\n    return unsafe(ffi) { 1 }\n}\n',
                encoding="utf-8",
            )
            res = run_kova(["check", str(bad_ffi)], cwd=sub_bad)
            self.assertNotEqual(res.returncode, 0, combined(res))
            self.assertIn("E0982", combined(res))

            res_zk = run_kova(["check", str(bad_ffi)], cwd=sub_bad, extra_env={"KOVA_ZERO_KIR": "1"})
            self.assertNotEqual(res_zk.returncode, 0, combined(res_zk))
            self.assertIn("E0982", combined(res_zk))

            sub_bare = tmp_path / "case_bare"
            sub_bare.mkdir()
            (sub_bare / "mod.kova").write_text(
                'Mod {\n    name: "mem_only_pkg",\n    version: "0.1.0",\n    allow_unsafe: ["mem"],\n}\n',
                encoding="utf-8",
            )
            bare = sub_bare / "main.kova"
            bare.write_text(
                'package mem_only_pkg\nfn main() -> i64 {\n    return unsafe { 0 }\n}\n',
                encoding="utf-8",
            )
            w = run_kova(["check", str(bare)], cwd=sub_bare)
            self.assertEqual(w.returncode, 0, combined(w))
            self.assertIn("W0950", combined(w))

    def test_mod_kova_allow_unsafe_both_and_variants(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            for idx, manifest_text in enumerate([
                'Mod {\n    name: "both_pkg",\n    version: "0.1.0",\n    allow_unsafe: ["ffi", "mem"],\n}\n',
                'Mod {\n    name: "both_pkg",\n    version: "0.1.0",\n}\nallow_unsafe = ["ffi", "mem"]\n',
                'Mod {\n    name: "both_pkg",\n    version: "0.1.0",\n    allow_unsafe: [.ffi, .mem],\n}\n',
            ]):
                pkg = tmp_path / f"v{idx}"
                pkg.mkdir()
                (pkg / "mod.kova").write_text(manifest_text, encoding="utf-8")
                main = pkg / "main.kova"
                main.write_text(
                    'package both_pkg\n'
                    'fn main() -> i64 {\n'
                    '    let a = unsafe(ffi) { 1 }\n'
                    '    let b = unsafe(mem) { 2 }\n'
                    '    let c = unsafe { 3 }\n'
                    '    assert_eq(a + b + c, 6)\n'
                    '    return 0\n'
                    '}\n',
                    encoding="utf-8",
                )
                res = run_kova(["check", str(main)], cwd=pkg)
                self.assertEqual(res.returncode, 0, combined(res))
                self.assertIn("W0950", combined(res))

    def test_mod_kova_omitted_allow_unsafe_backward_compat(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "mod.kova").write_text(
                'Mod {\n    name: "legacy_pkg",\n    version: "0.1.0",\n}\n',
                encoding="utf-8",
            )
            main = tmp_path / "main.kova"
            main.write_text(
                'package legacy_pkg\n'
                'fn main() -> i64 {\n'
                '    let a = unsafe { 1 }\n'
                '    let b = unsafe(ffi) { 2 }\n'
                '    let c = unsafe(mem) { 3 }\n'
                '    return a + b + c - 6\n'
                '}\n',
                encoding="utf-8",
            )
            res = run_kova(["run", str(main)], cwd=tmp_path)
            self.assertEqual(res.returncode, 0, combined(res))
            self.assertNotIn("W0950", combined(res))

    def test_scope_arena_raw_ptr_return_lint(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            src = tmp_path / "arena_lint.kova"
            src.write_text(
                'import std.mem.{ArenaMgr}\n'
                'fn bad_escape(arena: ArenaMgr) -> *const u8 {\n'
                '    with (mem: arena) {\n'
                '        let p = unsafe(mem) { ptr.from_addr[*const u8](0) }\n'
                '        return p\n'
                '    }\n'
                '}\n'
                'fn main() -> i64 {\n'
                '    let arena = ArenaMgr.unbounded()\n'
                '    defer arena.destroy()\n'
                '    let _ = bad_escape(arena)\n'
                '    return 0\n'
                '}\n',
                encoding="utf-8",
            )
            res = run_kova(["check", str(src)], cwd=tmp_path)
            self.assertEqual(res.returncode, 0, combined(res))
            self.assertIn("W0951", combined(res))

    def test_stdlib_zero_regressions(self):
        for rel in [
            "std/mem/mem.kova",
            "std/mem/audit.kova",
            "std/sys/workspace/workspace.kova",
        ]:
            res = run_kova(["check", str(REPO_ROOT / rel)])
            self.assertEqual(res.returncode, 0, f"{rel} failed:\n{combined(res)}")


if __name__ == "__main__":
    unittest.main()
