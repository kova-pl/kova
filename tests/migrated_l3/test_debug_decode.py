"""Migrate tests/test_debug_decode.cpp to public CLI/C-ABI entry points.

Standalone:
    python3 -B tests/migrated_l3/test_debug_decode.py <keelc> [--backend-rsp PATH]

Assertion map (native -> Python):
  parse_report(40-52)                       -> report() used by all decode tests
  test_v1(62-83)                            -> test_v1_legacy_packet
  test_invalid_packets(85-108)              -> test_invalid_packets_and_null_abi
  TestDirectory(111-126)                    -> class probe dir + per-case TemporaryDirectory
  nested_kir_for_sources/nested_kir(128-154)-> NESTED_KIR + kir()
  test_external_source_paths(156-181)       -> test_external_source_paths
  test_release_metadata(184-217)            -> test_release_metadata + test_inspect_ir_nounwind
  test_release_sidecar(252-273)             -> test_release_sidecar
  test_symbolization(275-372)               -> test_symbolization
  test_release_c_bridge(374-381)            -> test_release_c_bridge
  test_release_capture_selection(383-405)   -> test_release_capture_selection
  main(409-417)                             -> test_release_metadata object parity

Explicit blockers are listed in ``BLOCKERS``. A test helper never replaces a
missing observation with a generic success assertion.
"""

from __future__ import annotations

import argparse
import binascii
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


BLOCKERS = (
    "PathVirtualizer has no CLI/C-ABI injection: exact root/app -> /keel-ws/app, "
    "root/dep -> /keel-pkg/<pkg>@<version>-<hash>, and duplicate out-of-root "
    "basenames -> /keel-ext/<hash> cannot be asserted; literal virtual KIR paths "
    "are used for the observable path behavior.",
    "Exact emitted LLVM text is not available through the public KIR API: "
    "emissionKind: LineTablesOnly and absence of landingpad cannot be inspected "
    "with release_symbols enabled; DWARF line-table shape and nounwind are checked "
    "instead.",
    "CrashOutputEnvironment is process-global with no public setter; child-only "
    "subprocess environments verify compact/capture selection without mutating "
    "the test process.",
    "This fixture can produce an empty captured image table; when so, no build "
    "ID exists to mutate and build_id_mismatch is unobservable. The captured "
    "frame's image_unavailable reason remains asserted.",
)

MAGIC = 0x4C45454B
FATAL_MAGIC = 0x50415254
DEBUG_IMAGE_MAIN = 1
TRAP_KIND_DIV_BY_ZERO = 4
V1_WIRE_SIZE = 636
V2_WIRE_SIZE = 4740
FATAL_WIRE_SIZE = 4772
V2_CRC = 4736
V2_FRAME_COUNT = 36
V2_IMAGES = 376
V2_IMAGE_SIZE = 224
V2_IMAGE_COUNT = 368
V2_IMAGE_BUILD_ID = 160
V2_FRAMES = 3960
V2_MAX_FRAMES = 32
V2_MODULE_BASE = 4728
FATAL_SUMMARY = 4736
EXE_SUFFIX = ".exe" if os.name == "nt" else ""
RELEASE_SIDECAR_REQUIRED = unittest.skipIf(
    os.name == "nt", "release line-table sidecars require Mach-O or ELF"
)

NESTED_KIR = '''KIR 2
PACKAGE "app"
EXT keel_argc i64
; @file 0 "{workspace}"
; @file 1 "{package}"
; @loc 1 10 1
FN leaf i64 divisor:i64
; @loc 1 11 5
RET (bin / (int 42) (var divisor))
ENDFN
; @loc 1 20 1
FN middle i64 divisor:i64
; @loc 1 21 5
RET (call leaf (var divisor))
ENDFN
; @loc 0 30 1
FN main i64
; @loc 0 31 5
LET divisor i64 (bin - (call keel_argc) (int 1))
; @loc 0 32 5
RET (call middle (var divisor))
ENDFN
'''

