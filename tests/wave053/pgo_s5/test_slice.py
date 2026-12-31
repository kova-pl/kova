"""Exercise the v2 report boundary and the native runtime producer."""
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BUILD = Path(os.environ.get("KOVA_BUILD_DIR", ROOT / "build")).resolve()
KOVA = Path(os.environ.get("KOVA_BIN", BUILD / "kova")).resolve()
HINTS = ("evaluate_growth", "early_oversized", "cold_error", "resume_locality",
         "investigate_fallback")


class Feedback(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=os.environ.get("KOVA_TEST_TMPDIR"))
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)

    def invoke(self, *args, error=None):
        result = subprocess.run(
            args, cwd=self.work, capture_output=True, timeout=270,
            env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                     KOVA_CGU_COUNT="1", KOVA_CGU_JOBS="2"),
        )
        log = (result.stdout + result.stderr)[-4000:]
        if error is None:
            self.assertEqual(result.returncode, 0, log)
        else:
            self.assertGreater(result.returncode, 0, log)
            self.assertIn(error.encode(), log)
        return result.stdout

    def test_aliases(self):
        (self.work / "sub").mkdir()
        names = ["./result.kpgo", "sub/../result.kpgo"]
        if os.name != "nt":
            (self.work / "link").symlink_to(self.work, target_is_directory=True)
            names.append("link/result.kpgo")
        for name in names:
            self.invoke(KOVA, "pgo", "from-obs", "--map", "missing", "--kobs", "missing",
                        "--out", "result.kpgo", "--report", name, error="report aliases profile")
        self.assertFalse((self.work / "result.kpgo").exists())
        app = self.work / "app.kova"
        app.write_text("fn main() {}\n")
        for dest in ("./app", "app.kova_sym", "sub/../app.cbpir", "app.kova", "input"):
            self.invoke(KOVA, "build", app, "-o", "app", "--emit-cbpir", "app.cbpir",
                        "--pgo-map", dest, "--pgo-use", "input", "--pgo-report", "report",
                        error="output aliases")
        self.assertEqual(app.read_text(), "fn main() {}\n")
        self.assertFalse((self.work / "app").exists())

    def test_duplicate_options(self):
        for flag in ("--pgo-use", "--pgo-report", "--pgo-map", "--pgo-min-match"):
            with self.subTest(flag=flag):
                self.invoke(KOVA, "build", HERE / "feedback.kova", flag, "1", flag + "=2",
                            error="duplicate option " + flag)
        self.invoke(KOVA, "build", HERE / "feedback.kova", "--pgo-strict", "--pgo-strict",
                    error="duplicate option --pgo-strict")

    def native(self, *flags):
        exe = self.work / "runtime"
        libs = [BUILD / f"libkova_{name}.a" for name in ("rt", "rt_core", "rt", "crypto_rt")]
        if sys.platform == "darwin":
            # Kova archives contain packed pointers that ld cannot chain.
            flags = (*flags, "-Wl,-no_fixup_chains")
        self.invoke(os.environ.get("CC", "cc"), "-std=c99", "-Wall", "-Wextra", "-Werror",
                    "-I", ROOT / "runtime/abi/include", *flags, HERE / "runtime.c", *libs, "-lpthread", "-lm", "-o", exe)
        return self.invoke(exe)

    @unittest.skipIf(os.name == "nt", "requires POSIX sanitizer runtimes")
    def test_sanitizers(self):
        for mode in ("address,undefined", "thread"):
            with self.subTest(mode=mode):
                self.assertEqual(len(self.native("-g", "-fsanitize=" + mode,
                                                "-fno-sanitize-recover=all")), 64)

    def test_native_feedback(self):
        (self.work / "counters").write_bytes(self.native())

        # Minimal Mach-O with two different dispatch owners at 256 and
        # duplicate entries for one unambiguous symbol at 272.
        image = bytearray(384)
        struct.pack_into("<6I", image, 0, 0xfeedfacf, 0x100000c, 0, 2, 3, 200)
        struct.pack_into("<II16s", image, 32, 0x19, 152, b"__TEXT")
        struct.pack_into("<I", image, 96, 1)
        struct.pack_into("<16s16sQQ", image, 104, b"__text", b"__TEXT", 256, 32)
        struct.pack_into("<II16s", image, 184, 0x1b, 24, b"folded")
        names = b"_work\0_work$sl_resume\0"
        struct.pack_into("<6I", image, 208, 2, 24, 232, 4, 296, len(names))
        image[296:296 + len(names)] = names
        for i, name in enumerate((0, 6, 0, 0)):
            struct.pack_into("<IBBHQ", image, 232 + i * 16, name, 14, 1, 0, 256 + i // 2 * 16)
        (self.work / "folded").write_bytes(image)
        exe = self.work / "feedback"
        self.invoke(KOVA, "build", "--opt=0", HERE / "feedback.kova", "-o", exe)
        obs, summary, match, off, fallback, quality, stale, lost = map(json.loads, self.invoke(exe).splitlines())
        self.assertEqual((fallback["changed"], fallback["slow_changed"]), (1, 1))
        self.assertEqual(quality["slow_changed"], 2)
        self.assertEqual(quality["flags"][0] ^ quality["flags"][1], 16)
        self.assertEqual(quality["dropped"], [0, 7])
        self.assertEqual((obs["attributed"], obs["unknown"]), (0, 2))
        self.assertEqual((obs["poll_elapsed_ns"], obs["unknown_poll_elapsed_ns"]), (0, 165))
        for key in ("cpu_ns", "entries", "branch_probability"):
            self.assertIsNone(obs[key])
        self.assertEqual(summary["slow"][3]["values"], [None] * 12)
        self.assertEqual(summary["feedback"], match["feedback"])
        self.assertFalse(match["feedback"]["release"]["certified"])
        # Process, exact function, exact site, sampled site.
        for report, expected in [(match["feedback"], [False, True, True, False]),
                                 (off["feedback"], [False] * 4),
                                 (stale, [False, True, False, False]),
                                 (lost, [False] * 4)]:
            for hint in HINTS:
                self.assertEqual([row[hint] for row in report["decisions"]], expected, hint)


if __name__ == "__main__":
    unittest.main()
