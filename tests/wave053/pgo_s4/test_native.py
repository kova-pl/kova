"""Use the real v2 matcher and native object writers. Inspect final instruction PCs."""
import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
TOOLS = os.pathsep.join(("/opt/homebrew/opt/llvm/bin", os.environ["PATH"]))

# Complete objects from the same CBPIR fixture lowered at f0c3f725f.
BASE = (
    "8fb6a1c5a7c8230d34012c7c46291f7c2a6a3055b87baad3d71334802d5fec24",
    "92ba9be00c3406a6073d779611bf2cfad778256dc209dc25c0cf533b29caf69c",
    "4561f1778c01ff69c9b94e1fc7a209f7752d6e5b163870504f4fcdc714d36d63",
    "bfdfbd015591b63038c6c0b19afc55db6a2a82457173f761b0b24ba4cc329b8e",
    "c846b3abad1fc69bdbf5f70764dcaaffa755d85dc3b4e4583f277e919ba5f471",
    "5c83c24303ef5ef1ab0bc55c4307c47b805f1e4cd7a8c8c3098ff12870f59c3a",
)


class Native(unittest.TestCase):
    @classmethod
    def invoke(cls, *cmd, legacy=False):
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                   KOVA_CGU_JOBS="2", KOVA_DIRECT_WIN64_LEGACY=str(int(legacy)))
        result = subprocess.run(cmd, cwd=cls.work, env=env, capture_output=True,
                                text=True, timeout=270)
        if result.returncode:
            raise AssertionError((result.stdout + result.stderr)[-3000:])
        return result.stdout

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        exe = cls.work / "native"
        cls.invoke(KOVA, "build", "--opt=0", HERE / "native.kova", "-o", exe)
        cls.objects = {}
        for legacy in (False, True):
            lines = cls.invoke(exe, legacy=legacy).splitlines()
            if len(lines) != 22:
                raise AssertionError("missing native objects")
            for i, line in enumerate(lines):
                obj = cls.work / f"{int(legacy)}-{i}.o"
                obj.write_bytes(bytes.fromhex(line))
                key = i + 20 * legacy if i < 20 else ("void", legacy, i % 2)
                cls.objects[key] = obj

    def inspect_obj(self, tool, index, *args):
        path = shutil.which("llvm-" + tool, path=TOOLS)
        self.assertIsNotNone(path, tool)
        return self.invoke(path, *args, self.objects[index])

    def code(self, index):
        return self.inspect_obj("objdump", index, "-d", "--no-show-raw-insn", "--print-imm-hex")

    def test_unprofiled_bytes(self):
        for i, digest in enumerate(BASE[:4] * 2 + BASE[4:]):
            self.assertEqual(hashlib.sha256(self.objects[2*i].read_bytes()).hexdigest(), digest)

    def test_layout_and_saved_registers(self):
        for i in (1, 3, 5, 7, 27):
            for reverse in (False, True):
                with self.subTest(target=i, reverse=reverse):
                    asm = self.code(i + 8 * reverse)
                    arm = i < 5
                    branch = ("cbnz" if reverse else "cbz") if arm else ("jne" if reverse else "je")
                    jump = re.search(rf"\b{branch}\s+(?:w\d+, )?0x([0-9a-f]+)", asm)
                    self.assertIsNotNone(jump, asm)
                    hot, cold = ("de", "6f") if reverse else ("6f", "de")
                    prefix = "#" if arm else "$"
                    common = asm.index(prefix + "0x14d")
                    self.assertLess(jump.end(), asm.index(prefix + "0x" + hot))
                    self.assertLess(asm.index(prefix + "0x" + hot), common)
                    dest = re.search(rf"(?m)^\s*{jump[1]}:", asm)
                    self.assertIsNotNone(dest, asm)
                    self.assertLess(common, dest.start())
                    self.assertLess(dest.start(), asm.index(prefix + "0x" + cold))
                    if arm:
                        home = "18" if reverse else "10"
                        self.assertIn(f"x19, [sp, #0x{home}]", asm)
                        self.assertRegex(asm, r"ldp\s+x20, x19")
                    elif i != 27:
                        reg = ("r8" if reverse else "rdx") if i == 7 else ("rdx" if reverse else "rsi")
                        self.assertIn(f"%{reg}, %rbx", asm)
                        self.assertRegex(asm, r"popq\s+%rbx")

    def test_cfg_trap_tail(self):
        for i, jump, trap in ((17, "cbnz", "brk"), (19, "jne", "ud2")):
            asm = self.code(i)
            self.assertLess(asm.index(jump), asm.index("0xde"))
            self.assertNotRegex(asm[asm.index(jump):asm.index("0xde")], r"\b(?:b|jmp)\s+0x")
            self.assertLess(asm.index("0xde"), asm.index(trap))
            self.assertLess(self.code(i-1).index(trap), self.code(i-1).index("0xde"))

    def test_legacy_win64_implicit_exit(self):
        asm = self.code(("void", True, 1))
        cold = re.search(r"\bje\s+0x([0-9a-f]+)", asm)
        self.assertIsNotNone(cold, asm)
        start = re.search(rf"(?m)^\s*{cold[1]}:", asm)
        self.assertIsNotNone(start, asm)
        continuation = asm.index("$0x14d")
        self.assertLess(continuation, start.start())
        # The last instruction before the outlined arm must skip to the epilogue.
        jump = re.search(r"\bjmp\s+0x([0-9a-f]+)[^\n]*\n?\Z", asm[continuation:start.start()])
        self.assertIsNotNone(jump, asm)
        exit_pc = re.search(rf"(?m)^\s*{jump[1]}:", asm)
        self.assertIsNotNone(exit_pc, asm)
        self.assertLess(start.start(), asm.index("$0xde"))
        self.assertLess(asm.index("$0xde"), exit_pc.start())
        self.assertRegex(asm[exit_pc.start():], r"(?s)^\s*[0-9a-f]+:\s+(?:addq|leaq|popq|leave).*\bretq")

    def test_metadata(self):
        for i in (1, 3, 5, 9, 11, 13, 17, 19):
            self.inspect_obj("dwarfdump", i, "--verify")
            section = "__compact_unwind" if i in (1, 9) else ".eh_frame"
            self.assertIn(section, self.inspect_obj("readobj", i, "--sections"))
        for i in (7, 15):
            unwind = self.inspect_obj("readobj", i, "--unwind")
            self.assertIn("PUSH_NONVOL reg=RBX", unwind)
            self.assertIn("FrameRegister: RBP", unwind)

    @unittest.skipUnless(platform.system() == "Darwin" and platform.machine() == "arm64",
                         "host Mach-O execution")
    def test_linked_paths(self):
        src = self.work / "caller.c"
        src.write_text("""
extern long choose(long, long, long);
void keel_trap_with_kind(void) { __builtin_trap(); }
int main(void) {
    return choose(1, 17, 19) != 478 || choose(0, 17, 19) != 593;
}
""")
        for i in (0, 1, 9):
            exe = self.work / f"app{i}"
            self.invoke("cc", src, self.objects[i], "-o", exe)
            self.invoke(exe)
            asm = self.invoke(shutil.which("llvm-objdump", path=TOOLS), "-d", exe)
            self.assertIn("<_choose>:", asm)
            if i:
                body = asm.split("<_choose>:", 1)[1]
                self.assertLess(body.index("#0x14d"), body.index("#0xde" if i == 1 else "#0x6f"))


if __name__ == "__main__":
    unittest.main()
