"""KOV-1491 end-to-end compiler integration."""

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import unittest
import sys

from test_direct_x86_64_pir_diff import CompilerTest, ROOT


HOTPATCH_PUBLISHER = r"""
#include "kova/runtime/rt_hotpatch.h"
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

# Supply the unmanaged thread context for the cross-linked compact runtime.
# The cleanup stack, isolate boundary and register restoration are real.
HOTPATCH_CROSS_BOOT = """
#include "rt_stackless_internal.h"
#include <stdlib.h>
#include <time.h>

void __wrap_keel_rt_domain_boot(void) {}
void __wrap_keel_rt_domain_shutdown(void) {}
keel_context_frame_t *keel_current_frame(void) { static keel_context_frame_t frame; return &frame; }
keel_task_ctx_t *keel_sl_current_ctx(void) { return NULL; }
keel_task_cold_t *keel_task_ctx_cold(keel_task_ctx_t *ctx) { (void)ctx; abort(); }
void keel_task_ctx_record_frame_cleanup(keel_task_ctx_t *ctx, keel_cleanup_node_t *prev) { (void)ctx; (void)prev; abort(); }
keel_scope_stacks_t *keel_task_ctx_scopes(keel_task_ctx_t *ctx) { (void)ctx; abort(); }
keel_exec_rec_t *keel_carrier_bound(void) { return NULL; }
keel_cleanup_node_t **keel_carrier_cleanup_slot(keel_exec_rec_t *rec) { (void)rec; abort(); }
keel_scope_stacks_t *keel_carrier_scopes(keel_exec_rec_t *rec) { (void)rec; abort(); }
keel_isolation_state_t *keel_carrier_isolation(keel_exec_rec_t *rec) { (void)rec; abort(); }
keel_cancel_shield_state_t keel_task_shield_state(void) { return (keel_cancel_shield_state_t){0}; }
void keel_task_restore_shield(keel_cancel_shield_state_t state) { (void)state; }
void keel_carrier_copy_stack_bounds(keel_machine_ctx_t *stack) { (void)stack; }
keel_os_thread_id_t keel_os_thread_id(void) { return pthread_self(); }
uint64_t keel_monotonic_now_ns(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) abort();
    return (uint64_t)now.tv_sec * 1000000000 + now.tv_nsec;
}
"""

HOTPATCH_EXERCISE = """
from pathlib import Path
import fcntl
import os
import select
import socket as sockets
import struct
import subprocess
import time

socket = Path("patch.sock")

def reader_count(pid):
    exe = Path("initial").resolve()
    symbols = subprocess.check_output(["nm", str(exe)], timeout=15, text=True)
    slot = next(int(row.split()[0], 16) for row in symbols.splitlines()
                if row.endswith(" kova_direct_hotpatch_slot"))
    with exe.open("rb") as elf:
        elf.seek(16)
        pie = int.from_bytes(elf.read(2), "little") == 3  # ET_DYN
    if pie:
        for row in Path(f"/proc/{pid}/maps").read_text().splitlines():
            fields = row.split(maxsplit=5)
            if len(fields) == 6 and fields[5] == str(exe) and int(fields[2], 16) == 0:
                slot += int(fields[0].split("-")[0], 16)
                break
        else:
            raise AssertionError("executable mapping not found")
    with open(f"/proc/{pid}/mem", "rb", buffering=0) as mem:
        return int.from_bytes(os.pread(mem.fileno(), 8, slot + 8), "little")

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

def expect(child, byte):
    assert select.select([child.stdout], [], [], 15)[0], f"timed out waiting for {byte}"
    actual = child.stdout.read(1)
    assert actual == byte, (byte, actual, child.poll())

# A starter must respect ownership even before bind has reached listen.
with open("patch.sock.lock", "a+") as lock, sockets.socket(sockets.AF_UNIX) as bound:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    bound.bind(str(socket))
    inode = socket.stat().st_ino
    conflict = subprocess.run(["./initial"], input=b"", capture_output=True, timeout=10)
    assert conflict.returncode > 0 and socket.stat().st_ino == inode, conflict
socket.unlink()

