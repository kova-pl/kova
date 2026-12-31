"""End-to-end tests for stackless coroutine activation storage."""

import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()


def run(*args, **env):
    result = subprocess.run(
        args, cwd=ROOT, env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_CGU_JOBS="2", **env),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", timeout=240,
    )
    if result.returncode:
        raise AssertionError(
            f"{args} exited with {result.returncode}\n{result.stdout[-2000:]}\n{result.stderr[-4000:]}"
        )
    return result.stdout


def build(source, output, *flags):
    run(KOVA, "build", source, "--coro-mode=stackless", "--opt=0", "--verify-llvm",
        *flags, "-o", output)


def sl_body(ir, symbol):
    match = re.search(rf"^define [^\n]*{re.escape(symbol)}\(.*?^}}", ir, re.M | re.S)
    if match is None:
        raise AssertionError(f"missing {symbol}")
    return match.group()


def alloc_size(ir, symbol):
    body = sl_body(ir, symbol)
    sizes = re.findall(r"@keel_task_frame_alloc\(ptr [^,]+, i64 ([%\w.]+),", body)
    if len(sizes) != 1:
        raise AssertionError(f"{symbol}: expected one frame allocation, saw {sizes}")
    size, = sizes
    if size.isdecimal():
        return int(size)
    # Follow the actual allocation operand through checked align-up at -O0.
    def definition(value, pattern):
        match = re.search(rf"^  {re.escape(value)} = {pattern}$", body, re.M)
        if not match:
            raise AssertionError(f"{symbol}: unexpected frame size definition for {value}")
        return match.group(1)

    total = definition(size, r"and i64 (%[\w.]+), -16")
    checked = definition(total, r"extractvalue \{ i64, i1 \} (%[\w.]+), 0")
    raw = definition(checked, r"call \{ i64, i1 \} @llvm\.uadd\.with\.overflow\.i64\(i64 (\d+), i64 15\)")
    return (int(raw) + 15) & -16


def frame_type_line(ir, name):
    match = re.search(rf'^%"(?:struct\.)?{re.escape(name)}\$Frame" = type (.*)$', ir, re.M)
    if match is None:
        raise AssertionError(f"missing {name}$Frame")
    return match.group(1)


def frame_field_count(ir, name, field):
    return frame_type_line(ir, name).count(field)


class FrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "frames"
            source = HERE / "frames.kova"
            build(source, exe)
            run(exe)
            llvm = exe.with_suffix(".ll")
            build(source, llvm, "--emit-llvm")
            cls.ir = llvm.read_text(encoding="utf-8")

    def body(self, name, entry):
        symbol = re.escape(f'@"kova_fn_vt_frames__{name}$sl_{entry}"')
        match = re.search(rf"^define [^\n]*{symbol}\(.*?^}}", self.ir, re.M | re.S)
        self.assertIsNotNone(match, f"missing {name}$sl_{entry}")
        return match.group()

    def frame_size(self, name):
        # Measure actual arena reservations, including the header and alignment.
        return alloc_size(self.ir, f'@"kova_fn_vt_frames__{name}$sl_init"')


    def test_disjoint_branches(self):
        largest = self.frame_size("largest")
        self.assertEqual(largest, self.frame_size("baseline") + 512 * 8)
        for name in ("branches", "matched"):
            with self.subTest(name=name):
                self.assertEqual(self.frame_size(name), largest)

    def test_dead_before_suspend(self):
        self.assertIn("%alloca = alloca [512 x i64]", self.body("scratch", "resume"))
        self.assertNotIn("alloca [512 x i64]", self.body("scratch", "destroy"))
        self.assertEqual(self.frame_size("scratch"), self.frame_size("baseline"))

    def test_enum_match_scratch(self):
        # Both the enum and its bound array exceed 4 KiB. Only scalar
        # scratch is needed here. Check every alloca regardless of its name.
        for entry in ("resume", "destroy"):
            with self.subTest(entry=entry):
                slots = re.findall(r"= alloca (.+)", self.body("enum_match", entry))
                for slot in slots:
                    self.assertRegex(slot, r"^(?:i(?:1|8|16|32|64)|ptr), align (?:1|2|4|8|16)$")
                self.assertLessEqual(len(slots) * 16, 8192)

    def test_bounded_scratch(self):
        baseline = self.frame_size("baseline")
        # Both oversized branches can share one physical field.
        self.assertEqual(self.frame_size("oversized"), baseline + 8192)
        self.assertEqual(self.frame_size("many_scratch"), baseline + 4096)
        # Match the planner's ALLOCA instructions separately from LLVM's
        # array construction and indexing temporaries.
        for name, count in (("oversized", 0), ("many_scratch", 2)):
            with self.subTest(name=name):
                slots = re.findall(r"%alloca\d* = alloca \[\d+ x i64\]", self.body(name, "resume"))
                self.assertEqual(len(slots), count)
                self.assertNotIn("alloca [", self.body(name, "destroy"))

    def test_static_children_use_parent_storage(self):
        resume = self.body("parent", "resume")
        self.assertEqual(resume.count('__child$sl_init_in_place"('), 2)
        self.assertNotIn('__child$sl_init"(', resume)
        # The yield primitive itself owns a separate runtime frame. Only the
        # child activation must avoid the arena on both calls.
        self.assertNotIn("@keel_task_frame_alloc", resume)
        self.assertNotIn("@keel_task_frame_alloc", self.body("child", "init_in_place"))
        self.assertGreaterEqual(self.frame_size("parent"),
                                self.frame_size("baseline") + self.frame_size("child"))

    def test_recursive_child_uses_arena(self):
        # The native fixture also checks the result after unwinding 4096 frames.
        resume = self.body("recursive", "resume")
        self.assertIn('__recursive$sl_init"(', resume)
        self.assertNotIn("__recursive$sl_init_in_place", resume)
        self.assertGreater(self.frame_size("recursive"), 0)