PROBE = '''extern "c" fn keel_argv(index: i64) -> String
extern "c" fn keel_read_file(path: String) -> String
extern "c" fn keel_debug_decode_packet_json(packet: String, symbols: String) -> String
extern "c" fn keel_debug_decode_packet_json_null_abi(packet: *u8, symbols: *u8) -> String
extern "c" fn keel_backend_link_kir_ex(kir: String, output: String, obj: String, opt: i64, self_link: i64, libraries: String, verify: i64, retain: i64) -> i64
extern "c" fn keel_backend_link_kir_with_symbols(kir: String, output: String, obj: String, opt: i64, self_link: i64, libraries: String, verify: i64, retain: i64, release_symbols: i64) -> i64
extern "c" fn keel_backend_inspect_kir_target(kir: String, opt: i64, llvm: i64, graph: String, header: String, dump: i64, target: String, debug: i64) -> i64

fn main() -> i64 {
    let mode = unsafe { keel_argv(1) }
    if mode == "null" {
        let null_pointer = unsafe { ptr.from_addr[*u8](0) }
        println(unsafe { keel_debug_decode_packet_json_null_abi(null_pointer, null_pointer) })
        return 0
    }
    if mode == "decode" {
        println(unsafe { keel_debug_decode_packet_json(unsafe { keel_argv(2) }, unsafe { keel_argv(3) }) })
        return 0
    }
    if mode == "inspect" {
        return unsafe { keel_backend_inspect_kir_target(unsafe { keel_read_file(unsafe { keel_argv(2) }) }, 3, 1, "", "", 0, "", 0) }
    }
    if mode == "link-symbols" {
        return unsafe { keel_backend_link_kir_with_symbols(unsafe { keel_read_file(unsafe { keel_argv(2) }) }, unsafe { keel_argv(3) }, unsafe { keel_argv(4) }, 3, 0, "", 1, 0, 1) }
    }
    if mode == "link-symbols-o2" {
        return unsafe { keel_backend_link_kir_with_symbols(unsafe { keel_read_file(unsafe { keel_argv(2) }) }, unsafe { keel_argv(3) }, unsafe { keel_argv(4) }, 2, 0, "", 1, 0, 1) }
    }
    if mode == "link-compact" {
        return unsafe { keel_backend_link_kir_ex(unsafe { keel_read_file(unsafe { keel_argv(2) }) }, unsafe { keel_argv(3) }, unsafe { keel_argv(4) }, 3, 0, "", 1, 0) }
    }
    return 2
}
'''

SHIM = '''#include <stdint.h>
extern const char* keel_debug_decode_packet_json(const char*, const char*);
const char* keel_debug_decode_packet_json_null_abi(const uint8_t* packet, const uint8_t* symbols) {
    return keel_debug_decode_packet_json((const char*)packet, (const char*)symbols);
}
'''


def crc(data: bytes, offset: int) -> bytes:
    out = bytearray(data)
    struct.pack_into("<I", out, offset, binascii.crc32(bytes(out[:offset])) & 0xFFFFFFFF)
    return bytes(out)


def v1_packet() -> bytes:
    p = bytearray(V1_WIRE_SIZE)
    struct.pack_into("<IIQQQIIQ", p, 0, MAGIC, 1, 0, 0, 7, 0, 1, 0)
    struct.pack_into("<Q", p, 368, 0x1234)
    struct.pack_into("<Q", p, 624, 0x1000)
    return crc(bytes(p), 632)


def v2_packet() -> bytes:
    p = bytearray(V2_WIRE_SIZE)
    struct.pack_into("<IIQQQIIQ", p, 0, MAGIC, 2, 0, 0, 7, 0, 1, 0)
    struct.pack_into("<II", p, V2_IMAGE_COUNT, 1, 0)
    image = V2_IMAGES
    struct.pack_into("<IIQQQ", p, image, 1, DEBUG_IMAGE_MAIN, 0x10000, 0x2000, 0)
    p[image + 32:image + 39] = b"app\0\0\0\0"
    p[image + V2_IMAGE_BUILD_ID:image + V2_IMAGE_BUILD_ID + 40] = b"a" * 40
    struct.pack_into("<QQII", p, V2_FRAMES, 0x10000, 0, 1, 0)
    struct.pack_into("<Q", p, V2_MODULE_BASE, 0x10000)
    return crc(bytes(p), V2_CRC)


