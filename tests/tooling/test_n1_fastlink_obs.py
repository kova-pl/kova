#!/usr/bin/env python3
"""Track N1 regression suite: trusted local CAS, safe in-process lldMain, fast obs sidecar, and --verify-cache."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import platform
import stat
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def _exe(base: Path, name: str) -> Path:
    return base / (f"{name}.exe" if os.name == "nt" else name)


def _resolve_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"KOVA_BIN does not exist: {p}")
        return p
    exe_name = "kova.exe" if os.name == "nt" else "kova"
    for cand in (ROOT / "build" / exe_name, ROOT / "build" / "local-dev" / exe_name):
        if cand.is_file():
            return cand.resolve()
    raise FileNotFoundError("kova binary not found (set KOVA_BIN)")


def _macho_uuid(exe: Path) -> bytes:
    data = exe.read_bytes()
    ncmds, = struct.unpack_from("<I", data, 16)
    at = 32
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, at)
        if cmd == 0x1B:
            return data[at + 8 : at + 24]
        at += size
    raise AssertionError("LC_UUID not found in Mach-O executable")


def _parse_kovsym(data: bytes) -> tuple[bytes, list[tuple[int, int, str]]]:
    magic, ver, _mach, _kind, id_len, _res = struct.unpack_from("<8sHHBBH", data, 0)
    assert magic == b"KOVSYM01", f"bad magic: {magic!r}"
    assert ver == 1, f"bad version: {ver}"
    build_id = data[16 : 16 + id_len]
    nl, nr, nf, np, str_size = struct.unpack_from("<5I", data, 48)
    rows_off = 80 + nl * 20
    fns_off = rows_off + nr * 20
    strings_off = fns_off + 8 * (nf + np)
    assert len(data) == strings_off + str_size
    out: list[tuple[int, int, str]] = []
    prev_end = 0
    for i in range(nr):
        start, stop, file_idx, fn_idx, _line = struct.unpack_from("<5I", data, rows_off + 20 * i)
        assert prev_end <= start < stop, f"bad RVA range {i}: {prev_end}, {start}, {stop}"
        assert file_idx < np and fn_idx < nf
        prev_end = stop
        s_off, s_len = struct.unpack_from("<II", data, fns_off + fn_idx * 8)
        name = data[strings_off + s_off : strings_off + s_off + s_len].decode("utf-8", errors="replace")
        out.append((start, stop, name))
    return build_id, out


class TrackN1FastlinkAndCasTests(unittest.TestCase):
    def setUp(self) -> None:
        self.kova = _resolve_kova()

    def _base_env(self, cache_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ)
        env["KOVA_DAEMON"] = "0"
        env["KOVA_GLOBAL_CACHE_DIR"] = str(cache_dir)
        env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
        env.pop("KOVA_LLVM_INPROCESS", None)
        env.pop("KOVA_LLVM_BRIDGE_WORKER_EXE", None)
        env.pop("KOVA_OBS_FULL_OSO", None)
        if extra:
            env.update(extra)
        return env

    def test_verify_cache_cli_flag(self) -> None:
        with tempfile.TemporaryDirectory(prefix="n1-verify-cache-") as tmp:
            td = Path(tmp).resolve()
            cache = td / "cache"
            src = td / "main.kova"
            exe = _exe(td, "app")
            src.write_text("fn main() -> i32 { return 0 }\n", encoding="utf-8")
            env = self._base_env(cache)

            r_check = subprocess.run(
                [str(self.kova), "check", "--verify-cache", str(src)],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r_check.returncode, 0, r_check.stderr)

            r_build = subprocess.run(
                [str(self.kova), "build", "--verify-cache", str(src), "-o", str(exe)],
                env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r_build.returncode, 0, r_build.stderr)
            self.assertEqual(subprocess.run([str(exe)], timeout=30).returncode, 0)

            r_bad = subprocess.run(
                [str(self.kova), "fmt", "--verify-cache", str(src)],
                env=env, capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(r_bad.returncode, 0, "fmt should reject --verify-cache")

    def test_inprocess_lld_parity_and_error_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="n1-lld-") as tmp:
            td = Path(tmp).resolve()
            cache = td / "cache"
            src = td / "ok.kova"
            src.write_text(
                "fn add(a: i64, b: i64) -> i64 { return a + b }\n"
                "fn main() -> i32 { return if add(20, 22) == 42 { 0 } else { 1 } }\n",
                encoding="utf-8",
            )
            out_inproc = _exe(td, "app_inproc")
            out_worker = _exe(td, "app_worker")

            r1 = subprocess.run(
                [str(self.kova), "build", str(src), "-o", str(out_inproc), "--timings", "--format=json"],
                env=self._base_env(cache), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            timings = json.loads(r1.stdout.strip().splitlines()[-1])
            self.assertGreater(timings.get("lld_link_us", 0), 0)
            self.assertEqual(subprocess.run([str(out_inproc)], timeout=30).returncode, 0)

            r2 = subprocess.run(
                [str(self.kova), "build", str(src), "-o", str(out_worker)],
                env=self._base_env(cache, {"KOVA_LLVM_INPROCESS": "0", "KOVA_NO_CACHE": "1"}),
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(subprocess.run([str(out_worker)], timeout=30).returncode, 0)

            # Undefined symbol must fail cleanly without crashing in-process LLD.
            bad_src = td / "undef.kova"
            bad_src.write_text(
                'extern "C" fn n1_missing_symbol_xyz_999() -> i64\n'
                "fn main() -> i32 { return if unsafe { n1_missing_symbol_xyz_999() } == 0 { 0 } else { 1 } }\n",
                encoding="utf-8",
            )
            r_fail = subprocess.run(
                [str(self.kova), "build", str(bad_src), "-o", str(_exe(td, "bad_app"))],
                env=self._base_env(cache, {"KOVA_NO_CACHE": "1"}),
                capture_output=True, text=True, timeout=120,
            )
            self.assertGreater(r_fail.returncode, 0, "expected clean non-zero link error, not signal")
            self.assertIn("n1_missing_symbol_xyz_999", r_fail.stdout + r_fail.stderr)

            # Unwritable output path (parent is a regular file) must exit cleanly with captured diagnostic
            # and keep JSON diagnostic stream clean.
            blocker = td / "not_a_dir"
            blocker.write_text("x", encoding="utf-8")
            r_fatal = subprocess.run(
                [str(self.kova), "build", "--format=json", str(src), "-o", str(_exe(blocker, "app"))],
                env=self._base_env(cache, {"KOVA_NO_CACHE": "1"}),
                capture_output=True, text=True, timeout=120,
            )
            self.assertGreater(r_fatal.returncode, 0, "expected clean non-zero exit on unwritable output path")
            combined_fatal = r_fatal.stdout + r_fatal.stderr
            self.assertTrue(len(combined_fatal.strip()) > 0, "expected diagnostic message on fatal link failure")

            # Corrupt .o passed via --link-lib triggers fatal LLD archive/object error; must recover cleanly.
            corrupt_obj = td / "corrupt.o"
            corrupt_obj.write_bytes(b"NOT_A_VALID_OBJECT_FILE_1234567890")
            r_corrupt = subprocess.run(
                [str(self.kova), "build", str(src), "--link-lib", str(corrupt_obj), "-o", str(_exe(td, "corrupt_app"))],
                env=self._base_env(cache, {"KOVA_NO_CACHE": "1"}),
                capture_output=True, text=True, timeout=120,
            )
            self.assertGreater(r_corrupt.returncode, 0, "expected clean non-zero exit on corrupt object")
            self.assertTrue(len((r_corrupt.stdout + r_corrupt.stderr).strip()) > 0)

    @unittest.skipUnless(platform.system() == "Darwin", "macOS shared bridge ctypes probe")
    def test_inprocess_lld_fatal_captured_and_poison_latch(self) -> None:
        dylib = self.kova.parent / "libkova_llvm_bridge.dylib"
        if not dylib.is_file():
            self.skipTest(f"libkova_llvm_bridge.dylib not found alongside {self.kova}")
        with tempfile.TemporaryDirectory(prefix="n1-bridge-fatal-") as tmp:
            td = Path(tmp).resolve()
            corrupt = td / "bad.o"
            corrupt.write_bytes(b"CORRUPT_MACHO_OBJECT_BYTES")
            missing_out = td / "nonexistent_dir_xyz" / "out_exe"
            probe = f"""