class LayoutTests(unittest.TestCase):
    def test_shared_type_graph(self):
        lines = ["package vt_dag", 'extern "C" fn keel_coro_yield()', "struct S0 {}"]
        for i in range(1, 25):
            lines.append(f"struct S{i} {{ a: S{i-1}, b: S{i-1} }}")
        lines.extend([
            '@export("hold")',
            "pub fn hold(value: S24) -> i64 {",
            "    unsafe { keel_coro_yield() }",
            "    return 7",
            "}",
        ])
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "dag.kova"
            source.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            llvm = source.with_suffix(".ll")
            timings = json.loads(run(
                KOVA, "build", source, "--coro-mode=stackless", "--opt=0", "--shared",
                "--emit-llvm", "--verify-llvm", "--timings", "--json", "-o", llvm,
                KOVA_NO_CACHE="1",
            ))
            self.assertRegex(llvm.read_text(encoding="utf-8"), r'"struct\.hold\$Frame" = type .*%struct\.S24')
        # Measure from the start of compilation through verified LLVM
        # emission. Driver startup includes hashing the compiler executable.
        start = min(span["ts_us"] for span in timings["spans"])
        self.assertLess(timings["total_wall_us"] - start, 1_000_000)


def cmake_cache_settings(build_dir):
    settings = {}
    cache = build_dir / "CMakeCache.txt"
    if cache.is_file():
        for line in cache.read_text(encoding="utf-8").splitlines():
            if line.startswith(("KOVA_MUSL_SYSROOT:", "CMAKE_C_COMPILER:")):
                key, value = line.split("=", 1)
                settings[key.split(":")[0]] = value
    return settings


