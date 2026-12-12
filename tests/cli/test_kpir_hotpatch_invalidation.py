"""KOV-1491 end-to-end compiler integration."""

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import sys

from test_direct_x86_64_pir_diff import CompilerTest, ROOT


HOTPATCH_PUBLISHER = r"""
#include "keel/runtime/rt_hotpatch.h"
#include <inttypes.h>
#include <stdio.h>

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    char error[512] = {0};
    uint64_t entry = 0, epoch = 0;
    int status = keel_rt_hotpatch_object_uds(argv[1], "patch.sock", "patch_b$hotpatch_body",
                                            3, 0, &entry, &epoch, error, sizeof(error));
    if (status) fprintf(stderr, "UDS patch failed (%d) %s\n", status, error);
    else printf("%" PRIx64 " %" PRIu64 "\n", entry, epoch);
    return status;
}
"""

# Cross-link the emitted ELF object with the Linux hotpatch runtime. The
# compiler's native linker uses the host object format and runtime archive.
HOTPATCH_CROSS_BOOT = """
void keel_rt_set_args(int argc, char **argv) { (void)argc; (void)argv; }
void keel_rt_domain_boot(void) {}
void keel_rt_domain_shutdown(void) {}
"""

HOTPATCH_EXERCISE = """
from pathlib import Path
import select
import subprocess
import time

socket = Path("patch.sock")

def mapping(pid, address):
    for row in Path(f"/proc/{pid}/maps").read_text().splitlines():
        bounds, permissions, *_ = row.split()
        low, high = (int(value, 16) for value in bounds.split("-"))
        if low <= address < high:
            return permissions
    return ""

def publish(path, expected_epoch, pid):
    entry, epoch = subprocess.check_output(["./publish", path], timeout=15, text=True).split()
    address = int(entry, 16)
    assert int(epoch) == expected_epoch, (entry, epoch)
    assert mapping(pid, address).startswith("r-x"), (path, entry)
    return address

with subprocess.Popen(["./initial"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as child:
    def expect(byte):
        assert select.select([child.stdout], [], [], 15)[0], f"timed out waiting for {byte}"
        actual = child.stdout.read(1)
        assert actual == byte, (byte, actual, child.poll())

    def advance():
        child.stdin.write(b"x")

    try:
        expect(b"A")
        assert socket.is_socket()
        first = publish("patch1.o", 1, child.pid)
        advance()
        expect(b"P")  # The first patch is executing and waiting on stdin.
        second = publish("patch2.o", 2, child.pid)
        assert second != first
        assert mapping(child.pid, first).startswith("r-x")
        advance()
        expect(b"B")
        advance()
        expect(b"C")
        deadline = time.monotonic() + 5
        while mapping(child.pid, first):
            assert time.monotonic() < deadline, "retired slab still mapped after the call returned"
            time.sleep(0.025)
        advance()
        assert child.wait(timeout=10) == 0
        assert not socket.exists()
    finally:
        if child.poll() is None:
            child.kill()
"""


