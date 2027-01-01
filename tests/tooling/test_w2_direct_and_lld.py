#!/usr/bin/env python3
"""Track W2 verification suite: z3_scheduler escalation, lazy bridge fast path, LLD & Direct Native."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def _resolve_kova() -> Path | None:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin).resolve()
        return p if p.is_file() else None
    for cand in (
        Path("/tmp/bld-w2-backend/kova"),
        ROOT / "build" / "kova",
        ROOT / "build" / "local-dev" / "kova",
    ):
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_verify_cores_dir() -> Path | None:
    for cand in (
        ROOT / "compiler" / "v2" / "verify_cores",
        Path("/private/tmp/wt-v2-core-merged/compiler/v2/verify_cores"),
        Path("/private/tmp/wt-sw1-verify-cores/compiler/v2/verify_cores"),
    ):
        if cand.is_dir():
            return cand
    return None


KOVA = _resolve_kova()


class W2BackendLinkAndSchedulerTests(unittest.TestCase):
    def test_z3_scheduler_source_escalates_and_respects_timeout(self) -> None:
        src = (ROOT / "compiler" / "verify" / "z3_scheduler.kova").read_text(encoding="utf-8")
        self.assertIn("fn next_escalation_budget(", src)
        self.assertIn("rlimit: 2000000", src)
        self.assertIn("rlimit: 10000000", src)
        self.assertIn("if timeout_ms > 0 { timeout_ms } else { b.solve_ms }", src)

    def test_macho_stack_clonefile_fast_path_present(self) -> None:
        src = (ROOT / "compiler" / "backend" / "llvm" / "bridge" / "macho_stack.c").read_text(
            encoding="utf-8"
        )
        self.assertIn("clonefile(", src)
        self.assertIn("pwrite_all(", src)

    def test_lazy_bridge_default_host_triple_fast_path_present(self) -> None:
        src = (ROOT / "compiler" / "backend" / "llvm" / "bridge" / "llvm_bridge_lazy.c").read_text(
            encoding="utf-8"
        )
        self.assertIn("uname(&u)", src)
        self.assertIn("apple-darwin", src)

    def test_arm64_obj_single_pass_compact_unwind(self) -> None:
        src = (ROOT / "compiler" / "direct_aarch64" / "arm64_obj.kova").read_text(encoding="utf-8")
        self.assertEqual(src.count("derive_arm64_compact_unwind(unit,"), 1)

    def test_verify_cores_prove_with_timeout_30000(self) -> None:
        if KOVA is None:
            self.skipTest("set KOVA_BIN to run live verify_cores test")
        cores = _resolve_verify_cores_dir()
        if cores is None:
            self.skipTest("verify_cores directory not present")
        env = dict(os.environ, KOVA_VERIFY_JOBS="1")
        for name in ("cursor_bounds.kova", "request_fsm.kova", "worker_slot_fsm.kova"):
            path = cores / name
            if not path.is_file():
                continue
            proc = subprocess.run(
                [str(KOVA), "verify", "--timeout-ms", "30000", "--json", str(path)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{name} failed:\n{proc.stdout[-800:]}\n{proc.stderr[-800:]}")
            report = json.loads(proc.stdout)
            self.assertEqual(report.get("status"), "proved", name)

    def test_direct_native_and_inprocess_lld_build_and_run(self) -> None:
        if KOVA is None:
            self.skipTest("set KOVA_BIN to run live backend build test")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src = tmp_dir / "w2_smoke.kova"
            lines = ["package w2_smoke\n"]
            for i in range(20):
                lines.append(
                    f"pub fn f{i}(x: i64) -> i64 {{ return (x + {i + 1}) ^ (x * 3) }}\n"
                )
            lines.append("pub fn main() -> i32 {\n    let mut s: i64 = 0\n")
            for i in range(20):
                lines.append(f"    s = s + f{i}(s)\n")
            lines.append("    return if s != 0 { 0 } else { 1 }\n}\n")
            src.write_text("".join(lines), encoding="utf-8")

            for backend in ("direct", "llvm"):
                out = tmp_dir / f"w2_{backend}"
                env = dict(os.environ, KOVA_NO_CACHE="1", KOVA_LLVM_INPROCESS="1")
                proc = subprocess.run(
                    [
                        str(KOVA),
                        "build",
                        "--backend",
                        backend,
                        str(src),
                        "-o",
                        str(out),
                        "--timings",
                        "--format=json",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                timings = json.loads(proc.stdout.strip().splitlines()[-1])
                self.assertGreater(timings.get("lld_link_us", 0), 0)
                run = subprocess.run([str(out)], capture_output=True, text=True, check=False)
                self.assertEqual(run.returncode, 0, run.stderr)

    @unittest.skipUnless(platform.system() == "Darwin", "macOS only")
    def test_macos_bridge_default_host_triple_matches_uname(self) -> None:
        if KOVA is None:
            self.skipTest("set KOVA_BIN to run bridge dylib check")
        dylib = KOVA.parent / "libkova_llvm_bridge.dylib"
        if not dylib.is_file():
            self.skipTest("libkova_llvm_bridge.dylib not alongside KOVA_BIN")
        lib = ctypes.CDLL(str(dylib))
        buf = ctypes.create_string_buffer(256)
        rc = lib.kova_llvm_bridge_default_host_triple(buf, 256)
        self.assertEqual(rc, 0)
        triple = buf.value.decode("utf-8")
        self.assertTrue(triple.startswith("arm64-apple-") or triple.startswith("x86_64-apple-"), triple)


if __name__ == "__main__":
    unittest.main()