@unittest.skipIf(sys.platform == "win32", "drive.c links the POSIX shared runtime with rpath")
class CleanupTests(unittest.TestCase):
    def check_drops(self, source, entry, initialized, early_drops, result):
        """Compare snapshots immediately before and after each cancellation."""
        yields = len(initialized)
        package = re.search(r"^package\s+([A-Za-z0-9_.]+)", Path(source).read_text(encoding="utf-8"),
                            re.M).group(1).replace(".", "_")
        with tempfile.TemporaryDirectory() as tmp:
            obj = Path(tmp) / "owned.o"
            exe = Path(tmp) / "drive"
            runtime = KOVA.parent / ("libkova_rt.dylib" if sys.platform == "darwin"
                                     else "libkova_rt.so")
            static = sys.platform != "darwin" and not runtime.exists()
            build(source, obj, "--emit-obj", *(() if static else ("--shared",)))
            driver_flags = []
            cc = os.environ.get("CC", "")
            link = [runtime, f"-Wl,-rpath,{runtime.parent}"]
            if static:
                settings = cmake_cache_settings(KOVA.parent)
                sysroot = os.environ.get("KOVA_MUSL_SYSROOT") or settings.get("KOVA_MUSL_SYSROOT", "")
                if not cc:
                    cc = settings.get("CMAKE_C_COMPILER", "")
                link = ["-Wl,--start-group",
                        KOVA.parent / "libkova_rt.a",
                        KOVA.parent / "libkova_rt_core.a",
                        KOVA.parent / "libkova_crypto_rt.a"]
                tls = KOVA.parent / "libkova_rt_tls_static.a"
                if tls.exists():
                    link.append(tls)
                link.extend(["-Wl,--end-group", "-pthread"])
                if sysroot:
                    sysroot_path = Path(sysroot)
                    driver_flags = [
                        f"--target={platform.machine()}-unknown-linux-musl",
                        f"--sysroot={sysroot_path}",
                        "-fuse-ld=lld",
                        "--rtlib=compiler-rt",
                        "--unwindlib=none",
                        "-static",
                    ]
                    unwind = sysroot_path / "lib/libunwind.a"
                    if unwind.is_file():
                        link.append(unwind)
                link.append("-lm")
            run(cc or "cc", *driver_flags, "-I", "runtime/abi/include", "-I", "runtime/native",
                f"-DYIELDS={yields}", f"-DINIT=kova_fn_{package}__{entry}$sl_init",
                HERE / "drive.c", obj, *link, "-o", exe)
            rows = [list(map(int, line.split())) for line in run(exe).splitlines()]

        self.assertEqual(len(rows), 2 * (yields + 2))
        for stop, count in enumerate([0, *initialized, initialized[-1]]):
            with self.subTest(stop=stop):
                complete = stop == yields + 1
                value = result if complete else -1
                active = range(1, count + 1)
                dropped = active if complete else early_drops.get(stop, ())
                before, after = rows[2 * stop:2 * stop + 2]
                self.assertEqual(before, [value] + [int(i in dropped) for i in range(81)])
                self.assertEqual(after, [value] + [int(i in active) for i in range(81)])

    def test_destroy_at_every_yield(self):
        # Token 3 belongs to the embedded child. Its normal return must
        # retire it before the parent yields again with tokens 1, 2 and 4.
        self.check_drops(HERE / "owned.kova", "observe", [1, 3, 4, 5], {3: [3], 4: [3]}, 12345)

    def test_eighty_owned_locals(self):
        # Unroll distinct lexical cleanup sites. A loop would reuse one bit.
        ids = range(1, 81)
        lines = [
            (HERE / "owned.kova").read_text(encoding="utf-8"),
            '@export("wide")',
            "pub fn wide(counts: *mut [81]i64) -> i64 {",
        ]
        for i in ids:
            lines.append(f"    let t{i} = Token {{ counts: counts, id: {i} }}")
            lines.append("    unsafe { keel_coro_yield() }")
        lines.append("    return " + " + ".join(f"t{i}.id" for i in ids))
        lines.append("}")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "wide.kova"
            source.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            self.check_drops(source, "wide", ids, {}, sum(ids))

    def test_packed_phases_cancel_drops(self):
        source = HERE / "packed_owned.kova"
        self.check_drops(source, "packed", [1, 2, 3], {}, 224471)
        with tempfile.TemporaryDirectory() as tmp:
            llvm = Path(tmp) / "packed_owned.ll"
            build(source, llvm, "--emit-llvm", "--shared")
            ir = llvm.read_text(encoding="utf-8")
        packed = alloc_size(ir, '@"kova_fn_vt_packed_owned__packed$sl_init"')
        unpacked = alloc_size(ir, '@"kova_fn_vt_packed_owned__unpacked$sl_init"')
        self.assertLessEqual(packed * 100, unpacked * 80)
        self.assertEqual(frame_field_count(ir, "packed", "[512 x i64]"), 1)
        self.assertEqual(frame_field_count(ir, "unpacked", "[512 x i64]"), 3)


class PackingTests(unittest.TestCase):
    def test_multiphase_frame_packing(self):
        source = HERE / "packed.kova"
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "packed"
            build(source, exe)
            run(exe)
            llvm = Path(tmp) / "packed.ll"
            build(source, llvm, "--emit-llvm")
            ir = llvm.read_text(encoding="utf-8")
            repeat = Path(tmp) / "packed_repeat.ll"
            run(KOVA, "build", source, "--coro-mode=stackless", "--opt=0", "--verify-llvm",
                "--emit-llvm", "-o", repeat, KOVA_NO_CACHE="1")
            repeat_ir = repeat.read_text(encoding="utf-8")
        packed = alloc_size(ir, '@"kova_fn_vt_packed__packed_phases$sl_init"')
        unpacked = alloc_size(ir, '@"kova_fn_vt_packed__unpacked_phases$sl_init"')
        self.assertLessEqual(packed * 100, unpacked * 80)
        self.assertEqual(frame_field_count(ir, "packed_phases", "[512 x i64]"), 1)
        self.assertEqual(frame_field_count(ir, "unpacked_phases", "[512 x i64]"), 3)
        self.assertEqual(frame_type_line(ir, "packed_phases"),
                         frame_type_line(repeat_ir, "packed_phases"))


if __name__ == "__main__":
    unittest.main()
