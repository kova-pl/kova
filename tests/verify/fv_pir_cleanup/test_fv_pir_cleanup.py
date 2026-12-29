"""Run with KOVA_BIN set to a Stage-1 compiler, from any working directory."""

import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova"))).resolve()


def invoke(tmp, *args, **settings):
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
               KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
               KOVA_NO_CACHE="1", KEEL_NO_CACHE="1", KOVA_CLEANUP_VERIFY="1")
    log = tmp / "compiler.log"
    with log.open("wb") as stream:
        result = subprocess.run([KOVA, *args], cwd=ROOT, env=env | settings,
                                stdout=stream, stderr=subprocess.STDOUT, timeout=270)
    if result.returncode:
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        raise AssertionError("\n".join(tail))


class CompilerTests(unittest.TestCase):
    def test_reserved_field_store(self):
        # The bootstrap binary predates the fix. Run the checkout's verifier
        # directly on both its output and a copy without the first store.
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            output = tmp / "fields.cbpir"
            invoke(tmp, "check", HERE / "replacement.kova", f"--emit-cbpir={output}",
                   KOVA_CLEANUP_VERIFY="0")
            blob = bytearray(output.read_bytes())
            good, bad = tmp / "good.hex", tmp / "bad.hex"
            good.write_text(blob.hex(), encoding="utf-8", newline="\n")
            _, _, start, count = struct.unpack_from("<IIQQ", blob, 64 + 24 * 9)
            _, _, extra, _ = struct.unpack_from("<IIQQ", blob, 64 + 24 * 10)
            stores = []
            for pos in range(start, start + 32 * count, 32):
                op, _, _, _, arg = struct.unpack_from("<HH3I", blob, pos)
                if op == 52 and struct.unpack_from("<I", blob, extra + 4 * arg)[0] == 1:
                    stores.append(pos)  # SET XTAG_VALUE, not a flag assignment
            self.assertEqual(len(stores), 2)
            struct.pack_into("<H", blob, stores[0], 0)  # NOP
            bad.write_text(blob.hex(), encoding="utf-8", newline="\n")
            invoke(tmp, "test", "--opt=0", HERE / "replacement_test.kova",
                   FV_INPUT=str(good), FV_NO_STORE=str(bad), KOVA_CLEANUP_VERIFY="0")


if __name__ == "__main__":
    unittest.main()