class KpirHotpatchInvalidation(CompilerTest):
    def test_kpir_roundtrip_retains_reverse_declaration_reads(self):
        source = self.directory / "read_set.kova"
        source.write_text(r'''
import stage1.llvm_kir_module.{LkpBodySource, lkp_with_body_source}
import stage1.pir.kpir_codec.{kpir_decode, kpir_encode}
import stage1.pir.kpir_incremental.{KpirDeclarationRead, kpir_declaration_digest, kpir_invalidate}
import stage1.pir.lkp_to_pir.{PirVerification, lkp_pir_build_source}
import stage1.pir.pir_model.{PirDigest, PirModule}
import stage1.pir.pir_verify_scc.{PirEffectContract}
import std.collections.{HashMap, HashSet, Vec}

fn main() -> i64 {
    let source = "KIR 2\nFN first i64\nRET (int 1)\nENDFN\nFN second i64\nRET (int 2)\nENDFN\n"
    let digest = kpir_declaration_digest("old declaration") catch { return 1 }
    let reads = Vec[KpirDeclarationRead].new()
    defer reads.destroy()
    reads.push(KpirDeclarationRead { function: "first", declaration: "const example.VALUE", digest: digest })
    reads.push(KpirDeclarationRead { function: "second", declaration: "layout example.Pair", digest: digest })
    let views = HashSet[String].create()
    defer views.destroy()
    return lkp_with_body_source[i64](source, None, |bodies: LkpBodySource| -> Result[i64, String] {
        let contracts = Vec[PirEffectContract].new()
        defer contracts.destroy()
        let (pir, verification) = try lkp_pir_build_source(bodies, "read_set.kova", views, contracts, Some(reads))
        defer pir.destroy()
        match verification { PirVerification.Published => {}, _ => { return Ok(2) }, }
        return Ok(check_reads(pir, digest))
    }) catch message { println(message); 3 }
}

fn check_reads(pir: PirModule, digest: PirDigest) -> i64 {
    let encoded = kpir_encode(pir) catch { return 8 }
    defer encoded.destroy()
    if encoded.at(4) != Some(2) { return 9 }
    let decoded = kpir_decode(encoded) catch { return 10 }
    defer decoded.destroy()
    let changed = kpir_declaration_digest("new declaration") catch { return 11 }
    let current = HashMap[String, PirDigest].create()
    defer current.destroy()
    let _constant = current.insert("const example.VALUE", changed)
    let _layout = current.insert("layout example.Pair", digest)
    let invalidated = HashSet[u32].create()
    defer invalidated.destroy()
    kpir_invalidate(decoded.read_pools(), current, invalidated) catch { return 12 }
    if invalidated.len() != 1 || !invalidated.contains(0) { return 13 }
    return 0
}
''', encoding="utf-8")
        output = self.directory / ("read_set.exe" if os.name == "nt" else "read_set")
        self.command(self.compiler, "build", source, "-o", output, env=self.env)
        self.command(output)

    def build_native(self, input_path, output, **variables):
        return self.command(
            self.compiler, "build", input_path, "--opt=0", "--timings", "--format=json", "-o", output,
            env=dict(self.env, KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="1",
                     KEEL_CGU_MODE="per-module", KOVA_KPIR_TRACE="1",
                     KEEL_GLOBAL_CACHE_DIR=str(output.parent / "cache"), **variables),
            read=True,
        )

    def timings(self, log):
        return json.loads(next(line for line in log.splitlines() if line.startswith('{"project_resolve_us"')))

    def declaration_edit(self, name, original, changed, consumer_text, first, second, kind):
        root = self.directory / name
        source = root / "src"
        source.mkdir(parents=True)
        (root / "mod.kova").write_text('Mod { name: "demo", paths: ["src"] }\n', encoding="utf-8")
        declared = source / "declared.kova"
        reader = source / "reader.kova"
        reader.write_text(consumer_text, encoding="utf-8")
        (source / "main.kova").write_text(
            "import reader.{read_value}\nfn main() -> i64 { print_i64(read_value()); return 0 }\n",
            encoding="utf-8",
        )
        unchanged = hashlib.sha256(reader.read_bytes()).digest()
        exe = root / ("demo.exe" if os.name == "nt" else "demo")
        seen_declarations = []
        warm = None
        for declaration, expected in ((original, first), (changed, second)):
            declared.write_text(declaration, encoding="utf-8")
            log = self.build_native(root, exe)
            self.assertEqual(self.command(exe, read=True).strip(), str(expected))
            trace = re.search(r"kova kpir reads [^\n]*read_value\n((?:(?:const|layout) [^\n]+\n)*)", log)
            self.assertIsNotNone(trace, log[-3000:])
            read = re.search(rf"^{kind} .+?=([0-9a-f:]+)$", trace[1], re.MULTILINE)
            self.assertIsNotNone(read, log[-3000:])
            seen_declarations.append(read[1])
            timings = self.timings(log)
            self.assertGreater(timings["cgu_misses"], 0)
            if declaration == original:
                snapshots = list((root / "cache/kpir").glob("*.kpir"))
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(snapshots[0].read_bytes()[:6], b"KPIR\x02\x00")
                self.assertNotIn("kova kpir invalidated ", log)
                warm = self.timings(self.build_native(root, exe))
                self.assertGreater(warm["cgu_hits"], 0)
                self.assertEqual(warm["cgu_misses"], 0)
            else:
                self.assertRegex(log, r"kova kpir invalidated [^\n]*read_value\n")
                self.assertEqual(timings["cgu_misses"], 1)
                self.assertEqual(timings["cgu_hits"], warm["cgu_hits"] - 1)
        self.assertNotEqual(*seen_declarations)
        self.assertEqual(unchanged, hashlib.sha256(reader.read_bytes()).digest())

    def test_const_edit_recompiles_an_unedited_reader(self):
        before = "package declared\npub const VALUE: i64 = 17\n"
        self.declaration_edit(
            "const-edit", before, before.replace("17", "37"),
            "package reader\nimport declared.{VALUE}\npub fn read_value() -> i64 { return VALUE }\n",
            17, 37, "const",
        )

    def test_inline_comptime_const_edit_recompiles_an_unedited_reader(self):
        before = "package declared\npub const VALUE: i64 = 17\n"
        self.declaration_edit(
            "inline-comptime-edit", before, before.replace("17", "37"),
            "package reader\nimport declared.{VALUE}\n"
            "comptime fn value() -> i64 { return VALUE }\n"
            "pub fn read_value() -> i64 { return comptime { value() } }\n",
            17, 37, "const",
        )

    def test_layout_edit_recompiles_an_unedited_reader(self):
        before = """\
package declared
@repr(.c)
pub struct Pair { pub data: i64, pub sentinel: i64 }
"""
        self.declaration_edit(
            "layout-edit", before, before.replace("data: i64, pub sentinel: i64", "sentinel: i64, pub data: i64"),
            """\
package reader
import declared.{Pair}
pub fn read_value() -> i64 {
    let record = Pair { data: 23, sentinel: 99 }
    return record.data
}
""",
            23, 23, "layout",
        )

    def test_default_native_build_skips_text_kir_materialization(self):
        source = self.directory / "default_pipeline.kova"
        source.write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
        output = self.directory / ("default_pipeline.exe" if os.name == "nt" else "default_pipeline")
        log = self.build_native(source, output, KOVA_STAGE_MEM_TRACE="1", KOVA_LLVM_IR_TRACE="1")
        report = self.timings(log)
        self.assertEqual(report["kir_deserialize_us"], 0)
        self.assertTrue(report["kir_materialization_skipped"])
        self.assertIn("kova stage memory: pir_default_codegen ", log)
        self.assertIn("kova llvm input: pir-module", log)
        self.command(output)

    def test_moving_an_inline_aspect_statement_invalidates_debug_cgu(self):
        source = self.directory / "aspect.kova"
        original = """\
fn hook() {}
@pure
comptime fn aspect_factory() -> ComptimeClosure {
    return static_closure(hook)
}
@aspect(aspect_factory())
fn target(mut x: i64) -> i64 {
    let increment = x + 2

    x = increment * 3
    return x
}
fn main() -> i64 {
    let mut x = 1
    return target(mut x) - 9
}
"""
        source.write_text(original, encoding="utf-8")
        exe = self.directory / ("aspect.exe" if os.name == "nt" else "aspect")
        def build():
            return self.timings(self.build_native(source, exe, KEEL_KIR_LOCS="1"))

        self.assertGreater(build()["cgu_misses"], 0)
        self.assertEqual(build()["cgu_misses"], 0)
        source.write_text(original.replace("\n\n    x = increment * 3\n", "\n    x = increment * 3\n\n"),
                          encoding="utf-8")
        self.assertGreater(build()["cgu_misses"], 0)
        self.command(exe)

    def test_direct_executable_dispatches_uds_patches_and_reclaims_retired_slabs(self):
        native = platform.system() == "Linux" and platform.machine().lower() in ("x86_64", "amd64")
        image = os.environ.get("KOVA_HOTPATCH_LINUX_IMAGE")
        if not native and not image:
            self.skipTest("requires Linux x86_64 or KOVA_HOTPATCH_LINUX_IMAGE")

        directory = self.directory
        compiler_env = dict(self.env, KEEL_HOTPATCH_SYMBOL="patch_b", KEEL_HOTPATCH_SLOT="3",
                            KEEL_FRONTEND_CACHE="0")
        source = directory / "direct_hotpatch.kova"
        for index, name in enumerate(("initial" if native else "initial.o", "patch1.o", "patch2.o")):
            block = "mark(80); let _ = unsafe { getchar() };" if index == 1 else ""
            source.write_text(f"""\
extern "C" fn putchar(value: i32) -> i32
extern "C" fn fflush(stream: i64) -> i32
extern "C" fn getchar() -> i32

fn mark(value: i64) {{
    unsafe {{
        let _ = putchar(builtin.lossy_to[i32](value))
        let _ = fflush(0)
    }}
}}

@io
@export("patch_b")
pub fn b(a: i64, b: i64, c: i64, d: i64, e: i64, f: i64, g: i64, h: i64) -> i64 {{
    {block}
    let left = a.wrapping_add(b).wrapping_add(c).wrapping_add(d)
    let right = e.wrapping_add(f).wrapping_add(g).wrapping_add(h)
    return left.wrapping_add(right).wrapping_add({29 + index})
}}

fn call_b() -> i64 {{ return b(1, 2, 3, 4, 5, 6, 7, 8) }}

fn main() -> i64 {{
    mark(call_b())
    let _ = unsafe {{ getchar() }}
    mark(call_b())
    let _ = unsafe {{ getchar() }}
    mark(call_b())
    let _ = unsafe {{ getchar() }}
    return 0
}}
""", encoding="utf-8")
            mode = "--hotpatch-sock=patch.sock" if native and index == 0 else "--emit-obj"
            self.command(
                self.compiler, "build", source, mode, "--backend=direct-strict",
                "--target=x86_64-unknown-linux-gnu", "--hotpatch", "-o", directory / name,
                env=compiler_env,
            )

        (directory / "publish.c").write_text(HOTPATCH_PUBLISHER, encoding="utf-8")
        (directory / "exercise.py").write_text(HOTPATCH_EXERCISE, encoding="utf-8")
        runtime = ROOT / "runtime"
        if native:
            cc = shlex.split(os.environ.get("CC", shutil.which("cc") or "cc"))
            self.command(
                *cc, "-std=c11", "-pthread", "-I", runtime / "abi/include", directory / "publish.c",
                runtime / "native/rt_hotpatch.c", "-o", directory / "publish",
            )
            env = dict(self.env)
            env.pop("KEEL_HOTPATCH_SOCKET", None)
            self.command(sys.executable, directory / "exercise.py", env=env)
        else:
            (directory / "cross_boot.c").write_text(HOTPATCH_CROSS_BOOT, encoding="utf-8")
            self.command(
                "docker", "run", "--rm", "--pull=never", "--platform=linux/amd64",
                "-v", f"{directory}:/work", "-v", f"{runtime}:/runtime:ro", "-w", "/work", image,
                "sh", "-ec",
                "cc -std=c11 -pthread -I/runtime/abi/include -c /runtime/native/rt_hotpatch.c -o hotpatch.o\n"
                "cc -pthread initial.o cross_boot.c hotpatch.o -o initial\n"
                "cc -std=c11 -pthread -I/runtime/abi/include publish.c hotpatch.o -o publish\n"
                "KEEL_HOTPATCH_SOCKET=patch.sock python3 exercise.py",
            )
