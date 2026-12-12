"""KOV-1491 end-to-end compiler integration."""

import hashlib
import json
import os
import platform
import re
import shlex
import shutil

from test_direct_x86_64_pir_diff import CompilerTest, ROOT


HOTPATCH_DRIVER = r"""
#include "keel/runtime/rt_hotpatch.h"
#include <stdio.h>
#include <stdlib.h>
#include <sys/wait.h>
#include <unistd.h>

extern long call_b(long);
extern _Atomic(uintptr_t) kova_direct_hotpatch_slot;

static int executable_page_is_rx(uintptr_t address) {
    FILE *maps = fopen("/proc/self/maps", "r");
    if (!maps) return 0;
    char line[512], permissions[5];
    unsigned long begin, end;
    int result = 0;
    while (fgets(line, sizeof(line), maps)) {
        if (sscanf(line, "%lx-%lx %4s", &begin, &end, permissions) == 3 &&
            begin <= address && address < end) {
            result = permissions[0] == 'r' && permissions[1] == '-' && permissions[2] == 'x';
            break;
        }
    }
    fclose(maps);
    return result;
}

int main(int argc, char **argv) {
    static keel_dev_ctx_t ctx;
    const uint32_t slot = 3;
    const char *socket = "direct-hotpatch.sock";
    if (argc != 2 || call_b(7) != 17 || keel_hp_init(&ctx, socket)) return 1;

    /* Execute and poll on the same thread, so slab reclamation is quiescent. */
    atomic_store(&kova_direct_hotpatch_slot, (uintptr_t)&ctx.fn_slots[slot]);
    pid_t child = fork();
    if (child < 0) return 2;
    if (child == 0) {
        char error[512] = {0};
        uint64_t entry = 0, epoch = 0;
        int rc = keel_rt_hotpatch_object_uds(argv[1], socket, "patch_b$hotpatch_body",
                                            slot, 0, &entry, &epoch, error, sizeof(error));
        if (rc) fprintf(stderr, "UDS patch failed (%d) %s\n", rc, error);
        _exit(rc || !entry || epoch != 1);
    }
    int status = 0;
    for (int i = 0; i < 100; ++i) {
        keel_hp_poll_once(&ctx, 100);
        if (waitpid(child, &status, WNOHANG) == child) break;
        if (i == 99) return 3;
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status)) return 4;
    uintptr_t entry = keel_hp_slot_entry(&ctx, slot);
    if (atomic_load(&ctx.epoch) != 1 || !entry || !executable_page_is_rx(entry)) return 5;
    if (call_b(7) != 37) return 6;

    atomic_store(&kova_direct_hotpatch_slot, 0);
    keel_hp_shutdown(&ctx, socket);
    if (call_b(7) != 17) return 7;
    puts("A -> B updated through fn_slots on an RX slab");
    return 0;
}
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

    def test_direct_stable_entry_dispatches_through_live_uds_slot(self):
        native = platform.system() == "Linux" and platform.machine().lower() in ("x86_64", "amd64")
        image = os.environ.get("KOVA_HOTPATCH_LINUX_IMAGE")
        if not native and not image:
            self.skipTest("requires Linux x86_64 or KOVA_HOTPATCH_LINUX_IMAGE")

        directory = self.directory
        compiler_env = dict(self.env, KEEL_HOTPATCH_SYMBOL="patch_b", KEEL_FRONTEND_CACHE="0")
        source = directory / "direct_hotpatch.kova"
        for value, name in ((10, "initial.o"), (30, "patch.o")):
            source.write_text(f"""@export("patch_b")
pub fn b(value: i64) -> i64 {{ return value.wrapping_add({value}) }}

@export("call_b")
pub fn a(value: i64) -> i64 {{ return b(value) }}
""", encoding="utf-8")
            self.command(
                self.compiler, "build", source, "--emit-obj", "--backend=direct-strict",
                "--target=x86_64-unknown-linux-gnu", "--hotpatch", "-o", directory / name,
                env=compiler_env,
            )

        (directory / "driver.c").write_text(HOTPATCH_DRIVER, encoding="utf-8")
        runtime = ROOT / "runtime"
        if native:
            cc = shlex.split(os.environ.get("CC", shutil.which("cc") or "cc"))
            self.command(
                *cc, "-std=c11", "-I", runtime / "abi/include", directory / "driver.c",
                directory / "initial.o", runtime / "native/rt_hotpatch.c", "-o", directory / "driver",
            )
            trace = self.command(directory / "driver", "patch.o", read=True)
        else:
            trace = self.command(
                "docker", "run", "--rm", "--pull=never", "--platform=linux/amd64",
                "-v", f"{directory}:/work", "-v", f"{runtime}:/runtime:ro", "-w", "/work", image,
                "sh", "-ec",
                "cc -std=c11 -I/runtime/abi/include driver.c initial.o "
                "/runtime/native/rt_hotpatch.c -o driver && ./driver patch.o",
                read=True,
            )
        self.assertIn("A -> B updated through fn_slots on an RX slab", trace)