with subprocess.Popen(["./initial"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as crashed:
    try:
        expect(crashed, b"A")
    finally:
        crashed.kill()
    assert crashed.wait(timeout=10) < 0
assert socket.is_socket(), "abrupt exit should leave the socket path behind"

with subprocess.Popen(["./initial"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as child:
    def advance():
        child.stdin.write(b"x")

    try:
        expect(child, b"A")
        assert socket.is_socket()
        inode = socket.stat().st_ino
        with sockets.socket(sockets.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(socket))
            client.sendall(struct.pack("<IHHIQQQ", 0x50484C4B, 2, 0, 24, 4096, 4096, 0))
            status, slab, base = struct.unpack("<IIQ", client.recv(16, sockets.MSG_WAITALL))
            assert status == 0 and slab and base and mapping(child.pid, base)
            conflict = subprocess.run(["./initial"], input=b"", capture_output=True, timeout=10)
            assert conflict.returncode > 0 and conflict.stdout == b"", conflict
            assert b"hotpatch:" in conflict.stderr and b"patch.sock" in conflict.stderr, conflict
            assert not select.select([client], [], [], 0.3)[0], "active client was disconnected"
            assert mapping(child.pid, base), "in-flight slab was rolled back"
            client.sendall(struct.pack("<IHHI", 0x50484C4B, 1, 0, 0))
            assert len(client.recv(4, sockets.MSG_WAITALL)) == 4
        assert socket.is_socket() and socket.stat().st_ino == inode
        first = publish("patch1.o", 1, child.pid)
        advance()
        expect(child, b"P")  # The first patch is executing and waiting on stdin.
        assert reader_count(child.pid) == 1
        second = publish("patch2.o", 2, child.pid)
        assert second != first
        assert mapping(child.pid, first).startswith("r-x")
        advance()
        expect(child, b"B")  # The isolate boundary recovered the first patch's trap.
        assert reader_count(child.pid) == 0
        advance()
        expect(child, b"C")
        assert reader_count(child.pid) == 0
        deadline = time.monotonic() + 5
        while mapping(child.pid, first):
            assert time.monotonic() < deadline, "retired slab still mapped after trap recovery"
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
import stage1.pir.kpir_codec.{kpir_decode, kpir_encode, kpir_encode_reader_index}
import stage1.pir.kpir_incremental.{KpirDeclarationRead, kpir_declaration_digest, kpir_invalidate, kpir_invalidate_reader_index}
import stage1.pir.lkp_to_pir.{PirVerification, lkp_pir_build_source}
import stage1.pir.pir_model.{PirDigest, PirModule}
import stage1.pir.pir_verify_scc.{PirEffectContract}
import stage1.storage.map.{DomainMap, DomainSet}
import stage1.storage.vec.{DomainVec}

fn main() -> i64 {
    let source = "KIR 2\nFN first i64\nRET (int 1)\nENDFN\nFN second i64\nRET (int 2)\nENDFN\n"
    let digest = kpir_declaration_digest("old declaration") catch { return 1 }
    let reads = DomainVec[KpirDeclarationRead].new()
    defer reads.drop()
    reads.push(KpirDeclarationRead { function: "first", declaration: "const example.VALUE", digest: digest })
    reads.push(KpirDeclarationRead { function: "second", declaration: "layout example.Pair", digest: digest })
    let views = DomainSet[String].create()
    defer views.drop()
    return lkp_with_body_source[i64](source, None, |bodies: LkpBodySource| -> Result[i64, String] {
        let contracts = DomainVec[PirEffectContract].new()
        defer contracts.drop()
        let (pir, verification) = lkp_pir_build_source(bodies, "read_set.kova", views, contracts, Some(reads))?
        defer pir.destroy()
        match verification { PirVerification.Published => {}, _ => { return Ok(2) }, }
        return Ok(check_reads(pir, digest))
    }) catch message { println(message); 3 }
}

fn check_reads(pir: PirModule, digest: PirDigest) -> i64 {
    let encoded = kpir_encode(pir) catch { return 8 }
    defer encoded.drop()
    if encoded.at(4) != Some(2) { return 9 }
    let decoded = kpir_decode(encoded) catch { return 10 }
    defer decoded.destroy()
    let changed = kpir_declaration_digest("new declaration") catch { return 11 }
    let current = DomainMap[String, PirDigest].create()
    defer current.drop()
    let _constant = current.insert("const example.VALUE", changed)
    let _layout = current.insert("layout example.Pair", digest)
    let invalidated = DomainSet[u32].create()
    defer invalidated.drop()
    kpir_invalidate(decoded.read_pools(), current, invalidated) catch { return 12 }
    if invalidated.len() != 1 || !invalidated.contains(0) { return 13 }
    return check_reader_index(pir, digest, changed)
}

fn check_reader_index(pir: PirModule, digest: PirDigest, changed: PirDigest) -> i64 {
    let encoded = kpir_encode_reader_index(pir) catch { return 14 }
    defer encoded.drop()
    if encoded.len() < 136 { return 15 }
    if encoded.at(0) != Some(0x4b) || encoded.at(1) != Some(0x50) ||
        encoded.at(2) != Some(0x52) || encoded.at(3) != Some(0x49) ||
        encoded.at(4) != Some(1) || encoded.at(5) != Some(0) {
        return 16
    }
    let unchanged_map = DomainMap[String, PirDigest].create()
    defer unchanged_map.drop()
    let _u1 = unchanged_map.insert("const example.VALUE", digest)
    let _u2 = unchanged_map.insert("layout example.Pair", digest)
    let no_readers = DomainSet[String].create()
    defer no_readers.drop()
    kpir_invalidate_reader_index(encoded, unchanged_map, no_readers) catch { return 17 }
    if no_readers.len() != 0 { return 18 }

    let changed_map = DomainMap[String, PirDigest].create()
    defer changed_map.drop()
    let _c1 = changed_map.insert("const example.VALUE", changed)
    let _c2 = changed_map.insert("layout example.Pair", digest)
    let hit_readers = DomainSet[String].create()
    defer hit_readers.drop()
    kpir_invalidate_reader_index(encoded, changed_map, hit_readers) catch { return 19 }
    if hit_readers.len() != 1 || !hit_readers.contains("first") || hit_readers.contains("second") { return 20 }

    let missing_map = DomainMap[String, PirDigest].create()
    defer missing_map.drop()
    let _m1 = missing_map.insert("const example.VALUE", digest)
    let missing_readers = DomainSet[String].create()
    defer missing_readers.drop()
    kpir_invalidate_reader_index(encoded, missing_map, missing_readers) catch { return 21 }
    if missing_readers.len() != 1 || !missing_readers.contains("second") { return 22 }

    let truncated = encoded.slice(0, 72) catch { return 23 }
    defer truncated.drop()
    let scratch_readers = DomainSet[String].create()
    defer scratch_readers.drop()
    if kpir_invalidate_reader_index(truncated, unchanged_map, scratch_readers).is_ok() { return 24 }

    let bad_version = encoded.slice(0, encoded.len()) catch { return 25 }
    defer bad_version.drop()
    bad_version.set(4, 2) catch { return 26 }
    if kpir_invalidate_reader_index(bad_version, unchanged_map, scratch_readers).is_ok() { return 27 }

    let bad_checksum = encoded.slice(0, encoded.len()) catch { return 28 }
    defer bad_checksum.drop()
    let last_idx = bad_checksum.len() - 1
    let last_byte = bad_checksum.at(last_idx) ?? 0
    bad_checksum.set(last_idx, last_byte ^ 1) catch { return 29 }
    if kpir_invalidate_reader_index(bad_checksum, unchanged_map, scratch_readers).is_ok() { return 30 }
    if scratch_readers.len() != 0 { return 31 }
    return 0
}
''', encoding="utf-8")
        output = self.directory / ("read_set.exe" if os.name == "nt" else "read_set")
        self.command(self.compiler, "build", source, "-o", output, env=self.env)
        self.command(output)

    def build_native(self, input_path, output, **variables):
        # The opportunistic collector can take an exclusive pin between
        # builds. Exercise that case separately from deterministic hit counts.
        variables.setdefault("KOVA_CACHE_GC_INTERVAL_SECONDS", "disabled")
        return self.command(
            self.compiler, "build", input_path, "--opt=0", "--timings", "--format=json", "-o", output,
            env=dict(self.env, KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="1",
                     KOVA_CGU_MODE="per-module", KOVA_KPIR_TRACE="1",
                     KEEL_GLOBAL_CACHE_DIR=str(output.parent / "cache"), **variables),
            read=True,
        )

    def timings(self, log):
        for line in log.splitlines():
            if line.startswith("{"):
                record = json.loads(line)
                if "cgu_misses" in record:
                    return record
        self.fail("missing compiler timing record\n" + log[-3000:])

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
                snapshots = list((root / "cache/kpir").glob("*.kpri"))
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(list((root / "cache/kpir").glob("*.kpir")), [])
                self.assertEqual(snapshots[0].read_bytes()[:6], b"KPRI\x01\x00")
                self.assertIn("kova kpir invalidated ", log)
                warm = self.timings(self.build_native(root, exe))
                self.assertGreater(warm["cgu_hits"], 0)
                self.assertEqual(warm["cgu_misses"], 0)
            else:
                self.assertRegex(log, r"kova kpir invalidated [^\n]*read_value\n")
                self.assertEqual(timings["cgu_misses"], 1)
                self.assertEqual(timings["cgu_hits"], warm["cgu_hits"] - 1)
        self.assertNotEqual(*seen_declarations)
        self.assertEqual(unchanged, hashlib.sha256(reader.read_bytes()).digest())

    @unittest.skipUnless(os.name == "posix", "requires POSIX flock")
    def test_busy_cache_rebuilds_without_publishing(self):
        import fcntl

        root = self.directory / "busy"
        root.mkdir()
        source = root / "busy.kova"
        output = root / "busy"
        source.write_text("fn main() -> i64 { return 0 }\n")
        self.build_native(source, output)
        snapshot, = (root / "cache/kpir").glob("*.kpri")
        original = snapshot.read_bytes()
        source.write_text("fn helper() -> i64 { return 1 }\nfn main() -> i64 { return helper() }\n")
        with (root / "cache/gc.active").open("rb+") as pin:
            fcntl.flock(pin, fcntl.LOCK_EX | fcntl.LOCK_NB)
            log = self.build_native(source, output)
            self.assertIn("kova kpir invalidated main", log)
            self.assertEqual(snapshot.read_bytes(), original)
            self.command(output, status=1)
        self.build_native(source, output)
        self.assertNotEqual(snapshot.read_bytes(), original)

    def test_missing_or_corrupt_snapshot_invalidates_and_failed_build_does_not_publish(self):
        root = self.directory / "transaction"
        root.mkdir()
        source = root / "transaction.kova"
        source.write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
        output = root / ("transaction.exe" if os.name == "nt" else "transaction")
        self.build_native(source, output)
        snapshots = list((output.parent / "cache/kpir").glob("*.kpri"))
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(list((output.parent / "cache/kpir").glob("*.kpir")), [])
        snapshot = snapshots[0]
        original = snapshot.read_bytes()
        self.assertEqual(original[:6], b"KPRI\x01\x00")
        warm = self.build_native(source, output)
        self.assertNotIn("kova kpir invalidated ", warm)
        for damaged in (
            b"",
            b"KPRI\x01\x00broken",
            original[:64],
            original[:4] + b"\x02\x00" + original[6:],
            original[:-1] + bytes([original[-1] ^ 1]),
        ):
            snapshot.write_bytes(damaged)
            log = self.build_native(source, output)
            self.assertIn("kova kpir invalidated ", log)
            self.assertEqual(snapshot.read_bytes(), original)
        snapshot.unlink()
        self.assertIn("kova kpir invalidated ", self.build_native(source, output))
        before_failure = snapshot.read_bytes()
        source.write_text("fn helper() -> i64 { return 1 }\nfn main() -> i64 { return helper() }\n", encoding="utf-8")
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="1",
                   KOVA_CGU_MODE="per-module", KOVA_KPIR_TRACE="1", KOVA_STAGE_MEM_TRACE="1",
                   KEEL_GLOBAL_CACHE_DIR=str(output.parent / "cache"))
        result = subprocess.run(
            [str(self.compiler), "build", str(source), "--opt=0",
             "--link-lib=-l_kova_missing_transaction_test_library", "-o", str(output)],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("pir_default_codegen_finished", result.stdout + result.stderr)
        self.assertEqual(snapshot.read_bytes(), before_failure)
        # The backend succeeds, but the request fails later when the driver
        # attempts to publish a depfile over a directory.
        result = subprocess.run(
            [str(self.compiler), "build", str(source), "--opt=0",
             f"--emit-depfile={root}", "-o", str(output)],
            env=env, capture_output=True, text=True, timeout=120,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("cannot write depfile", result.stdout + result.stderr)
        self.assertIn("pir_default_codegen_finished", result.stdout + result.stderr)
        self.assertEqual(snapshot.read_bytes(), before_failure)
        self.build_native(source, output)
        self.assertNotEqual(snapshot.read_bytes(), before_failure)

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
        released = "kova stage memory: pir_frontend_released "
        codegen = "kova stage memory: pir_default_codegen "
        self.assertEqual(log.count(released), 1, log)
        self.assertEqual(log.count(codegen), 1, log)
        self.assertLess(log.index(released), log.index(codegen))
        self.assertIn("kova llvm input: pir-module", log)
        self.command(output)

    def test_changing_an_aspect_capture_invalidates_cached_cgu(self):
        source = self.directory / "aspect.kova"
        original = """\
fn hook(amount: i64, mut x: i64) { x += amount }
@pure
comptime fn aspect_factory(amount: i64) -> ComptimeClosure {
    return static_closure(hook, amount)
}
@aspect(aspect_factory(0))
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
            return self.timings(self.build_native(source, exe))

        self.assertGreater(build()["cgu_misses"], 0)
        self.assertEqual(build()["cgu_misses"], 0)
        self.command(exe)
        source.write_text(original.replace("@aspect(aspect_factory(0))", "@aspect(aspect_factory(1))"),
                          encoding="utf-8")
        self.assertGreater(build()["cgu_misses"], 0)
        self.command(exe, status=3)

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
extern "C" fn keel_rt_isolate_call(entry: extern "C" fn(i64) -> i64, arg: i64,
    decide: i64, ctx: i64, result: i64, trap: i64) -> bool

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
    let checked = 1 / (a - {1 if index == 1 else 99})
    let left = a.wrapping_add(b).wrapping_add(c).wrapping_add(d)
    let right = e.wrapping_add(f).wrapping_add(g).wrapping_add(h)
    return left.wrapping_add(right).wrapping_add({29 + index}).wrapping_add(checked)
}}

fn mark_isolated_b() {{
    let entry: extern "C" fn(i64) -> i64 = |a: i64| {{
        mark(b(a, 2, 3, 4, 5, 6, 7, 8))
        return 0
    }}
    let ok = unsafe {{ keel_rt_isolate_call(entry, 1, 0, 0, 0, 0) }}
    if !ok {{ mark(66) }}
}}

fn main() -> i64 {{
    mark_isolated_b()
    let _ = unsafe {{ getchar() }}
    mark_isolated_b()
    let _ = unsafe {{ getchar() }}
    mark_isolated_b()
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
                *cc, "-std=c11", "-pthread", "-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections",
                "-I", runtime / "abi/include", ROOT / "tests/rt_c99/test_rt_hotpatch_ownership.c",
                runtime / "native/rt_hotpatch.c", "-o", directory / "ownership",
            )
            self.command(directory / "ownership", env=dict(self.env, KEEL_HOTPATCH_SOCKET=""))
            self.command(
                *cc, "-std=c11", "-pthread", "-ffunction-sections", "-Wl,--gc-sections",
                "-I", runtime / "abi/include", directory / "publish.c",
                runtime / "native/rt_hotpatch.c", "-o", directory / "publish",
            )
            env = dict(self.env)
            env.pop("KEEL_HOTPATCH_SOCKET", None)
            self.command(sys.executable, directory / "exercise.py", env=env)
        else:
            (directory / "cross_boot.c").write_text(HOTPATCH_CROSS_BOOT, encoding="utf-8")
            self.command(
                "docker", "run", "--rm", "--pull=never", "--platform=linux/amd64",
                "-v", f"{directory}:/work", "-v", f"{runtime}:/runtime:ro",
                "-v", f"{ROOT / 'tests/rt_c99/test_rt_hotpatch_ownership.c'}:/ownership.c:ro",
                "-v", f"{ROOT / 'bootstrap'}:/bootstrap:ro", "-w", "/work", image,
                "sh", "-ec",
                "cc -std=gnu11 -pthread -ffunction-sections -fdata-sections -DKEEL_RT_COMPACT=1 "
                "-I/runtime/abi/include -I/runtime/native -c /runtime/native/rt_hotpatch.c "
                "/runtime/native/keel_rt.c /runtime/native/rt_stack.c /bootstrap/seed_core_compat.c cross_boot.c\n"
                "cc -pthread -Wl,--gc-sections,--wrap=keel_rt_domain_boot,--wrap=keel_rt_domain_shutdown "
                "initial.o cross_boot.o rt_hotpatch.o keel_rt.o rt_stack.o seed_core_compat.o -o initial\n"
                "cc -std=c11 -pthread -Wl,--gc-sections -I/runtime/abi/include publish.c rt_hotpatch.o -o publish\n"
                "cc -std=c11 -pthread -Wl,--gc-sections -I/runtime/abi/include /ownership.c rt_hotpatch.o -o ownership\n"
                "./ownership\n"
                "KEEL_HOTPATCH_SOCKET=patch.sock python3 exercise.py",
            )