import ctypes, sys
class Err(ctypes.Structure):
    _fields_ = [("message", ctypes.c_char * 512)]
class Target(ctypes.Structure):
    _fields_ = [("kind", ctypes.c_uint32), ("triple", ctypes.c_char_p)]
class Opts(ctypes.Structure):
    _fields_ = [
        ("target", Target),
        ("kind", ctypes.c_uint32),
        ("output_path", ctypes.c_char_p),
        ("arguments", ctypes.POINTER(ctypes.c_char_p)),
        ("argument_count", ctypes.c_size_t),
    ]
lib = ctypes.CDLL({str(dylib)!r})
lib.kova_llvm_bridge_link_native.argtypes = [ctypes.POINTER(Opts), ctypes.POINTER(Err)]
lib.kova_llvm_bridge_link_native.restype = ctypes.c_int32
args = (ctypes.c_char_p * 1)({str(corrupt)!r}.encode())
# KOVA_LLVM_BRIDGE_NATIVE = 1, KOVA_LLVM_BRIDGE_NATIVE_EXECUTABLE = 1
opts = Opts(Target(1, None), 1, {str(missing_out)!r}.encode(), args, 1)
err = Err()
st1 = lib.kova_llvm_bridge_link_native(ctypes.byref(opts), ctypes.byref(err))
msg1 = err.message.decode("utf-8", errors="replace")
assert st1 == 7, (st1, msg1)  # KOVA_LLVM_BRIDGE_LINK_FAILED
assert "expected a native link kind" not in msg1, msg1
assert len(msg1.strip()) > 0, msg1
# Second call in same process must cleanly return LINK_FAILED (7) or INTERNAL_ERROR (8, lld_poisoned:).
err2 = Err()
st2 = lib.kova_llvm_bridge_link_native(ctypes.byref(opts), ctypes.byref(err2))
msg2 = err2.message.decode("utf-8", errors="replace")
assert st2 in (7, 8), (st2, msg2)
if st2 == 8:
    assert "lld_poisoned:" in msg2, msg2
