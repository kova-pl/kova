"""Native v2 training and offline recovery. All subprocesses belong to this test."""
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
WINDOWS = os.name == "nt"
CC = "clang" if WINDOWS else os.environ.get("CC", "clang")
AR = "llvm-ar" if WINDOWS else "ar"
KOVA = os.environ.get("KOVA_BIN")
OBS = ROOT / "runtime/obs"
SOURCES = sorted(OBS.glob("kpgo*.c"))
INCLUDES = ["-I" + str(ROOT / "runtime/abi/include"), "-I" + str(OBS)]
ADDRESS = struct.pack("<Q", 0x1122334455667788)


def u64(data, offset):
    return struct.unpack_from("<Q", data, offset)[0]


def u32(data, offset):
    return struct.unpack_from("<I", data, offset)[0]


class Scratch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("KOVA_TEST_TMPDIR"))
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        cls.env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                       KOVA_CGU_JOBS="2", TMPDIR=tmp.name, TSAN_OPTIONS="halt_on_error=1")

    @classmethod
    def run_tool(cls, *args, expected=0, mode="normal"):
        if WINDOWS and args[0] == KOVA and "-o" in args and "--emit-obj" not in args:
            args = (*args[:-1], str(args[-1]) + ".exe")
        if WINDOWS and str(args[0]).startswith("./"):
            args = (cls.work / (args[0][2:] + ".exe"), *args[1:])
        with (cls.work / "command.log").open("w+b") as log:
            proc = subprocess.run(args, cwd=cls.work, env=dict(cls.env, KPGO_TEST=mode),
                                  stdout=log, stderr=subprocess.STDOUT, timeout=270)
            if proc.returncode != expected:
                log.seek(max(0, log.tell() - 5000))
                raise AssertionError((args, proc.returncode, log.read().decode(errors="replace")))


class Native(Scratch):
    @unittest.skipIf(os.name == "nt", "POSIX thread and fork fixture")
    def test_runtime(self):
        for opts in ([], ["-DKPGO_CHECKED", "-fsanitize=address,undefined", "-fno-sanitize-recover=all"],
                     ["-DKPGO_CHECKED", "-fsanitize=thread"]):
            with self.subTest(opts=opts):
                self.run_tool(CC, "-std=c99", "-Wall", "-Wextra", "-Werror", "-g", "-O2",
                              *opts, *INCLUDES, HERE / "runtime.c", *SOURCES, "-pthread", "-o", "runtime")
                self.run_tool("./runtime")

    def test_hot_branch(self):
        self.run_tool(CC, "-std=c99", "-O3", "-S", *INCLUDES, HERE / "inline.c", "-o", "branch.s")
        body = (self.work / "branch.s").read_text()
        self.assertNotRegex(body, r"(?mi)^\s*(?:callq?|blx?|blr)\s")
        self.assertRegex(body, r"(?mi)^\s*(?:add\w*|inc\w*)\s")

    @unittest.skipUnless(os.name == "nt" or shutil.which("x86_64-w64-mingw32-gcc"), "requires MinGW")
    def test_win32(self):
        cc = CC if os.name == "nt" else "x86_64-w64-mingw32-gcc"
        self.run_tool(cc, "-std=c11", "-Werror", *INCLUDES, "-fsyntax-only", *SOURCES,
                      HERE / "app.c", HERE / "member.c")
        self.run_tool(cc, "-std=c11", "-Werror", *INCLUDES, HERE / "mapping_win.c",
                      OBS / "kpgo_mapping_win.c", "-ladvapi32", "-o", "win.exe")
        if os.name == "nt":
            self.run_tool(self.work / "win.exe")


