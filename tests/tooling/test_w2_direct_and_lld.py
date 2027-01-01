#!/usr/bin/env python3
"""Track W2 verification suite: z3_scheduler admission-aware escalation, lazy bridge fast path, fclonefileat macho_stack, & Direct/LLD."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def _resolve_kova() -> Path | None:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"KOVA_BIN does not exist: {p}")
        return p
    for cand in (ROOT / "build" / "kova", ROOT / "build" / "local-dev" / "kova"):
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_verify_cores_dir() -> Path | None:
    env_dir = os.environ.get("KOVA_VERIFY_CORES_DIR")
    if env_dir:
        p = Path(env_dir).resolve()
        if not p.is_dir():
            raise FileNotFoundError(f"KOVA_VERIFY_CORES_DIR does not exist: {p}")
        return p
    in_repo = ROOT / "compiler" / "v2" / "verify_cores"
    return in_repo if in_repo.is_dir() else None


KOVA = _resolve_kova()


def _read_cmake_deployment_target(build_dir: Path) -> str:
    cache = build_dir / "CMakeCache.txt"
    if not cache.is_file():
        return ""
    for line in cache.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("CMAKE_OSX_DEPLOYMENT_TARGET:"):
            return line.split("=", 1)[1].strip()
    return ""


class W2BackendLinkAndSchedulerTests(unittest.TestCase):
    def _require_kova(self) -> Path:
        if KOVA is None:
            self.fail("kova binary not found (set KOVA_BIN or build build/kova)")
        return KOVA

    def test_z3_scheduler_admission_aware_escalation(self) -> None:
        src = (ROOT / "compiler" / "verify" / "z3_scheduler.kova").read_text(encoding="utf-8")
        self.assertIn("fn next_escalation(", src)
        self.assertIn("fn claim_with_requeue(", src)
        self.assertIn("previous_mib", src)
        self.assertIn("eff_mib", src)
        self.assertIn("eff_max", src)
        self.assertIn("rlimit: 2000000", src)
        self.assertIn("rlimit: 10000000", src)
        self.assertIn("requeue = Some(Pending {", src)
        self.assertIn("if timeout_ms > 0 { timeout_ms } else { class_budget.solve_ms }", src)

    def test_macho_stack_fclonefileat_fast_path_present(self) -> None:
        src = (ROOT / "compiler" / "backend" / "llvm" / "bridge" / "macho_stack.c").read_text(
            encoding="utf-8"
        )
        self.assertIn("fclonefileat(src_fd, AT_FDCWD, tmp, 0)", src)
        self.assertNotIn("clonefile(path,", src)
        self.assertIn("pwrite_all(", src)

    def test_cmake_passes_deployment_target_to_lazy_shim(self) -> None:
        cmake = (ROOT / "cmake" / "KovaLlvmBridge.cmake").read_text(encoding="utf-8")
        self.assertGreaterEqual(cmake.count('KOVA_MACOS_DEPLOYMENT_TARGET="${CMAKE_OSX_DEPLOYMENT_TARGET}"'), 2)

    def test_arm64_obj_single_pass_compact_unwind(self) -> None:
        src = (ROOT / "compiler" / "direct_aarch64" / "arm64_obj.kova").read_text(encoding="utf-8")
        self.assertEqual(src.count("derive_arm64_compact_unwind(unit,"), 1)

    def test_verify_cores_prove_with_timeout_30000(self) -> None:
        kova = self._require_kova()
        cores = _resolve_verify_cores_dir()
        if cores is None:
            self.fail("verify_cores directory not found (expected compiler/v2/verify_cores or KOVA_VERIFY_CORES_DIR)")
        env = dict(os.environ, KOVA_VERIFY_JOBS="1")
        for name in ("cursor_bounds.kova", "request_fsm.kova", "worker_slot_fsm.kova"):
            path = cores / name
            self.assertTrue(path.is_file(), f"missing expected verify_cores fixture: {path}")
            proc = subprocess.run(
                [str(kova), "verify", "--timeout-ms", "30000", "--json", str(path)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{name} failed:\n{proc.stdout[-800:]}\n{proc.stderr[-800:]}")
            report = json.loads(proc.stdout)
            self.assertEqual(report.get("status"), "proved", name)

    def test_direct_native_and_inprocess_lld_build_and_run(self) -> None:
        kova = self._require_kova()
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
                        str(kova),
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
    def test_macos_lazy_shim_deployment_target_matches_shared_bridge(self) -> None:
        kova = self._require_kova()
        dylib = kova.parent / "libkova_llvm_bridge.dylib"
        if not dylib.is_file():
            self.fail(f"libkova_llvm_bridge.dylib not found alongside KOVA_BIN: {dylib}")
        # Query shared bridge default triple.
        lib = ctypes.CDLL(str(dylib))
        buf = ctypes.create_string_buffer(256)
        self.assertEqual(lib.kova_llvm_bridge_default_host_triple(buf, 256), 0)
        shared_triple = buf.value.decode("utf-8")
        deploy_target = _read_cmake_deployment_target(kova.parent)

        bridge_dir = ROOT / "compiler" / "backend" / "llvm" / "bridge"
        with tempfile.TemporaryDirectory() as tmp:
            driver = Path(tmp) / "triple_check.c"
            exe = Path(tmp) / "triple_check"
            driver.write_text(
                '#include "llvm_bridge.h"\n'
                "#include <stdio.h>\n"
                "int main(void) {\n"
                "  char buf[256];\n"
                "  if (kova_llvm_bridge_default_host_triple(buf, sizeof(buf)) != 0) return 1;\n"
                '  puts(buf);\n'
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            # 1) Compile lazy shim with the exact same CMAKE_OSX_DEPLOYMENT_TARGET
            #    as the shared bridge build and verify identical triple output.
            cc_args = ["cc", "-I", str(bridge_dir)]
            if deploy_target:
                cc_args.append(f'-DKOVA_MACOS_DEPLOYMENT_TARGET="{deploy_target}"')
            cc_args.extend([str(bridge_dir / "llvm_bridge_lazy.c"), str(driver), "-o", str(exe)])
            subprocess.run(cc_args, check=True, capture_output=True, text=True)
            out_matching = subprocess.run([str(exe)], check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(out_matching, shared_triple)

            # 2) Explicit KOVA_MACOS_DEPLOYMENT_TARGET="14.0": must emit *-apple-macosx14.0.
            subprocess.run(
                [
                    "cc",
                    '-DKOVA_MACOS_DEPLOYMENT_TARGET="14.0"',
                    "-I",
                    str(bridge_dir),
                    str(bridge_dir / "llvm_bridge_lazy.c"),
                    str(driver),
                    "-o",
                    str(exe),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            out_target = subprocess.run([str(exe)], check=True, capture_output=True, text=True).stdout.strip()
            arch = shared_triple.split("-", 1)[0]
            self.assertEqual(out_target, f"{arch}-apple-macosx14.0")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS only")
    def test_macos_macho_stack_patch_passes_codesign_verify(self) -> None:
        kova = self._require_kova()
        dylib = kova.parent / "libkova_llvm_bridge.dylib"
        if not dylib.is_file():
            self.fail(f"libkova_llvm_bridge.dylib not found alongside KOVA_BIN: {dylib}")

        class BridgeError(ctypes.Structure):
            _fields_ = [("message", ctypes.c_char * 512)]

        class BridgeTarget(ctypes.Structure):
            _fields_ = [("kind", ctypes.c_uint32), ("triple", ctypes.c_char_p)]

        class BridgeLinkOpts(ctypes.Structure):
            _fields_ = [
                ("target", BridgeTarget),
                ("kind", ctypes.c_uint32),
                ("output_path", ctypes.c_char_p),
                ("arguments", ctypes.POINTER(ctypes.c_char_p)),
                ("argument_count", ctypes.c_size_t),
            ]

        sdk = subprocess.run(
            ["xcrun", "--show-sdk-path"], check=True, capture_output=True, text=True
        ).stdout.strip()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src = tmp_dir / "main.c"
            obj = tmp_dir / "main.o"
            exe = tmp_dir / "patched_exe"
            src.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            subprocess.run(["cc", "-c", str(src), "-o", str(obj)], check=True)

            lib = ctypes.CDLL(str(dylib))
            lib.kova_llvm_bridge_default_host_triple.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
            lib.kova_llvm_bridge_default_host_triple.restype = ctypes.c_int32
            lib.kova_llvm_bridge_link_native.argtypes = [
                ctypes.POINTER(BridgeLinkOpts),
                ctypes.POINTER(BridgeError),
            ]
            lib.kova_llvm_bridge_link_native.restype = ctypes.c_int32

            triple_buf = ctypes.create_string_buffer(256)
            self.assertEqual(lib.kova_llvm_bridge_default_host_triple(triple_buf, 256), 0)
            argv = [
                "-syslibroot",
                sdk,
                "-stack_size",
                "0x2000000",
                str(obj),
                "-lSystem",
            ]
            c_args = (ctypes.c_char_p * len(argv))(*[a.encode("utf-8") for a in argv])
            opts = BridgeLinkOpts(
                BridgeTarget(1, triple_buf.value),
                1,
                str(exe).encode("utf-8"),
                c_args,
                len(argv),
            )
            err = BridgeError()
            rc = lib.kova_llvm_bridge_link_native(ctypes.byref(opts), ctypes.byref(err))
            self.assertEqual(rc, 0, err.message.decode("utf-8", errors="replace"))

            otool = subprocess.run(["otool", "-l", str(exe)], check=True, capture_output=True, text=True).stdout
            self.assertRegex(otool, r"cmd LC_MAIN[\s\S]*?stacksize\s+33554432")
            sign = subprocess.run(
                ["codesign", "-v", "--strict", str(exe)], capture_output=True, text=True, check=False
            )
            self.assertEqual(sign.returncode, 0, sign.stderr)
            run = subprocess.run([str(exe)], capture_output=True, text=True, check=False)
            self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == "__main__":
    unittest.main()