def fatal_as_v2(fatal: bytes, frame_count: int | None = None) -> bytes:
    # Fatal adds a 32-byte summary before its own CRC; the leading v2 payload
    # ends at the regular v2 CRC slot.
    if len(fatal) != FATAL_WIRE_SIZE:
        raise AssertionError(f"expected {FATAL_WIRE_SIZE}-byte fatal wire, got {len(fatal)}")
    p = bytearray(fatal[:V2_CRC])
    p.extend(b"\0\0\0\0")
    struct.pack_into("<II", p, 0, MAGIC, 2)
    if frame_count is not None:
        struct.pack_into("<I", p, V2_FRAME_COUNT, frame_count)
    return crc(bytes(p), V2_CRC)


def image_with_id(packet: bytes, image_id: int) -> int:
    count = struct.unpack_from("<I", packet, V2_IMAGE_COUNT)[0]
    for index in range(min(count, 16)):
        offset = V2_IMAGES + index * V2_IMAGE_SIZE
        if struct.unpack_from("<I", packet, offset)[0] == image_id:
            return offset
    raise AssertionError(f"captured frame has no image {image_id}")


def find_llvm_tool(name: str) -> str:
    candidates = (
        name, f"{name}-23", f"{name}-22",
        f"/usr/lib/llvm-23/bin/{name}", f"/usr/lib/llvm-22/bin/{name}",
        f"/opt/homebrew/opt/llvm/bin/{name}", f"/usr/local/opt/llvm/bin/{name}",
    )
    return next((found for candidate in candidates if (found := shutil.which(candidate))), "")