@unittest.skipUnless(KOVA, "set KOVA_BIN to an existing Stage-1 compiler")
class Profiles(Scratch):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The executable's renameat hook must intercept the runtime writer
        # even when the macOS debug dylib is installed beside the compiler.
        cls.env["KOVA_DEBUG_STATIC_RT"] = "1"
        cls.run_tool(CC, "-std=c11", "-O2", "-DKPGO_CHECKED", *INCLUDES, "-c", *SOURCES)
        cls.run_tool(CC, "-std=c99", "-O2", "-DKPGO_CHECKED", *INCLUDES, "-c", HERE / "app.c")
        cls.run_tool(KOVA, "build", ROOT / "compiler/pgo/kpgo_export.kova", "--emit-obj",
                     "--export-only", "--release", "-o", "export.o")
        objects = [p for p in cls.work.iterdir() if p.suffix in (".o", ".obj")]
        cls.run_tool(AR, "rcs", "libtest.a", *sorted(objects))
        cls.run_tool(CC, "-std=c11", "-DKPGO_PATHS_ONLY", *INCLUDES, "-c",
                     OBS / ("kpgo_mapping_win.c" if os.name == "nt" else "kpgo_mapping.c"), "-o", "paths.o")
        cls.run_tool(AR, "rcs", "libpaths.a", "paths.o")
        cls.paths = "--link-lib=" + str(cls.work / "libpaths.a")
        for name in ("catalog", "recover", "app"):
            libs = ["--link-lib=" + str(cls.work / "libtest.a")] if name == "app" else [cls.paths]
            cls.run_tool(KOVA, "build", "--opt=0", HERE / (name + ".kova"), *libs, "-o", name + "-bin")
        cls.run_tool("./catalog-bin")
        cls.output = cls.work / "profile.kpgo"
        cls.raw = cls.work / "input.raw"
        cls.recovered = cls.work / "recovered.kpgo"

    def train(self, mode, status=0):
        self.run_tool("./app-bin", mode=mode, expected=status)
        [path] = self.work.glob("profile.kpgo.raw.*")
        if not WINDOWS:
            self.assertFalse(path.stat().st_mode & 0o077)
        path.replace(self.raw)
        data = self.raw.read_bytes()
        self.assertEqual(data[:4], b"KPR2")
        if mode.startswith("live_"):
            self.assertEqual(u64(data, 160), 4)
            self.assertEqual(u64(data, 184), 2)
        elif mode.startswith("publish_"):
            self.assertEqual(u64(data, 160), 2)
        else:
            self.assertEqual(u64(data, 160), 3 if status == 0 else 1)
        return data

    def verify(self, path, recovered=False, workers=1, early=False, overflow=False, loss=False,
               max_alloc=False, missing_loop=False, entries=None):
        data = path.read_bytes()
        self.assertEqual(data[:6], b"KPGO\x02\0")
        self.assertEqual(len(data), u64(data, 16))
        self.assertNotIn(ADDRESS, data)
        flags = 65 | (20 if recovered else 0) | (48 if overflow or max_alloc else 0) | (16 if loss else 0)
        self.assertEqual(u32(data, 8), flags)
        pos = 160 + sum(struct.unpack_from("<HH", data, 40))
        source = 5 if recovered else 1
        self.assertEqual(data[pos + 100], source)
        pos += 112
        pos += 108 + sum(struct.unpack_from("<HH", data, pos + 104))
        rows = {}
        for _ in range(u32(data, 28)):
            self.assertEqual(data[pos + 9], source)
            end = pos + 48 + u32(data, pos + 12)
            rows.setdefault(data[pos + 8], data[pos + 48:end])
            pos = end
        if overflow:
            self.assertNotIn(1, rows)
        else:
            self.assertEqual(u64(rows[1], 0), workers if entries is None else entries)
        self.assertEqual(struct.unpack("<QQ", rows[2]), (94, 6))
        self.assertEqual(struct.unpack("<IQQ", rows[3]), (2, 50, 50))
        self.assertEqual(struct.unpack_from("<QQQ", rows[4]), (99 + workers, 6, 1))
        self.assertEqual(u64(rows[4], 56), 93 + workers)
        if missing_loop:
            self.assertNotIn(5, rows)
        else:
            self.assertEqual(struct.unpack("<QQQ", rows[5]), (1, 0, 1))
        self.assertEqual(u32(data, 28), 7 - int(overflow or max_alloc or missing_loop))
        if max_alloc:
            maximum = (1 << 64) - 1
            self.assertEqual(struct.unpack_from("<QQQH", rows[6]), (1, maximum, maximum, 65))
            self.assertEqual(u64(rows[6], 26 + 64 * 8), 1)
        else:
            self.assertEqual(struct.unpack_from("<QQQH", rows[6]), (2, 64, 64, 65))
            self.assertEqual((u64(rows[6], 26), u64(rows[6], 26 + 7 * 8)), (1, 1))
        self.assertEqual(u32(data, 36), int(not early))
        if not early:
            self.assertEqual(struct.unpack_from("<BBH", data, pos), (0, source, 31))

    def test_orderly(self):
        for mode in ("normal", "threaded", "capacity", "overflow"):
            with self.subTest(mode=mode):
                self.train(mode)
                self.verify(self.output, workers=5 if mode == "threaded" else 1,
                            loss=mode == "capacity", overflow=mode == "overflow")

    def test_catalog_binding(self):
        for mode in ("missing_digest", "wrong_digest"):
            self.run_tool("./app-bin", mode=mode)
            self.assertFalse(list(self.work.glob("profile.kpgo.raw.*")))

    def test_inconsistent_loop_is_local(self):
        raw = self.train("broken_loop", 35)
        self.assertGreaterEqual(u64(raw, 168), 2)
        self.run_tool("./recover-bin")
        self.verify(self.recovered, recovered=True, missing_loop=True)

    def test_site_local_overflow(self):
        self.train("max_alloc")
        self.verify(self.output, max_alloc=True)
        self.run_tool("./recover-bin")
        self.verify(self.recovered, recovered=True, max_alloc=True)

    def test_chdir_before_shutdown(self):
        other = self.work / "other"
        other.mkdir()
        self.output.unlink(missing_ok=True)
        self.train("chdir")
        self.verify(self.output)
        self.assertFalse(list(other.iterdir()))
        self.run_tool("./recover-bin")
        self.verify(self.recovered, recovered=True)

    def test_nonquiescent_shutdown(self):
        for mode in ("live_exit", "live_finish"):
            with self.subTest(mode=mode):
                self.train(mode)
                self.verify(self.output, loss=True)
                self.run_tool("./recover-bin")
                self.verify(self.recovered, recovered=True)

    def build_recover(self):
        entry = self.work / "kpgo_recover_main.kova"
        entry.write_text("import stage1.pgo.kpgo_recover.{recover_command}\n"
                         "fn main() -> i32 { return recover_command() }\n")
        self.run_tool(KOVA, "build", "--opt=0", entry, self.paths, "-o", "kpgo-recover")

    def test_recovery_rejects_aliases(self):
        before = self.train("abnormal", 35)
        self.build_recover()
        os.link(self.raw, self.work / "hard.raw")
        aliases = ["./input.raw", self.raw.resolve(), "hard.raw"]
        if os.name != "nt":
            (self.work / "sym.raw").symlink_to(self.raw)
            (self.work / "dir").symlink_to(self.work, target_is_directory=True)
            aliases.extend(["sym.raw", "dir/input.raw"])
        for alias in aliases:
            with self.subTest(alias=alias):
                self.run_tool("./kpgo-recover", "--input", "input.raw", "--out", alias, expected=1)
                self.assertEqual(self.raw.read_bytes(), before)
                self.assertTrue(self.raw.samefile(self.work / alias))

    def test_standalone_recovery(self):
        self.train("abnormal", 35)
        self.build_recover()
        self.run_tool("./kpgo-recover", expected=2)
        self.run_tool("./kpgo-recover", "--input", self.raw, "--out", self.recovered)
        self.verify(self.recovered, recovered=True)
        direct = self.recovered.read_bytes()
        self.run_tool("./recover-bin")
        self.assertEqual(self.recovered.read_bytes(), direct)

    def test_sparse_capacity(self):
        raw = self.train("large")
        self.assertGreater(len(raw), 16 << 20)
        self.verify(self.output)
        self.run_tool("./recover-bin")
        self.verify(self.recovered, recovered=True)

    def test_crash(self):
        self.train("normal")
        before = self.output.read_bytes()
        cases = [("kill", 34 if WINDOWS else -signal.SIGKILL), ("abnormal", 35)]
        if not WINDOWS:
            cases.append(("term", -signal.SIGTERM))
        for mode, code in cases:
            for _ in range(100):
                raw = self.train(mode, code)
                self.assertGreaterEqual(u64(raw, 168), 2)
                self.assertEqual(self.output.read_bytes(), before)
                self.run_tool("./recover-bin")
                self.verify(self.recovered, recovered=True)

    @unittest.skipIf(WINDOWS, "POSIX renameat interposition")
    def test_interrupted_publication(self):
        self.train("normal")
        old = self.output.read_bytes()
        replacement = self.work / "replacement.kpgo"
        for _ in range(50):
            for phase in ("before", "after"):
                self.output.write_bytes(old)
                replacement.unlink(missing_ok=True)
                self.train("publish_" + phase, -signal.SIGKILL)
                self.verify(replacement, entries=2)
                self.assertEqual(self.output.read_bytes(), old if phase == "before" else replacement.read_bytes())
                self.run_tool("./recover-bin")
                self.verify(self.recovered, recovered=True, entries=2)

    def build_variant(self, mode):
        build = self.work / "variants"
        target = "kova_rt_core_" + mode
        options = ["-DCMAKE_BUILD_TYPE=Release", "-DKEEL_PREBUILT_STAGE1_COMPILER=" + KOVA,
                   "-DKOVA_PGO_RUNTIME=" + mode, "-DKOVA_PGO_RUNTIME_MODULES=sync_wait_core_exports",
                   "-DCMAKE_ARCHIVE_OUTPUT_DIRECTORY_RELEASE=" + str(build)]
        if self.env.get("KPGO_GENERATOR"):
            options.extend(["-G", self.env["KPGO_GENERATOR"]])
        for name in ("LLVM_DIR", "LLD_DIR"):
            value = self.env.get("KPGO_" + name) or self.env.get(name)
            if value:
                options.append("-D" + name + "=" + value)
        targets = [target]
        if mode == "train":
            targets.extend(["kova_train", "kpgo_recover"])
        else:
            options.append("-DKOVA_PGO_RUNTIME_PROFILE=" + str(self.work / "member.kpgo"))
        self.run_tool("cmake", "-S", ROOT, "-B", build, *options)
        self.run_tool("cmake", "--build", build, "--config", "Release", "--target", *targets)
        return build, build / ("lib" + target + ".a")

    def test_production_archives(self):
        for mode in ("train", "use"):
            build, core = self.build_variant(mode)
            directory = build / "kpgo" / mode
            patched = (directory / "sync_wait_core_exports.patched.ll").read_text()
            defines = ["-DKPGO_USE"] if mode == "use" else []
            self.run_tool(CC, "-std=c99", "-O2", *defines, *INCLUDES, "-c", HERE / "member.c",
                          "-o", "member.o")
            fixture = self.work / ("member-" + mode + ".a")
            self.run_tool(AR, "rcs", fixture, "member.o")
            libs = [fixture, core]
            if mode == "train":
                shutil.copyfile(directory / "runtime.kpgo", self.work / "runtime.kpgo")
                collector = build / "libkova_train.a"
                libs.append(collector)
                # Link the very same instrumented member with a custom
                # offsets-only table. No fallback provider may satisfy it.
                offsets = (directory / "offsets.c").read_text().split("const unsigned char *kpgo_linked_catalog")[0]
                (self.work / "unbound.c").write_text(offsets)
                self.run_tool(CC, "-c", "unbound.c", "-o", "unbound.o")
                obj = (directory / "members.txt").read_text().splitlines()[2].split()[0]
                broken = self.work / "unbound.a"
                self.run_tool(AR, "rcs", broken, "member.o", directory / obj, "unbound.o")
                self.run_tool(KOVA, "build", "--opt=0", HERE / "app.kova", "--link-lib=" + str(broken),
                              "--link-lib=" + str(collector), "-o", "unbound", expected=1)
                self.assertIn("kpgo_linked_catalog", (self.work / "command.log").read_text(errors="replace"))
            else:
                self.assertIn("function_entry_count", patched)
                self.assertNotIn("@kpgo_", patched)
            self.run_tool(KOVA, "build", "--opt=0", HERE / "app.kova",
                          *("--link-lib=" + str(lib) for lib in libs), "-o", "member-" + mode)
            self.run_tool("./member-" + mode)
            if mode == "train":
                profile = (self.work / "member.kpgo").read_bytes()
                self.assertEqual(u32(profile, 8), 1)
                (self.work / "consumer.kova").write_text("package app\nfn main() {}\n")
                self.run_tool(KOVA, "build", "--opt=0", "consumer.kova", "--pgo-use=member.kpgo",
                              "--pgo-runtime-catalog=runtime.kpgo", "--pgo-require-runtime",
                              "--pgo-report=runtime.json", "-o", "consumer")
                [raw] = self.work.glob("member.kpgo.raw.*")
                tool = build / ("kpgo-recover.exe" if WINDOWS else "kpgo-recover")
                self.run_tool(tool, "--input", raw, "--out", "member-recovered.kpgo")
                self.assertEqual(u32((self.work / "member-recovered.kpgo").read_bytes(), 8), 21)
            else:
                self.assertEqual((self.work / "member.kpgo").read_bytes(), profile)

    def test_archive_planning(self):
        ir_dir = self.work / "ir"
        self.env["KOVA_EMIT_LLVM_DIR"] = str(ir_dir)
        try:
            self.run_tool(KOVA, "build", ROOT / "runtime/sync/wait_core_exports.kova",
                          "--emit-obj", "--export-only", "--shared", "--opt=0",
                          "--emit-cbpir", "wait.pir", "--emit-llvm", "-o", "wait.o")
        finally:
            del self.env["KOVA_EMIT_LLVM_DIR"]
        entry = sorted(ir_dir.glob("pkg_*.ll"))[-1]
        for stem in ("wait", "use", "excluded"):
            # LLVM may quote linkage identities (in particular generic names).
            symbol = "kova_fn_rt_sync_wait_core_exports__wait_id"
            text = entry.read_text().replace("@" + symbol + "(", '@"' + symbol + '"(')
            (self.work / (stem + ".ll")).write_text(text)
        self.run_tool(KOVA, "build", "--opt=0", HERE / "archive.kova", self.paths, "-o", "archive")
        self.run_tool("./archive")
        train = (self.work / "wait.patched.ll").read_text()
        self.assertEqual(train.count("store atomic i64 %kpgo.next"), 10)
        self.assertNotIn("call void @kova_train", train)
        self.assertIn("call ptr @kpgo_linked_catalog()", train)
        self.assertIn("@llvm.global_ctors", train)
        use = (self.work / "use.patched.ll").read_text()
        self.assertIn("function_entry_count", use)
        self.assertNotIn("@kpgo_", use)
        self.assertNotIn("@kpgo_", (self.work / "excluded.patched.ll").read_text())

    def test_prefix_and_rejection(self):
        self.train("early", 33)
        self.run_tool("./recover-bin")
        self.verify(self.recovered, recovered=True, early=True)
        raw = self.train("notify", 35)
        first = u32(raw, 136)
        size = (len(raw) - first) // 2
        latest = first + ((u64(raw, 168) - 1) % 2) * size
        torn = bytearray(raw)
        torn[latest + 24] ^= 1
        self.raw.write_bytes(torn)
        self.run_tool("./recover-bin")
        self.verify(self.recovered, recovered=True)
        before = self.recovered.read_bytes()
        torn[first + (first + size - latest) + 24] ^= 1
        for bad in (torn, raw[:200], raw[:220] + bytes([raw[220] ^ 1]) + raw[221:],
                    raw[:104] + b"\xff" * 8 + raw[112:]):
            self.raw.write_bytes(bad)
            self.run_tool("./recover-bin", expected=1)
            self.assertEqual(self.recovered.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
