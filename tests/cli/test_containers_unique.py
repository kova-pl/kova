"""W-05 allocation, transfer and destruction regressions."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = os.environ.get("KOVA", ROOT / "build/kova")


class ContainerTests(unittest.TestCase):
    def execute(self, *args):
        run = subprocess.run(
            args, cwd=ROOT, timeout=280, capture_output=True, text=True,
            env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT),
                     KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std")),
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run.stdout.splitlines()

    def test_entity_store_cannot_be_aliased(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "build") as tmp:
            source = Path(tmp) / "alias.kova"
            source.write_text("""import std.collections.entity_store
fn main() {
    let mut store = EntityStore[i64].new()
    let shared = store
    let _ = store.insert(1)
    assert(shared.is_empty())
}
""")
            run = subprocess.run(
                [COMPILER, "check", source.relative_to(ROOT)], cwd=ROOT, timeout=280,
                capture_output=True, text=True,
                env=dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT),
                         KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std")),
            )
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("E0713", run.stdout + run.stderr)

    def test_block_recursive_drop(self):
        lines = self.execute(COMPILER, "run", "tests/fixtures/block_unique.kova")
        self.assertEqual(lines, ["drop 1", "drop 2", "drop 4", "drop 3", "drop 6",
                                 "drop 5", "last slice", "drop 8", "drop 7"])

    def test_owners(self):
        drops = self.execute(COMPILER, "run", "tests/fixtures/containers_unique.kova")
        self.assertCountEqual(drops, [f"drop {n}" for n in range(1, 18)])

    def test_direct_allocations(self):
        objcopy = os.getenv("LLVM_OBJCOPY") or shutil.which("llvm-objcopy")
        if not objcopy and Path("/opt/homebrew/opt/llvm/bin/llvm-objcopy").exists():
            objcopy = "/opt/homebrew/opt/llvm/bin/llvm-objcopy"
        libraries = [ROOT / "build" / lib for lib in ("libkeel_rt.a", "libkova_rt_core.a")]
        if not objcopy or not shutil.which("clang") or not all(p.exists() for p in libraries):
            self.skipTest("requires LLVM objcopy, clang and native runtime archives")
        prefix = "_" if sys.platform == "darwin" else ""
        flags = []
        for name in ("malloc", "calloc", "realloc", "keel_rt_audit_alloc_total"):
            target = "total" if name == "keel_rt_audit_alloc_total" else name
            flags.extend(["--redefine-sym", f"{prefix}{name}={prefix}measured_{target}"])
        with tempfile.TemporaryDirectory() as tmp:
            obj, measured, exe = [Path(tmp) / n for n in ("fixture.o", "count.o", "count")]
            self.execute(COMPILER, "build", "tests/fixtures/containers_unique.kova",
                         "--emit-obj", "-o", obj)
            self.execute(objcopy, *flags, obj, measured)
            self.execute("clang", "tests/fixtures/container_allocations.c", measured,
                         *libraries, "-o", exe)
            self.assertCountEqual(self.execute(exe), [f"drop {n}" for n in range(1, 18)])

    def test_queue_extraction(self):
        lines = self.execute(COMPILER, "run", "tests/fixtures/queue_extract.kova")
        self.assertEqual(lines[0], "extracted")
        self.assertCountEqual(lines[1:], [f"drop {n}" for n in range(1, 8)])

    def test_keyed_extraction(self):
        lines = self.execute(COMPILER, "run", "tests/fixtures/keyed_extract.kova")
        owners = ["HashMap", "IndexMap", "BTreeMap", "LruCache", "SlotMap", "EntityStore"]
        self.assertEqual(lines[::3], owners)
        for i, name in enumerate(owners):
            with self.subTest(owner=name):
                self.assertCountEqual(lines[3*i+1:3*i+3], [f"drop {2*i+1}", f"drop {2*i+2}"])

    def test_buf(self):
        self.execute(COMPILER, "run", "tests/fixtures/buf_unique.kova")

    @unittest.skipUnless(shutil.which("clang") and
                         all((ROOT / "build" / lib).exists() for lib in
                             ("libkeel_rt.a", "libkova_rt_core.a")),
                         "requires clang and native runtime archives")
    def test_native_transfer_asan(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / "buf"
            self.execute("clang", "-fsanitize=address", "-fno-omit-frame-pointer",
                         "-g", "-Iruntime/abi/include", "tests/fixtures/buf_take_text.c",
                         "runtime/native/rt_types_core.c", "build/libkeel_rt.a",
                         "build/libkova_rt_core.a", "-o", binary)
            self.execute(binary)