class DebugDecodeMigrationTests(unittest.TestCase):
    compiler: Path | None = None
    backend_rsp: str | None = None
    suite: TemporaryDirectory | None = None
    probe: Path | None = None
    dwarfdump = ""

    @classmethod
    def setUpClass(cls):
        if cls.compiler is None:
            raise unittest.SkipTest("compiler argument is required")
        cls.compiler = Path(cls.compiler).resolve()
        if not cls.compiler.is_file():
            raise unittest.SkipTest(f"compiler not found: {cls.compiler}")
        rsp = cls.backend_rsp or os.environ.get("KEEL_BACKEND_RSP")
        if not rsp:
            sibling = cls.compiler.with_name("keel_backend_libs.rsp")
            rsp = str(sibling) if sibling.is_file() else None
        cls.backend_rsp = rsp
        cls.dwarfdump = find_llvm_tool("llvm-dwarfdump")
        cls.suite = TemporaryDirectory(prefix="keel-debug-decode-migration-")
        cls.probe = Path(cls.suite.name) / ("abi-probe" + EXE_SUFFIX)
        if cls.backend_rsp and Path(cls.backend_rsp).is_file():
            src = Path(cls.suite.name) / "abi_probe.keel"
            src.write_text(PROBE, encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k != "KEEL_CRASH_OUT"}
            env["KEEL_BACKEND_RSP"] = str(cls.backend_rsp)
            clang = find_llvm_tool("clang")
            if not clang:
                raise RuntimeError("clang is required to build the null-argument C ABI shim")
            shim = Path(cls.suite.name) / "null_shim.c"
            shim.write_text(SHIM, encoding="utf-8")
            shim_obj = Path(cls.suite.name) / "null_shim.o"
            compiled = subprocess.run(
                [clang, "-c", str(shim), "-o", str(shim_obj)],
                capture_output=True, text=True, timeout=120, env=env,
            )
            if compiled.returncode != 0:
                raise RuntimeError("could not build null-argument ABI shim:\n" + compiled.stdout + compiled.stderr)
            result = subprocess.run(
                [str(cls.compiler), "build", str(src), "--self-link", "--opt=2",
                 f"--link-lib={shim_obj}", "-o", str(cls.probe)],
                capture_output=True, text=True, timeout=300, env=env,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    "could not build ABI probe; run with --backend-rsp or KEEL_BACKEND_RSP:\n"
                    + result.stdout + result.stderr
                )

    @classmethod
    def tearDownClass(cls):
        if cls.suite is not None:
            cls.suite.cleanup()

    def setUp(self):
        self._case = TemporaryDirectory(prefix="keel-debug-decode-case-")
        self.work = Path(self._case.name)

    def tearDown(self):
        self._case.cleanup()

    def run_ok(self, argv, *, env=None, timeout=180):
        result = subprocess.run(
            [str(a) for a in argv], capture_output=True, text=True, timeout=timeout,
            env=env or os.environ.copy(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def decode(self, packet, symbols):
        return self.run_ok([self.compiler, "debug", "decode", packet, "--symbols", symbols, "--json"]).stdout.strip()

    def report(self, text, status, kind):
        try:
            value = json.loads(text)
        except json.JSONDecodeError as error:
            self.fail(f"invalid JSON {text!r}: {error}")
        self.assertIsInstance(value, dict, text)
        self.assertEqual(value.get("schema_version"), 1, text)
        if status is not None:
            self.assertEqual(value.get("status"), status, text)
        self.assertEqual(value.get("packet_kind"), kind, text)
        self.assertIsInstance(value.get("build_id"), str, text)
        self.assertIsInstance(value.get("frames"), list, text)
        self.assertIsInstance(value.get("data"), dict, text)
        coverage = value.get("coverage")
        self.assertIsInstance(coverage, dict, text)
        self.assertIn("window", coverage)
        self.assertIsInstance(coverage.get("dropped"), int)
        self.assertIsInstance(coverage.get("missing"), list)
        return value

    def missing(self, report):
        return [item.get("reason") for item in report["coverage"]["missing"]]

    def need_probe(self):
        if self.probe is None or not self.probe.is_file():
            self.skipTest("C-ABI probe unavailable; set --backend-rsp or KEEL_BACKEND_RSP")

    def need_dwarf(self):
        if not self.dwarfdump:
            self.skipTest("llvm-dwarfdump is unavailable")

    def kir(self, workspace, package):
        return NESTED_KIR.format(workspace=workspace, package=package)

    def link(self, text, label="link", *, probe_mode="link-symbols", env=None):
        self.need_probe()
        kir = self.work / f"{label}.kir"
        kir.write_text(text, encoding="utf-8")
        exe = self.work / (label + EXE_SUFFIX)
        obj = self.work / f"{label}.o"
        result = subprocess.run(
            [str(self.probe), probe_mode, str(kir), str(exe), str(obj)],
            capture_output=True, text=True, timeout=300, env=env or os.environ.copy(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return exe, obj

    def test_v1_legacy_packet(self):
        # test_debug_decode.cpp:62-83; parse_report:40-52.
        packet = self.work / "legacy.kcp"
        packet.write_bytes(v1_packet())
        text = self.decode(packet, self.work)
        value = self.report(text, "partial", "crash_v1")
        self.assertEqual(text, self.decode(packet, self.work))
        self.assertEqual(value["build_id"], "")
        self.assertEqual(len(value["frames"]), 1, text)
        self.assertEqual(value["frames"][0]["pc"], 0x1234)
        self.assertEqual(value["frames"][0]["inline_chain"], [])
        self.assertEqual(self.missing(value), ["build_id_missing"])

    def test_invalid_packets_and_null_abi(self):
        # test_debug_decode.cpp:85-108. Invalid packets are deterministic and
        # preserve their specific reason/kind; null is a separate C ABI check.
        valid = v2_packet()
        corrupt = bytearray(valid)
        corrupt[112] ^= 1
        cases = (
            ("bad_crc32", "crash_v2", bytes(corrupt)),
            ("truncated_packet", "crash_v2", valid[:-1]),
            ("unknown_magic", "unknown", b"\0" + valid[1:]),
        )
        for reason, kind, wire in cases:
            path = self.work / f"{reason}.kcp"
            path.write_bytes(wire)
            text = self.decode(path, self.work)
            value = self.report(text, "unavailable", kind)
            self.assertEqual(value.get("reason"), reason, text)
            self.need_probe()
            self.assertEqual(text, self.probe_call("decode", path, self.work).strip())
            self.assertEqual(text, self.decode(path, self.work))
        self.need_probe()
        text = self.probe_call("null").strip()
        self.report(text, "unavailable", "unknown")
        self.assertEqual(json.loads(text)["reason"], "packet_unreadable")
        self.assertEqual(self.missing(json.loads(text)), ["packet_unreadable"])

    def probe_call(self, mode, *args, env=None, timeout=180):
        result = subprocess.run(
            [str(self.probe), mode, *map(str, args)], capture_output=True, text=True,
            timeout=timeout, env=env or os.environ.copy(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    @RELEASE_SIDECAR_REQUIRED
    def test_release_metadata(self):
        # test_debug_decode.cpp:184-217 plus main:409-417 object parity.
        first, first_obj = self.link(
            self.kir("/keel-ws/app/src/main.keel", "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel"),
            "metadata-a",
        )
        second, second_obj = self.link(
            self.kir("/keel-ws/app/src/main.keel", "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel"),
            "metadata-b",
        )
        self.assertEqual(first_obj.read_bytes(), second_obj.read_bytes())
        debug = self.debug_file(first)
        text = self.dwarfdump_debug(debug)
        self.assertIn('DW_AT_comp_dir\t("/keel-ws/app/src")', text)
        self.assertIn('DW_AT_call_file\t("/keel-ws/app/src/main.keel")', text)
        self.assertIn('DW_AT_call_file\t("/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel")', text)
        self.assertIn("DW_TAG_inlined_subroutine", text)
        self.assertNotIn("DW_TAG_variable", text)
        self.assertNotIn("DW_TAG_formal_parameter", text)
        metadata = "\n".join(line for line in text.splitlines() if "DW_AT" in line)
        self.assertNotIn("../", metadata)
        self.assertNotIn(str(self.work), metadata)

    def debug_file(self, executable):
        if sys.platform == "darwin":
            return executable.with_name(executable.name + ".dSYM") / "Contents" / "Resources" / "DWARF" / executable.name
        return executable.with_name(executable.name + ".debug")

    def dwarfdump_debug(self, path):
        self.need_dwarf()
        result = subprocess.run(
            [self.dwarfdump, "--debug-info", str(path)], capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    @RELEASE_SIDECAR_REQUIRED
    def test_release_sidecar(self):
        # test_debug_decode.cpp:252-273.
        self.need_dwarf()
        if sys.platform == "darwin":
            tool, option, label = self.dwarfdump, "--uuid", "UUID:"
        else:
            tool = find_llvm_tool("llvm-readelf") or shutil.which("readelf")
            if not tool:
                self.skipTest("llvm-readelf or readelf is required to verify ELF build IDs")
            option, label = "--notes", "Build ID:"
        exe, _ = self.link(self.kir("/keel-ws/app/src/main.keel", "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel"), "sidecar")
        debug = self.debug_file(exe)
        self.assertTrue(debug.is_file(), debug)
        ids = []
        for image in (exe, debug):
            result = subprocess.run([tool, option, str(image)], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            matches = [line.strip().removeprefix(label).split()
                       for line in result.stdout.splitlines() if line.lstrip().startswith(label)]
            self.assertEqual(len(matches), 1, result.stdout)
            self.assertTrue(matches[0], result.stdout)
            ids.append(matches[0][0])
        self.assertEqual(ids[0], ids[1])
        self.assertNotIn("DW_TAG", self.dwarfdump_debug(exe))
        self.assertIn("DW_TAG", self.dwarfdump_debug(debug))

    @RELEASE_SIDECAR_REQUIRED
    def test_external_source_paths(self):
        # test_debug_decode.cpp:156-181. path_virtualizer itself is blocker 1.
        first, first_obj = self.link(self.kir("../dep-a/src/../util.keel", "../dep-b/util.keel"), "external-a")
        text = self.dwarfdump_debug(self.debug_file(first))
        self.assertIn('DW_AT_name\t("util.keel")', text)
        self.assertIn('DW_AT_comp_dir\t("/keel-ext/', text)
        metadata = "\n".join(line for line in text.splitlines() if "DW_AT" in line)
        self.assertNotIn("../", metadata)
        self.assertNotIn(str(self.work), metadata)
        second, second_obj = self.link(self.kir("../dep-a/util.keel", "../dep-b/util.keel"), "external-b")
        self.assertEqual(first_obj.read_bytes(), second_obj.read_bytes())

    @RELEASE_SIDECAR_REQUIRED
    def test_symbolization(self):
        # test_debug_decode.cpp:275-372.
        exe, _ = self.link(self.kir("/keel-ws/app/src/main.keel", "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel"), "symbols")
        packet = self.work / "controlled-trap.kcp"
        env = {**os.environ, "KEEL_CRASH_OUT": str(packet)}
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=180, env=env)
        self.assertEqual(run.returncode, 101, run.stdout + run.stderr)
        self.assertTrue(packet.is_file())
        fatal = packet.read_bytes()
        self.assertEqual(len(fatal), FATAL_WIRE_SIZE)
        self.assertEqual(struct.unpack_from("<I", fatal, 0)[0], FATAL_MAGIC)
        frame_count = struct.unpack_from("<I", fatal, V2_FRAME_COUNT)[0]
        # The explicit trap PC comes first. The frame walk may append callers.
        self.assertIn(frame_count, range(1, V2_MAX_FRAMES + 1))
        summary = struct.unpack_from("<IIIIQQ", fatal, FATAL_SUMMARY)
        self.assertEqual(summary[0], TRAP_KIND_DIV_BY_ZERO)
        self.assertEqual(summary[2], 0)
        trap_text = self.decode(packet, self.work)
        trap = self.report(trap_text, None, "fatal_trap_v1")
        missing_frames = trap["coverage"]["missing"]
        self.assertEqual(trap["status"], "partial" if missing_frames else "ok", trap_text)
        for gap in missing_frames:
            self.assertIn(gap.get("frame_index"), range(1, frame_count), trap_text)
        self.assertEqual(trap["trap_summary"]["trap_kind"], TRAP_KIND_DIV_BY_ZERO)
        self.assertEqual(trap["trap_summary"]["cleanup_depth"], 0)
        self.assertEqual(trap["trap_summary"]["message"], "division by zero")

        captured = fatal_as_v2(fatal)
        # Match the native test: locate the captured main image on the original
        # packet, then narrow the v2 packet to its first frame. Some builds emit
        # an empty image table for this fixture; then build_id_mismatch is a
        # blocker and the observable reason is image_unavailable.
        original_image_count = struct.unpack_from("<I", captured, V2_IMAGE_COUNT)[0]
        image_id = struct.unpack_from("<I", captured, V2_FRAMES + 16)[0] if original_image_count else 0
        image = image_with_id(captured, image_id) if image_id else None
        build_id_bytes = (
            captured[image + V2_IMAGE_BUILD_ID:image + V2_IMAGE_BUILD_ID + 64].rstrip(b"\0")
            if image is not None else b""
        )
        captured = fatal_as_v2(fatal, 1)  # fatal, not the already-converted v2 slice
        captured_path = self.work / "captured-pc.kcp"
        captured_path.write_bytes(captured)
        good = self.decode(captured_path, self.work)
        value = self.report(good, "ok", "crash_v2")
        self.assertEqual(len(value["frames"]), 1, good)
        chain = value["frames"][0]["inline_chain"]
        self.assertGreaterEqual(len(chain), 2)
        self.assertEqual(chain[0]["function"], "leaf")
        self.assertEqual(chain[0]["line"], 11)
        self.assertEqual(chain[0]["file"], "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel")
        self.assertEqual(chain[1]["function"], "middle")
        self.assertEqual(chain[1]["line"], 21)
        self.assertTrue(trap["frames"])
        self.assertEqual(len(trap["frames"]), frame_count)
        self.assertEqual(trap["frames"][0], value["frames"][0])

        self.assertEqual(self.decode(captured_path, self.debug_file(exe)), good)
        if sys.platform == "darwin":
            store = exe.with_name(exe.name + ".dSYM")
        else:
            store = self.work / "elf-symbols"
            build_id = build_id_bytes.decode("ascii")
            symbol_file = store / ".build-id" / build_id[:2] / (build_id[2:] + ".debug")
            symbol_file.parent.mkdir(parents=True)
            shutil.copyfile(self.debug_file(exe), symbol_file)
        self.assertEqual(self.decode(captured_path, store), good)
        self.assertEqual(self.decode(captured_path, str(store) + "/"), good)
        self.assertEqual(self.decode(captured_path, str(store) + "///"), good)

        missing = self.work / "missing-symbols"
        text = self.decode(captured_path, missing)
        partial = self.report(text, "partial", "crash_v2")
        self.assertEqual(self.missing(partial), ["symbol_file_missing"])
        self.assertEqual(len(partial["frames"]), 1)
        self.assertEqual(partial["frames"][0]["inline_chain"], [])
        self.assertEqual(text, self.decode(captured_path, missing))

        if image is None or not build_id_bytes:
            text = self.decode(captured_path, self.work)
            partial = self.report(text, "partial", "crash_v2")
            self.assertEqual(self.missing(partial), ["image_unavailable"])
            self.assertEqual(len(partial["frames"]), 1)
            self.assertEqual(partial["frames"][0]["inline_chain"], [])
            return
        build_id = bytearray(captured[image + V2_IMAGE_BUILD_ID:image + V2_IMAGE_BUILD_ID + 64])
        build_id[0] = ord("b") if build_id[0] == ord("a") else ord("a")
        mismatched = bytearray(captured)
        mismatched[image + V2_IMAGE_BUILD_ID:image + V2_IMAGE_BUILD_ID + 64] = build_id
        mismatch_path = self.work / "mismatch.kcp"
        mismatch_path.write_bytes(crc(bytes(mismatched), V2_CRC))
        text = self.decode(mismatch_path, self.work)
        partial = self.report(text, "partial", "crash_v2")
        self.assertEqual(self.missing(partial), ["build_id_mismatch"])
        self.assertEqual(len(partial["frames"]), 1)
        self.assertEqual(partial["frames"][0]["inline_chain"], [])
        self.assertEqual(text, self.decode(mismatch_path, self.work))

    @RELEASE_SIDECAR_REQUIRED
    def test_release_c_bridge(self):
        # test_debug_decode.cpp:374-381 (C ABI at -O2).
        self.need_probe()
        kir = self.kir("/keel-ws/app/src/main.keel", "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel")
        path = self.work / "c-bridge.kir"
        path.write_text(kir, encoding="utf-8")
        exe = self.work / "from-c"
        obj = self.work / "from-c.o"
        result = subprocess.run(
            [str(self.probe), "link-symbols-o2", str(path), str(exe), str(obj)],
            capture_output=True, text=True, timeout=300, env=os.environ.copy(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.debug_file(exe).is_file())

    def test_release_capture_selection(self):
        # test_debug_decode.cpp:383-405; env is child-only.
        self.need_probe()
        kir = self.kir("/keel-ws/app/src/main.keel", "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel")
        packet = self.work / "capture-selection.kcp"
        clean = {k: v for k, v in os.environ.items() if k != "KEEL_CRASH_OUT"}
        compact_exe, _ = self.link(kir, "compact", probe_mode="link-compact", env=clean)
        self.assertFalse(self.debug_file(compact_exe).exists())
        capture_exe, _ = self.link(kir, "capture", probe_mode="link-compact",
                                   env={**clean, "KEEL_CRASH_OUT": str(packet)})
        self.assertFalse(self.debug_file(capture_exe).exists())
        compact = subprocess.run(
            [str(compact_exe)], capture_output=True, text=True, timeout=120,
            env={**clean, "KEEL_CRASH_OUT": str(packet)},
        )
        self.assertEqual(compact.returncode, 101, compact.stdout + compact.stderr)
        self.assertFalse(packet.exists(), "compact runtime unexpectedly captured")
        capture = subprocess.run(
            [str(capture_exe)], capture_output=True, text=True, timeout=120,
            env={**clean, "KEEL_CRASH_OUT": str(packet)},
        )
        self.assertEqual(capture.returncode, 101, capture.stdout + capture.stderr)
        self.assertEqual(packet.stat().st_size, FATAL_WIRE_SIZE)

    def test_inspect_ir_nounwind(self):
        # test_debug_decode.cpp:209-211, with emissionKind/landingpad as blocker 2.
        self.need_probe()
        path = self.work / "inspect.kir"
        path.write_text(self.kir("/keel-ws/app/src/main.keel", "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel"), encoding="utf-8")
        result = subprocess.run(
            [str(self.probe), "inspect", str(path)], capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(result.stdout)
        defines = [line for line in result.stdout.splitlines() if line.startswith("define ")]
        self.assertTrue(defines, result.stdout)
        self.assertGreaterEqual(result.stdout.count("; Function Attrs: nounwind"), len(defines))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", nargs="?")
    parser.add_argument("--backend-rsp")
    args, rest = parser.parse_known_args()
    DebugDecodeMigrationTests.compiler = args.compiler
    DebugDecodeMigrationTests.backend_rsp = args.backend_rsp
    unittest.main(argv=[sys.argv[0], *rest], verbosity=2)
