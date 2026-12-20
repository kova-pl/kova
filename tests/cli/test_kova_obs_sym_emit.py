"""Compare KOVSYM01 with the final Mach-O before and after stripping."""

import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import tempfile
import unittest


KOVA_OBS_BIN = Path(__file__).resolve().parents[2] / "build/kova"
KOVA_OBS_SOURCE = """
fn kova_obs_marker(n: i64, m: i64) -> i64 {
    if n == 0 { return m + 1 }
    if m == 0 { return kova_obs_marker(n - 1, 1) }
    return kova_obs_marker(n - 1, kova_obs_marker(n, m - 1))
}
fn main() -> i64 { return kova_obs_marker(3, 3) }
"""


def kova_obs_macho(exe):
    data = exe.read_bytes()
    count, = struct.unpack_from("<I", data, 16)
    at = 32
    uuid = base = None
    for _ in range(count):
        cmd, size = struct.unpack_from("<II", data, at)
        if cmd == 0x1B:
            uuid = data[at + 8:at + 24]
        if cmd == 0x19 and data[at + 8:at + 15] == b"__TEXT\0":
            base, = struct.unpack_from("<Q", data, at + 24)
        at += size
    symbols = subprocess.check_output(["nm", "-n", exe], text=True, timeout=240)
    address = next(int(row.split()[0], 16) for row in symbols.splitlines()
                   if row.endswith("kova_obs_marker"))
    return uuid, address - base


@unittest.skipUnless(platform.system() == "Darwin", "Mach-O integration")
class KovaObsSymEmit(unittest.TestCase):
    def test_kova_obs_release(self):
        with tempfile.TemporaryDirectory(prefix="kova_obs_", dir="/tmp") as tmp:
            root = Path(tmp).resolve()
            src = root / "kova_obs_main.kova"
            src.write_text(KOVA_OBS_SOURCE)
            exe = root / "kova_obs_app"
            sym = exe.with_suffix(".kova_sym")
            index = root / "kova_obs_index.json"
            env = dict(os.environ, KOVA_DAEMON="0", KOVA_OBS_SYMBOL_INDEX=str(index),
                       KOVA_DAEMON_SOCK=str(root / "kova_obs_daemon.sock"))

            def kova_obs_run(*args):
                result = subprocess.run([KOVA_OBS_BIN, *args], env=env, capture_output=True,
                                        text=True, timeout=240)
                self.assertEqual(result.returncode, 0, result.stderr[-2000:])
                return result.stdout

            args = ("build", "-O2", src, "-o", exe)
            kova_obs_run(*args)
            uuid, rva = kova_obs_macho(exe)
            data = sym.read_bytes()
            self.assertEqual(struct.unpack_from("<8sHHBBH", data),
                             (b"KOVSYM01", 1, 1 if platform.machine() == "arm64" else 2, 2, 16, 0))
            self.assertEqual(data[16:48], uuid + bytes(16))
            self.assertEqual(data[68:80], bytes(12))
            self.assertNotIn(os.fsencode(root), data)
            self.assertNotIn(os.fsencode(Path.home().parent) + b"/", data)
            self.assertFalse(exe.with_suffix(".dSYM").exists())
            entries = json.loads(index.read_text())
            self.assertEqual(entries[0]["build_id_hex"], uuid.hex())
            self.assertEqual(entries[0]["build_id_kind"], 2)
            self.assertEqual(entries[0]["exe_path"], str(exe))
            self.assertEqual(entries[0]["kova_sym_path"], str(sym))
            self.assertEqual(json.loads(kova_obs_run("daemon", "symbols", "--json")), entries)
            try:
                kova_obs_run("daemon", "start")
                self.assertEqual(json.loads(kova_obs_run("daemon", "symbols", "--json")), entries)
            finally:
                kova_obs_run("daemon", "stop")

            index.unlink()
            kova_obs_run(*args)
            self.assertEqual(json.loads(index.read_text()), entries)
            sym.unlink()
            kova_obs_run(*args)
            self.assertEqual(sym.read_bytes(), data)
            subprocess.run(["strip", exe], check=True, timeout=240)
            self.assertEqual(sym.read_bytes(), data)
            nl, nr, nf, np, size = struct.unpack_from("<5I", data, 48)
            rows = 80 + nl * 20
            functions = rows + nr * 20
            strings = functions + 8 * (nf + np)
            self.assertEqual(len(data), strings + size)
            end = 0
            found = False
            for i in range(nr):
                start, stop, file_idx, fn_idx, _ = struct.unpack_from("<5I", data, rows + 20 * i)
                self.assertLessEqual(end, start)
                self.assertLess(start, stop)
                self.assertLess(file_idx, np)
                self.assertLess(fn_idx, nf)
                end = stop
                if start == rva:
                    off, length = struct.unpack_from("<II", data, functions + fn_idx * 8)
                    name = data[strings + off:strings + off + length]
                    self.assertTrue(name.endswith(b"kova_obs_marker"), name)
                    found = True
            self.assertTrue(found)
            kova_obs_run(*args, "--obs=off")
            self.assertFalse(sym.exists())
            self.assertEqual(json.loads(index.read_text()), [])
            kova_obs_run(*args, "--obs=train")
            self.assertTrue(sym.is_file())
            sym.unlink()
            sym.mkdir()
            kova_obs_run(*args)
            self.assertTrue(exe.is_file())
            sym.rmdir()
            kova_obs_run("build", "-O3", "--release-symbols=line-tables", src, "-o", exe)
            self.assertTrue(exe.with_suffix(".dSYM").is_dir())
            self.assertEqual(json.loads(index.read_text())[0]["debug_path"], str(exe) + ".dSYM")
            self.assertIn(b"kova_obs_marker", sym.read_bytes())

    def test_kova_obs_object_lines(self):
        with tempfile.TemporaryDirectory(prefix="kova_obs_", dir="/tmp") as tmp:
            root = Path(tmp).resolve()
            src = root / "kova_obs_main.kova"
            src.write_text(KOVA_OBS_SOURCE)
            exe = root / "kova_obs_debug"
            env = dict(os.environ, KOVA_DAEMON="0",
                       KOVA_OBS_SYMBOL_INDEX=str(root / "kova_obs_index.json"))
            subprocess.run([KOVA_OBS_BIN, "build", "--opt=0", "--backend=llvm", src, "-o", exe],
                           env=env, check=True, timeout=240)
            _, rva = kova_obs_macho(exe)
            data = exe.with_suffix(".kova_sym").read_bytes()
            self.assertNotIn(os.fsencode(root), data)
            nl, nr, nf, np, _ = struct.unpack_from("<5I", data, 48)
            rows = 80 + nl * 20
            files = rows + nr * 20 + nf * 8
            strings = files + np * 8
            for i in range(nr):
                start, _, file_idx, _, line = struct.unpack_from("<5I", data, rows + 20 * i)
                if start == rva:
                    self.assertGreater(line, 0)
                    off, length = struct.unpack_from("<II", data, files + file_idx * 8)
                    self.assertEqual(data[strings + off:strings + off + length], src.name.encode())
                    return
            self.fail("missing debug marker")