else:
    assert len(msg2.strip()) > 0, msg2
print("OK", st1, st2, msg1[:120])
"""
            r = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, f"stdout={r.stdout}\nstderr={r.stderr}")
            self.assertEqual(r.stderr.strip(), "", f"LLD leaked raw diagnostics to stderr: {r.stderr!r}")
            self.assertIn("OK 7 ", r.stdout)

    def test_trusted_cas_no_temp_leftovers_and_posix_readonly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="n1-cas-") as tmp:
            td = Path(tmp).resolve()
            cache = td / "cache"
            src = td / "cas_test.kova"
            exe = _exe(td, "cas_app")
            src.write_text("fn helper(x: i64) -> i64 { return x * 3 + 1 }\nfn main() -> i32 { return if helper(5) == 16 { 0 } else { 1 } }\n", encoding="utf-8")
            env = self._base_env(cache)

            for _ in range(2):
                r = subprocess.run(
                    [str(self.kova), "build", str(src), "-o", str(exe)],
                    env=env, capture_output=True, text=True, timeout=120,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(subprocess.run([str(exe)], timeout=30).returncode, 0)

            self.assertEqual(list(cache.rglob(".ktmp-*")), [], "no leftover .ktmp-* files in cache")
            self.assertEqual(list(cache.rglob(".keel-*")), [], "no leftover .keel-* files in cache")
            self.assertEqual(list(td.glob(".ktmp-*")), [], "no leftover .ktmp-* files in output dir")
            self.assertEqual(list(td.glob(".keel-*")), [], "no leftover .keel-* files in output dir")
            if os.name == "posix":
                cas_blobs = [
                    p for p in cache.rglob("*")
                    if p.is_file()
                    and "tmp" not in p.relative_to(cache).parts
                    and ("cas" in p.relative_to(cache).parts or ("m22-obj" in p.relative_to(cache).parts and p.suffix == ".o"))
                ]
                self.assertGreater(len(cas_blobs), 0, "expected published CAS/object blobs")
                for blob in cas_blobs:
                    self.assertEqual(stat.S_IMODE(blob.stat().st_mode), 0o444, f"expected 0444 on {blob}")

    @unittest.skipUnless(platform.system() == "Darwin", "macOS Mach-O N_OSO fast path")
    def test_macos_multipage_obs_fast_sidecar(self) -> None:
        with tempfile.TemporaryDirectory(prefix="n1-multi-obs-") as tmp:
            td = Path(tmp).resolve()
            cache = td / "cache"
            proj = td / "proj"
            (proj / "src").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod { name: "n1_multi", version: "0.1.0", kova: "0.5.3", paths: ["src"] }\n',
                encoding="utf-8",
            )
            imports: list[str] = []
            calls: list[str] = []
            for i in range(20):
                pkg_dir = proj / "src" / f"p{i}"
                pkg_dir.mkdir(parents=True)
                (pkg_dir / f"p{i}.kova").write_text(
                    f"package p{i}\npub fn n1_marker_pkg_{i}(x: i64) -> i64 {{ return x + {i + 1} }}\n",
                    encoding="utf-8",
                )
                imports.append(f"import p{i}.{{n1_marker_pkg_{i}}}")
                calls.append(f"s = n1_marker_pkg_{i}(s)")
            (proj / "src" / "main.kova").write_text(
                "package main\n"
                + "\n".join(imports)
                + "\nfn main() -> i32 {\n    let mut s: i64 = 0\n    "
                + "\n    ".join(calls)
                + "\n    return if s == 210 { 0 } else { 1 }\n}\n",
                encoding="utf-8",
            )
            exe = td / "multi_app"
            sym = Path(str(exe) + ".kova_sym")
            env = self._base_env(cache, {"KOVA_OBS_SYMBOL_INDEX": str(td / "obs_index.json")})
            r = subprocess.run(
                [str(self.kova), "build", str(proj / "src" / "main.kova"), "-o", str(exe)],
                cwd=proj, env=env, capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(subprocess.run([str(exe)], timeout=30).returncode, 0)
            self.assertTrue(sym.is_file(), "expected .kova_sym sidecar on multi-package build")
            uuid = _macho_uuid(exe)
            build_id, rows = _parse_kovsym(sym.read_bytes())
            self.assertEqual(build_id, uuid)
            names = [name for _, _, name in rows]
            self.assertTrue(any("n1_marker_pkg_0" in n for n in names), "missing marker symbol in .kova_sym")
            self.assertTrue(any("n1_marker_pkg_19" in n for n in names), "missing marker symbol in .kova_sym")

            # --obs=off removes .kova_sym cleanly.
            r_off = subprocess.run(
                [str(self.kova), "build", "--obs=off", str(proj / "src" / "main.kova"), "-o", str(exe)],
                cwd=proj, env=env, capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(r_off.returncode, 0, r_off.stderr)
            self.assertFalse(sym.exists())

    def test_verify_cache_detects_and_repairs_corrupted_obj_and_output(self) -> None:
        """--verify-cache / KOVA_VERIFY_CACHE=1 bypasses stat-only shortcuts and repairs corrupted cached .o and output."""
        with tempfile.TemporaryDirectory(prefix="n1-verify-cache-") as tmp:
            td = Path(tmp).resolve()
            cache = td / "cache"
            src = td / "main.kova"
            src.write_text('package main\nfn main() -> i32 { println("verify-ok"); return 0 }\n', encoding="utf-8")
            exe = _exe(td, "app")
            env = self._base_env(cache)
            r1 = subprocess.run(
                [str(self.kova), "build", str(src), "-o", str(exe)],
                cwd=td, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(subprocess.run([str(exe)], capture_output=True, text=True, timeout=30).stdout.strip(), "verify-ok")

            # Corrupt every cached .o file AND corrupt the output binary (preserving size).
            obj_files = [p for p in cache.rglob("*.o") if p.is_file()]
            self.assertGreater(len(obj_files), 0, "expected cached .o files")
            for obj in obj_files:
                st = obj.stat()
                os.chmod(obj, 0o644)
                obj.write_bytes(b"\x00" * st.st_size)
                os.chmod(obj, 0o444)
            exe_st = exe.stat()
            exe.write_bytes(b"\x00" * exe_st.st_size)

            # Rebuilding with --verify-cache must bypass stat-only shortcuts, re-emit clean .o, and repair output.
            r2 = subprocess.run(
                [str(self.kova), "build", "--verify-cache", str(src), "-o", str(exe)],
                cwd=td, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            run2 = subprocess.run([str(exe)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            self.assertEqual(run2.returncode, 0, run2.stderr)
            self.assertEqual(run2.stdout.strip(), "verify-ok")


if __name__ == "__main__":
    unittest.main()
