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

    def build_map(self, *flags):
        (self.work / "app.kova").write_text(
            'package app\n@export("work")\npub fn work(n: i32) -> i32 { return n + 1 }\n'
            'fn main() -> i32 { return work(0) - 1 }\n')
        self.invoke(KOVA, "build", "app.kova", *flags, "--pgo-map", "app.map", "-o", "app")
        return (self.work / "app.map").read_bytes()

    def capture(self, data, dropped=0, mismatch=False):
        nr, = struct.unpack_from("<I", data, 148)
        ranges = list(struct.iter_unpack("<III", data[160:160 + 12 * nr]))
        loc = next(start for start, _, owner in ranges if owner != 0xffffffff)
        # The worker retains sequences [5,7) in a three-slot ring. The
        # merged dump instead reserves slot zero for the redundant epoch.
        wire = bytearray(128 + 3 * 32)
        struct.pack_into("<4sHH", wire, 0, b"KOBS", 2, 128)
        wire[8:12] = data[16:20]
        struct.pack_into("<IQ", wire, 12, 2, struct.unpack_from("<I", data, 12)[0])
        wire[24:56] = data[20:52]
        if mismatch:
            wire[24] ^= 1
        seq = 2 + dropped if dropped else 3
        struct.pack_into("<QQ", wire, 56, 10**9, seq)
        struct.pack_into("<IIQHHI", wire, 104, 7 if dropped else 0xffffffff, 3, dropped, 32, 1, 1)
        if not dropped:
            struct.pack_into("<H", wire, 132, 1)
        for i in range(2):
            struct.pack_into("<IHHIIQQ", wire, 128 + (seq - 2 + i) % 3 * 32,
                             i * 123, 0x1001 + i, 0, 42, 0x80000000 | loc, i * 123, 1)
        (self.work / "poll.kobs").write_bytes(wire)
        name = f"poll{dropped}.kpgo"
        output = self.invoke(KOVA, "pgo", "from-obs", "--map", "app.map", "--symbols", "app.kova_sym",
                             "--kobs", "poll.kobs", "--out", name, "--report", "coverage.json",
                             error="KOBS build mismatch" if mismatch else None)
        if mismatch:
            return
        result = json.loads(output)
        self.assertEqual(result, json.loads((self.work / "coverage.json").read_text()))
        self.assertEqual((result["attributed"], result["unknown"], result["poll_elapsed_ns"]), (1, 0, 123))
        self.assertEqual(result["lost"], dropped)
        return name

    def test_kobs_cli(self):
        data = self.build_map()
        self.capture(data, mismatch=True)
        self.assertFalse((self.work / "poll0.kpgo").exists())
        for loss in (0, 5):
            name = self.capture(data, loss)
            summary = json.loads(self.invoke(KOVA, "pgo", "inspect", name))
            self.assertEqual(summary["functions"], 1)
            self.assertEqual(summary["top"][0]["observations"], 1)
            self.assertEqual(summary["dropped"], loss)
            self.assertEqual(bool(summary["flags"] & 16), bool(loss))
        self.invoke(KOVA, "pgo", "merge", "--input", "poll0.kpgo", "--input", "poll5.kpgo",
                    "--out", "combined")
        diff = json.loads(self.invoke(KOVA, "pgo", "diff", "poll0.kpgo", "combined"))
        self.assertEqual(diff["dropped"], [0, 5])
        self.assertGreater(diff["changed"], 0)

    def test_against(self):
        profile = self.capture(self.build_map())
        match = json.loads(self.invoke(KOVA, "pgo", "inspect", profile, "--against", "app.kova"))
        self.assertEqual(match["overall"]["matched_fns"], 1)
        foreign = self.capture(self.build_map("--coro-mode=stackless"))
        self.invoke(KOVA, "pgo", "inspect", foreign, "--against", "app.kova",
                    error="incompatible target")

    def test_target_semantics(self):
        profile = self.capture(self.build_map())
        args = ("--pgo-use", profile, "--pgo-report", "report", "-o", "candidate")
        for flag in ("--cpu=native", "--coro-mode=stackless"):
            self.invoke(KOVA, "build", "app.kova", flag, *args, error="incompatible target")
            self.assertFalse((self.work / "candidate").exists())
        self.invoke(KOVA, "build", "app.kova", "--cpu=generic", *args)

    def test_runtime_coverage(self):
        # An independent one-entry runtime unit supplies the same zeroed
        # root catalog format as the archive planner.
        (self.work / "unit.kova").write_text(
            'package rt.fixture\n@export("work")\npub fn main() -> i32 { return 0 }\n')
        self.invoke(KOVA, "build", "unit.kova", "--pgo-map", "app.map", "-o", "app")
        data = (self.work / "app.map").read_bytes()
        nr, nl, size = struct.unpack_from("<III", data, 148)
        start = 160 + 12 * nr + 4 * nl
        catalog = self.work / "runtime.kpgo"
        catalog.write_bytes(data[start:start + size])
        (self.work / self.capture(data)).rename(self.work / "runtime-run.kpgo")
        app = self.capture(self.build_map())
        args = ("--pgo-runtime-catalog", catalog, "--pgo-require-runtime",
                "--pgo-report", "report", "-o", "candidate")
        for missing in (app, catalog):
            self.invoke(KOVA, "build", "app.kova", "--pgo-use", missing, *args,
                        error="runtime coverage unavailable")
            self.assertFalse((self.work / "candidate").exists())
        self.invoke(KOVA, "pgo", "merge", "--input", app, "--input", "runtime-run.kpgo",
                    "--out", "combined.kpgo")
        self.invoke(KOVA, "build", "app.kova", "--pgo-use", "combined.kpgo", *args,
                    "--pgo-strict", "--pgo-min-match=100", "--pgo-map", "combined.map")
        report = json.loads((self.work / "report").read_text())
        self.assertEqual(report["rt"]["current_fns"], 1)
        self.assertEqual(report["rt"]["matched_entries"], 1)
        self.assertEqual(report["application"]["matched_entries"], 1)
        self.assertEqual(report["overall"]["matched_fns"], 2)
        self.invoke(KOVA, "build", "app.kova", "--pgo-runtime-catalog", catalog,
                    "--pgo-map", "./runtime.kpgo", "-o", "bad", error="output aliases input")

    def test_strict_publication(self):
        profile = self.capture(self.build_map())
        args = ("--pgo-use", profile, "--pgo-report", "match.json", "--pgo-strict",
                "--pgo-min-match=100", "--emit-cbpir", "out.cbpir", "-o", "candidate")
        files = [self.work / name for name in ("candidate", "candidate.kova_sym", "out.cbpir", "match.json")]
        for path in files:
            path.write_bytes(b"old")
        (self.work / "other.kova").write_text("package other\nfn main() {}\n")
        self.invoke(KOVA, "build", "other.kova", *args, error="below minimum function match")
        for path in files:
            self.assertEqual(path.read_bytes(), b"old")
        self.assertFalse(list(self.work.glob(".kova-stage-*")))
        self.invoke(KOVA, "build", "app.kova", *args)
        self.invoke(files[0])
        self.assertEqual(json.loads(files[-1].read_text())["overall"]["matched_fns"], 1)
        self.assertFalse(list(self.work.glob(".kova-stage-*")))

    def test_imported_source_alias(self):
        module = self.work / "helper.kova"
        source = b"package helper\npub fn value() -> i32 { return 0 }\n"
        module.write_bytes(source)
        (self.work / "app.kova").write_text(
            "package app\nimport helper.{value}\nfn main() -> i32 { return value() }\n")
        alias = self.work / "alias.map"
        os.link(module, alias)
        for dest in (module, alias):
            with self.subTest(dest=dest):
                self.invoke(KOVA, "build", "app.kova", "--pgo-map", dest, "-o", "app",
                            error="output aliases input")
                self.assertEqual(module.read_bytes(), source)
                self.assertTrue(module.samefile(alias))
                self.assertFalse((self.work / "app").exists())
                self.assertFalse((self.work / "app.kova_sym").exists())
                self.assertFalse(list(self.work.glob(".kova-stage-*")))

    def test_bundle_rollback(self):
        profile = self.capture(self.build_map())
        (self.work / "reports").mkdir()
        report = self.work / "reports/match.json"
        report.write_bytes(b"previous report")
        old = {p: (p.read_bytes(), p.stat().st_ino) for p in
               (self.work / "app", self.work / "app.kova_sym", self.work / "app.map", report)}
        # The final CBPIR destination conflicts after the executable, symbols,
        # report and map have all been installed.
        conflict = self.work / "catalog"
        conflict.mkdir()
        (conflict / "keep").write_bytes(b"untouched")
        for dest in ("app.map", "new.map"):
            self.invoke(KOVA, "build", "app.kova", "--pgo-use", profile, "--pgo-report", report,
                        "--pgo-map", dest, "--emit-cbpir", conflict, "-o", "app",
                        error="conflicting destination")
            for path, snapshot in old.items():
                self.assertEqual((path.read_bytes(), path.stat().st_ino), snapshot, path)
            self.assertFalse((self.work / "new.map").exists())
            self.assertEqual((conflict / "keep").read_bytes(), b"untouched")
            self.assertFalse(list(self.work.rglob(".kova-stage-*")))
            self.invoke(self.work / "app")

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
        for dest in ("./app", "app.kova_sym", "sub/../app.cbpir", "app.kova", "input.kpgo"):
            self.invoke(KOVA, "build", app, "-o", "app", "--emit-cbpir", "app.cbpir",
                        "--pgo-map", dest, "--pgo-use", "input.kpgo", "--pgo-report", "report",
                        error="output aliases")
        self.assertEqual(app.read_text(), "fn main() {}\n")
        self.assertFalse((self.work / "app").exists())

    def test_duplicate_options(self):
        for flag in ("--pgo-use", "--pgo-report", "--pgo-map", "--pgo-min-match", "--pgo-runtime-catalog"):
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

    @unittest.skipIf(os.name == "nt", "requires Mach-O or ELF assembler labels")
    def test_folded_dispatch(self):
        # Put two catalogued dispatch symbols at one address and a unique
        # destroy symbol immediately after them in the final executable.
        prefix = "_" if sys.platform == "darwin" else ""
        names = [prefix + "kova_fn_" + name for name in
                 ("main$sl_resume", "app__work$sl_resume", "main$sl_destroy")]
        asm = ["nop"]
        for name in names:
            asm.append(".globl " + name)
            if not prefix:
                asm.append(".type " + name + ", %function")
        asm.extend([names[0] + ":", names[1] + ":", "nop", names[2] + ":", "nop"])
        (self.work / "folded.c").write_text(
            'int folded(void) { __asm__ volatile("' + r"\n".join(asm) + '"); return 0; }\n')
        self.invoke(os.environ.get("CC", "cc"), "-c", "folded.c", "-o", "folded.o")
        self.invoke("ar", "rcs", "libfolded.a", "folded.o")
        (self.work / "app.kova").write_text(
            'package app\nextern "C" fn folded() -> i32\n'
            'pub fn work(n: i32) -> i32 { return n + 1 }\n'
            'fn main() -> i32 { return work(unsafe { folded() }) - 1 }\n')
        self.invoke(KOVA, "build", "app.kova", "--link-lib=" + str(self.work / "libfolded.a"),
                    "--pgo-map", "app.map", "-o", "app")
        symbols = {row[2]: int(row[0], 16) for line in self.invoke("nm", "app").decode().splitlines()
                   if len(row := line.split()) == 3 and row[2] in names}
        self.assertEqual(symbols[names[0]], symbols[names[1]])
        width = symbols[names[2]] - symbols[names[0]]
        self.assertGreater(width, 0)
        data = (self.work / "app.map").read_bytes()
        nr, = struct.unpack_from("<I", data, 148)
        rows = list(struct.iter_unpack("<III", data[160:160 + 12 * nr]))
        [unique] = [start for start, _, owner in rows if owner >> 24 == 7]
        self.assertIn((unique - width, unique, 0xffffffff), rows)

    def test_native_feedback(self):
        (self.work / "counters").write_bytes(self.native())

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
