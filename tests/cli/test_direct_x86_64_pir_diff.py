"""Differential tests for the in-memory KIR 2 → PIR → direct x86_64 path."""

import os
from pathlib import Path
import platform
import re
import shutil
import struct
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
LINUX = "x86_64-unknown-linux-gnu"
MACOS = "x86_64-apple-darwin"

# The fixture deliberately uses KIR 2 so the exact same input, including source
# spans and an explicit scalar switch, reaches both emitters.
KIR = '''KIR 2
STRUCT Triple a:i64 b:i64 c:i64
STRUCT ThreeBytes a:u8 b:u8 c:u8
STRUCT FloatField x:f32
TRAIT Scorer [ score(i64)->i64 ]
STRUCT BonusScorer bonus:i64
; @file 0 "main.kova"
; @file 1 "math.kova"
; @loc 1 5 1 pub
FN branch i64 x:i64
; @loc 1 6 5
IF (bin < (var x) (int 0))
; @loc 1 7 9
RET (bin - (int 0) (var x))
ELSE
; @loc 1 9 9
RET (bin * (var x) (int 2))
ENDIF
ENDFN
; @loc 1 12 1 pub
FN select i64 x:i64
; @loc 1 13 5
MATCH (var x)
ARM int:-1
RET (int 11)
ARM int:7
RET (int 13)
DEFAULT
RET (int 17)
ENDMATCH
ENDFN
; @loc 1 22 1 pub
FN combine i64 a:i64 b:i64 c:i64 d:i64 e:i64 f:i64 g:i64 h:i64
; @loc 1 23 5
RET (bin + (bin + (bin + (var a) (var b)) (bin + (var c) (var d))) (bin + (bin + (var e) (var f)) (bin + (var g) (var h))))
ENDFN
; @loc 1 26 1 pub
FN pack struct:Triple a:i64 b:i64 c:i64
RET (struct Triple a=(var a) b=(var b) c=(var c))
ENDFN
FN small_then_int i64 a:struct:ThreeBytes value:i64
RET (bin + (cast i64 (field (var a) c 2)) (var value))
ENDFN
FN int_then_float i64 guard:i64 value:struct:FloatField
RET (bin + (var guard) (cast i64 (field (var value) x 0)))
ENDFN
FN saturating_sub_u8 u8 a:u8 b:u8
RET (intop saturating_sub (var a) (var b))
ENDFN
FN scalar_char char code:u32
RET (cast char (var code))
ENDFN
FN negated_f64_bits u64 value:f64
RET (bitcast u64 (un - (var value)))
ENDFN
FN to_u64 u64 value:f64
RET (cast u64 (var value))
ENDFN
FN to_i8 i8 value:f32
RET (cast i8 (var value))
ENDFN
; @loc 0 5 1 pub
FN message str
; @loc 0 6 5
RET (str "abcdefghijklmnopqrstuvwx")
ENDFN
; @loc 0 9 1 pub
FN relay str value:str
RET (var value)
ENDFN
; @loc 0 12 1 pub
FN $impl.Scorer.BonusScorer.score i64 self:struct:BonusScorer x:i64
RET (bin + (field (var self) bonus 0) (var x))
ENDFN
VTABLE $vtable.Scorer.BonusScorer Scorer BonusScorer [ $impl.Scorer.BonusScorer.score ]
; @loc 0 16 1 pub
FN score i64 s:dyn:Scorer x:i64
RET (dyn_call Scorer 0 i64 (var s) (var x))
ENDFN
; @loc 0 19 1 pub
FN twice i64 x:i64
RET (bin + (var x) (var x))
ENDFN
; @loc 0 22 1 pub
FN entry i64 x:i64
; @loc 0 23 5
LET p struct:Triple (call pack (int 2) (int 3) (int 5))
; @loc 0 24 5
LET f (fnptr:((i64)):(i64)) (FN_ADDR (fnptr:((i64)):(i64)) twice)
; @loc 0 25 5
LET c (closure:((i64)):(i64)) (CLOSURE (closure:((i64)):(i64)) twice)
; @loc 0 26 5
LET s dyn:Scorer (make_dyn Scorer BonusScorer (struct BonusScorer bonus=(int 10)))
; @loc 0 27 5
LET text str (call relay (call message))
; @loc 0 28 5
LET a i64 (INVOKE (var f) (call branch (var x)))
LET b i64 (INVOKE (var c) (call select (var x)))
LET d i64 (call score (var s) (int 5))
; @loc 0 31 5
RET (call combine (var a) (var b) (var d) (field (var p) a 0) (field (var p) b 1) (field (var p) c 2) (int 7) (int 8))
ENDFN
'''

DRIVER = """package direct_pir_diff

import stage1.direct_x86_64.dir_lower.{direct_x86_64_object_for_target, direct_x86_64_object_from_pir}
import stage1.llvm_kir_parse.{lkp_free_module, lkp_parse_kir}
import stage1.pir.kpir_codec.{kpir_decode, kpir_encode}
import stage1.pir.lkp_to_pir.{PirVerification, lkp_pir_verify, lkp_to_pir, lkp_to_pir_lowered}
import stage1.pir.pir_model.{PIR_NONE, PirError}
import stage1.storage.bytes.{domain_byte_string}
import stage1.storage.map.{DomainSet}
import std.bytes.bytesize.{ByteSize}
import std.fs.{OsFs}
import std.io.{eprintln}
import std.process.{env_get}

@io
fn main() -> i64 {
    let fs = OsFs.open(env_get("KOVA_PIR_DIFF_DIR") ?? "") catch { return 2 }
    defer fs.destroy()
    let kir = fs.read_to_string("slice.kir", ByteSize.b(32768)) catch { return 3 }
    let action = env_get("KOVA_PIR_DIFF_ACTION") ?? ""
    let target = env_get("KOVA_PIR_DIFF_TARGET") ?? ""
    if action == "kpir" || action == "roundtrip" || action == "abi-mismatch" ||
        action == "mutate-encode" || action == "mutate-direct" {
        let parsed = lkp_parse_kir(kir) catch message {
            eprintln(message)
            return 4
        }
        defer lkp_free_module(parsed)
        let pir = lkp_to_pir(parsed, "main.kova") catch { return 5 }
        defer pir.destroy()
        if action == "mutate-encode" || action == "mutate-direct" {
            let pools = pir.pools()
            assert(!pir.is_publishable())
            let views = DomainSet[String].create()
            defer views.drop()
            let verified = lkp_pir_verify(parsed, pir, views, None) catch { return 21 }
            match verified { PirVerification.Published => {}, _ => { return 22 }, }
            assert(pir.is_publishable())
            // The alias predates verification. Removing an optional source
            // span keeps the instruction structurally valid and its body hash.
            let mut insts = pools.insts
            let mut at = 0
            while at < insts.len() && insts.index_get(at).span_id == PIR_NONE { at += 1 }
            if at == insts.len() { return 23 }
            let mut row = insts.index_get(at)
            row.span_id = PIR_NONE
            insts.index_set(at, row)
            if action == "mutate-encode" {
                let bytes = kpir_encode(pir) catch error {
                    return match error { PirError.UnverifiedModule => 0, _ => 24 }
                }
                bytes.drop()
                return 25
            }
            let object = direct_x86_64_object_from_pir(parsed, pir, "main.kova", target) catch message {
                if message == "direct_x86_64 requires verified PIR" { return 0 }
                eprintln(message)
                return 26
            }
            object.drop()
            return 27
        }
        if action == "abi-mismatch" {
            let abi_kir = fs.read_to_string("abi.kir", ByteSize.b(32768)) catch { return 15 }
            let abi = lkp_parse_kir(abi_kir) catch message {
                eprintln(message)
                return 16
            }
            defer lkp_free_module(abi)
            let object = direct_x86_64_object_from_pir(abi, pir, "main.kova", target) catch message {
                eprintln(message)
                return 0
            }
            object.drop()
            return 17
        }
        let bytes = kpir_encode(pir) catch { return 6 }
        defer bytes.drop()
        if action == "roundtrip" {
            let decoded = kpir_decode(bytes) catch { return 12 }
            defer decoded.destroy()
            let lowered = lkp_to_pir_lowered(parsed, "main.kova") catch { return 14 }
            defer lowered.destroy()
            if kpir_encode(lowered).is_ok() { return 18 }
            if decoded.is_publishable() || kpir_encode(decoded).is_ok() { return 19 }
            let object = direct_x86_64_object_from_pir(parsed, decoded, "main.kova", target) catch message {
                if message == "direct_x86_64 requires verified PIR" { return 0 }
                eprintln(message)
                return 13
            }
            object.drop()
            return 20
        } else {
            let mut file_bytes = domain_byte_string(bytes).to_bytes() catch { return 7 }
            defer file_bytes.drop()
            fs.write_bytes_atomic("slice.kpir", mut file_bytes) catch { return 7 }
        }
    } else {
        let obj = direct_x86_64_object_for_target(kir, "main.kova", target) catch message {
            eprintln(message)
            return 10
        }
        defer obj.drop()
        let mut file_obj = domain_byte_string(obj).to_bytes() catch { return 11 }
        defer file_obj.drop()
        fs.write_bytes_atomic("direct.o", mut file_obj) catch { return 11 }
    }
    return 0
}
"""

LLVM_DRIVER = """package direct_pir_llvm_reference

import stage1.llvm_ir_lower.{LilLowerOptions, LilTarget, lil_lower_module_to_ll}
import stage1.target_abi.{lil_c_native_data_layout}
import std.bytes.bytesize.{ByteSize}
import std.fs.{OsFs}
import std.io.{eprintln}
import std.process.{env_get}

@io
fn main() -> i64 {
    let fs = OsFs.open(env_get("KOVA_PIR_DIFF_DIR") ?? "") catch { return 2 }
    defer fs.destroy()
    let kir = fs.read_to_string("slice.kir", ByteSize.b(32768)) catch { return 3 }
    let target = env_get("KOVA_PIR_DIFF_TARGET") ?? ""
    let layout = if target == "x86_64-apple-darwin" {
        "e-m:o-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128"
    } else { lil_c_native_data_layout(target) }
    let options = LilLowerOptions {
        target: LilTarget { kind: 1, triple: target, data_layout: layout },
        entry: false, line_tables: true, optimized: false, split_dwarf_name: "",
    }
    let lowered = lil_lower_module_to_ll(kir, options)
    if lowered.diagnostic != "" {
        eprintln(lowered.diagnostic)
        return 8
    }
    fs.write_atomic("reference.ll", lowered.ll) catch { return 9 }
    return 0
}
"""

PUBLIC_FUNCTIONS = ("branch", "select", "combine", "pack", "message", "relay", "score", "twice", "entry")
NATIVE_DRIVER = """
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

struct string_value { const char *data; uint64_t owner; uint32_t length, flags; };
_Static_assert(sizeof(struct string_value) == 24, "Kova String ABI");
struct string_value keel_fn_message(void);
int64_t keel_fn_entry(int64_t);
struct three_bytes { uint8_t a, b, c; };
struct float_field { float x; };
int64_t keel_fn_small_then_int(struct three_bytes, int64_t);
int64_t keel_fn_int_then_float(int64_t, struct float_field);
uint8_t keel_fn_saturating_sub_u8(uint8_t, uint8_t);
uint32_t keel_fn_scalar_char(uint32_t);
uint64_t keel_fn_negated_f64_bits(double);
uint64_t keel_fn_to_u64(double);
int8_t keel_fn_to_i8(float);
static int expect_trap;

// These are the only runtime hooks used by the fixture.
void *keel_arena_alloc(void *manager, int64_t size) {
    (void)manager;
    void *result = malloc((size_t)size);
    if (!result) abort();
    return result;
}
void keel_trap_with_kind(int kind, const char *message) {
    if (expect_trap) exit(77);
    fprintf(stderr, "unexpected trap %d: %s\\n", kind, message);
    abort();
}
int main(int argc, char **argv) {
    if (argc > 1) {
        if (strcmp(argv[1], "sysv-aggregates") == 0) {
            if (keel_fn_small_then_int((struct three_bytes){1, 2, 3}, 39) != 42) return 2;
            if (keel_fn_int_then_float(39, (struct float_field){3.0f}) != 42) return 3;
            return 0;
        }
        expect_trap = 1;
        if (strcmp(argv[1], "surrogate") == 0) keel_fn_scalar_char(0xD800);
        if (strcmp(argv[1], "unsigned-overflow") == 0) keel_fn_to_u64(0x1p64);
        if (strcmp(argv[1], "signed-overflow") == 0) keel_fn_to_i8(-129.0f);
        return 1;
    }
    const struct string_value string = keel_fn_message();
    if (string.length != 24 || memcmp(string.data, "abcdefghijklmnopqrstuvwx", 24)) return 1;
    if (keel_fn_saturating_sub_u8(0, 1) != 0) return 4;
    if (keel_fn_scalar_char(0xD7FF) != 0xD7FF || keel_fn_scalar_char(0xE000) != 0xE000) return 5;
    if (keel_fn_negated_f64_bits(0.0) != UINT64_C(0x8000000000000000)) return 6;
    if (keel_fn_to_u64(0x1.8p63) != UINT64_C(0xC000000000000000) ||
        keel_fn_to_u64(-0.5) != 0 || keel_fn_to_i8(-128.75f) != -128) return 7;
    printf("%lld %lld %lld\\n", (long long)keel_fn_entry(-1),
           (long long)keel_fn_entry(7), (long long)keel_fn_entry(3));
    return 0;
}
"""


def tool(name):
    candidates = []
    if configured := os.environ.get("KOVA_TEST_LLVM_BIN"):
        candidates.append(Path(configured) / name)
    if sdk := os.environ.get("LLVM_ROOT"):
        candidates.append(Path(sdk) / "bin" / name)
    candidates.extend(Path(root) / name for root in (
        "/opt/homebrew/opt/llvm@23/bin", "/opt/homebrew/opt/llvm/bin", "/usr/lib/llvm-23/bin",
    ))
    for candidate in candidates:
        executable = candidate.with_suffix(".exe") if os.name == "nt" else candidate
        if executable.is_file():
            return str(executable)
    return shutil.which(f"{name}-23") or shutil.which(name)


class CompilerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="kova-pir-diff-")
        cls.addClassCleanup(tmp.cleanup)
        cls.directory = Path(tmp.name).resolve()
        suffix = ".exe" if os.name == "nt" else ""
        default = ROOT / "build" / f"kova{suffix}"
        cls.compiler = Path(os.environ.get("KOVA_BIN", default)).resolve(strict=True)
        cls.env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KOVA_PIR_DIFF_DIR=str(cls.directory))

    @classmethod
    def command(cls, *args, env=None, read=False, status=0):
        log = cls.directory / "command.log"
        with log.open("wb") as output:
            result = subprocess.run(
                args, cwd=cls.directory, env=cls.env if env is None else env,
                stdout=output, stderr=subprocess.STDOUT, timeout=240, check=False,
            )
        if result.returncode != status:
            tail = "\n".join(log.read_text(errors="replace").splitlines()[-80:])
            raise AssertionError(f"{args} exited {result.returncode}\n{tail}")
        return log.read_text(errors="replace") if read else ""


class DirectPirDifferential(CompilerTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tools = {name: tool(name) for name in ("llvm-objdump", "llvm-dwarfdump", "clang")}
        if missing := [name for name, executable in tools.items() if not executable]:
            raise AssertionError("Missing LLVM tools for the differential test: " + ", ".join(missing))
        cls.objdump = tools["llvm-objdump"]
        cls.dwarfdump = tools["llvm-dwarfdump"]
        cls.clang = tools["clang"]
        source = cls.directory / "driver.kova"
        source.write_text(DRIVER)
        cls.binary = cls.directory / ("driver.exe" if os.name == "nt" else "driver")
        (cls.directory / "slice.kir").write_text(KIR)
        cls.command(cls.compiler, "build", source, "-o", cls.binary)

    def test_raw_aggregate_equality_rejects_string_fields(self):
        source = self.directory / "slice.kir"
        self.addCleanup(source.write_text, KIR)
        source.write_text('''KIR 2
STRUCT Label text:str
FN labels_equal bool left:struct:Label right:struct:Label
RET (bin == (var left) (var right))
ENDFN
''')
        for route in ("lkp", "pir"):
            with self.subTest(route=route):
                diagnostic = self.command(self.binary, env=dict(
                    self.env, KOVA_PIR_DIFF_ACTION="direct", KOVA_PIR_DIFF_TARGET=LINUX,
                    KEEL_DIRECT_X86_64_IR=route,
                ), status=10, read=True)
                self.assertIn("direct_x86_64 aggregate equality", diagnostic)

    def direct(self, route, target=LINUX):
        trace = self.command(self.binary, env=dict(
            self.env, KOVA_PIR_DIFF_ACTION="direct", KOVA_PIR_DIFF_TARGET=target,
            KEEL_DIRECT_X86_64_IR=route, KEEL_DIRECT_X86_64_IR_TIMINGS="1",
        ), read=True)
        actual = self.directory / f"{route}-{target}.o"
        (self.directory / "direct.o").replace(actual)
        self.assertNotIn("fallback=", trace)
        durations = self.route_timings(trace, route)
        for name in ("bridge_ns", "ingest_ns"):
            self.assertEqual(durations[name] > 0, route != "lkp", name)
        return actual

    def route_timings(self, trace, route):
        timing, = re.findall(r"^\[direct-x86_64\] route=(\S+) (.*)$", trace, re.MULTILINE)
        self.assertEqual(timing[0], route)
        durations = {name: int(value) for name, value in re.findall(r"(\w+)=(\d+)", timing[1])}
        self.assertGreater(durations["parse_ns"], 0)
        self.assertGreater(durations["emit_ns"], 0)
        total = durations.pop("total_ns")
        self.assertLessEqual(sum(durations.values()), total)
        return durations

    def llvm_object(self, target):
        # Compile the reference separately to limit peak compiler memory.
        reference_dir = self.directory / "llvm-reference"
        reference = reference_dir / self.binary.name
        if not reference.is_file():
            reference_dir.mkdir(exist_ok=True)
            source = reference_dir / "driver.kova"
            source.write_text(LLVM_DRIVER)
            self.command(self.compiler, "build", source, "-o", reference)
        self.command(reference, env=dict(self.env, KOVA_PIR_DIFF_TARGET=target))
        obj = self.directory / f"llvm-{target}.o"
        # Match the direct writer's DWARF surface (.debug_info and .debug_line).
        self.command(self.clang, f"--target={target}", "-x", "ir", "-c", "-O0",
                     "-mllvm", "-accel-tables=Disable", self.directory / "reference.ll", "-o", obj)
        return obj

    def check_object(self, obj, target, *, subprograms=False):
        disassembly = self.command(self.objdump, "-dr", "--syms", obj, read=True)
        header = obj.read_bytes()[:20]
        if target == LINUX:
            self.assertEqual(header[:6], b"\x7fELF\x02\x01")
            self.assertEqual(struct.unpack_from("<HH", header, 16), (1, 62))
        else:
            self.assertEqual(struct.unpack_from("<4I", header), (0xFEEDFACF, 0x01000007, 3, 1))
        found = set(re.findall(r"\b_?keel_fn_(\w+)\b", disassembly))
        self.assertLessEqual(set(PUBLIC_FUNCTIONS), found)
        self.assertIn(b"abcdefghijklmnopqrstuvwx", obj.read_bytes())
        self.assertRegex(disassembly, r"\bcallq?\s+\*")
        self.assertRegex(disassembly, r"\bj(?:e|ne|l|ge)\b")
        self.assertRegex(disassembly, r"\bimul[qwl]?\b")
        self.command(self.dwarfdump, "--verify", obj)
        info = self.command(self.dwarfdump, "--debug-info", obj, read=True)
        lines = self.command(self.dwarfdump, "--debug-line", obj, read=True)
        for output in (info, lines):
            self.assertRegex(output, r"version\s*[:=]\s*(?:0x0*5|5)\b")
        for name in ("main.kova", "math.kova"):
            self.assertIn(name, lines)
        self.assertIn("DW_TAG_compile_unit", info)
        if subprograms:
            self.assertIn("DW_TAG_subprogram", info)

    def test_elf_matches_legacy_and_kpir_preserves_publication_boundary(self):
        legacy = self.direct("lkp")
        pir = self.direct("pir")
        self.command(self.binary, env=dict(
            self.env, KOVA_PIR_DIFF_ACTION="roundtrip", KOVA_PIR_DIFF_TARGET=LINUX,
        ))
        self.assertEqual(pir.read_bytes(), legacy.read_bytes())
        self.check_object(pir, LINUX, subprograms=True)

    def test_sysv_saves_register_arguments_before_copying_aggregates(self):
        obj = self.direct("pir")
        small = self.command(
            self.objdump, "--disassemble-symbols=keel_fn_small_then_int", obj, read=True,
        )
        spill = re.search(r"\bmovq\s+%rsi,\s*-\w+\(%rbp\)", small)
        copy = re.search(r"\brep\s+movsb\b", small)
        self.assertIsNotNone(spill, small)
        self.assertIsNotNone(copy, small)
        self.assertLess(spill.start(), copy.start())
        sse = self.command(
            self.objdump, "--disassemble-symbols=keel_fn_int_then_float", obj, read=True,
        )
        self.assertRegex(sse, r"\bmovss\s+%xmm0,\s*-\w+\(%rbp\)")

    def test_numeric_parity_x86_instructions(self):
        obj = self.direct("pir")
        for name, expected in (
            ("saturating_sub_u8", r"\bje\s+[^\n]+\n[^\n]*\bxorl\s+%eax,\s*%eax"),
            ("scalar_char", r"\$(?:0xd800|55296)\b"),
            ("negated_f64_bits", r"\bxorps\b"),
            ("to_u64", r"\bsubsd\b"),
            ("to_i8", r"\bjae?\b"),
        ):
            with self.subTest(name=name):
                code = self.command(self.objdump, f"--disassemble-symbols=keel_fn_{name}", obj, read=True)
                self.assertRegex(code, expected)

    def test_mutation_through_prepublication_alias_rejects_both_consumers(self):
        for action in ("mutate-encode", "mutate-direct"):
            with self.subTest(action=action):
                self.command(self.binary, env=dict(
                    self.env, KOVA_PIR_DIFF_ACTION=action, KOVA_PIR_DIFF_TARGET=LINUX,
                ))

    def test_embedded_nul_literal_matches_legacy_bytes_and_length(self):
        source = self.directory / "slice.kir"
        source.write_text(KIR.replace("abcdefghijklmnopqrstuvwx", r"before\0middle\0after"))
        self.addCleanup(source.write_text, KIR)
        legacy = self.direct("lkp").read_bytes()
        pir = self.direct("pir").read_bytes()
        self.assertEqual(pir, legacy)
        literal = b"before\0middle\0after"
        self.assertIn(literal + b"\0", pir)
        # movabs into rax of the String ABI's flags and byte length.
        self.assertIn(b"\x48\xb8" + struct.pack("<II", len(literal), 0x40000000), pir)

    def test_shared_pointer_struct_diamond_has_bounded_identities(self):
        source = self.directory / "slice.kir"
        env = dict(self.env, KOVA_PIR_DIFF_ACTION="kpir")
        kpir = self.directory / "slice.kpir"
        self.command(self.binary, env=env)
        baseline_size = kpir.stat().st_size
        declarations = ["STRUCT Diamond0 value:i64"]
        for i in range(1, 33):
            pointer = f"ptr:struct:Diamond{i - 1}"
            declarations.append(f"STRUCT Diamond{i} left:{pointer} right:{pointer}")
        source.write_text(KIR.replace("KIR 2\n", "KIR 2\n" + "\n".join(declarations) + "\n", 1))
        self.addCleanup(source.write_text, KIR)
        self.command(self.binary, env=env)
        self.assertLess(kpir.stat().st_size - baseline_size, 8192)
        self.assertEqual(self.direct("pir").read_bytes(), self.direct("lkp").read_bytes())

    def test_public_emitter_rejects_mismatched_abi_identities(self):
        reversed_fields = KIR.replace("STRUCT Triple a:i64 b:i64", "STRUCT Triple b:i64 a:i64")
        reversed_fields = reversed_fields.replace("(field (var p) a 0)", "(field (var p) a 1)")
        reversed_fields = reversed_fields.replace("(field (var p) b 1)", "(field (var p) b 0)")
        reversed_params = KIR.replace("FN pack struct:Triple a:i64 b:i64", "FN pack struct:Triple b:i64 a:i64")
        for name, abi in (("field order", reversed_fields), ("parameter order", reversed_params)):
            with self.subTest(identity=name):
                (self.directory / "abi.kir").write_text(abi)
                error = self.command(self.binary, env=dict(
                    self.env, KOVA_PIR_DIFF_ACTION="abi-mismatch", KOVA_PIR_DIFF_TARGET=LINUX,
                ), read=True)
                self.assertEqual(error.strip(), "direct_x86_64 PIR ABI identity mismatch")

    def test_explicitly_empty_declaration_file_uses_module_kova(self):
        source = self.directory / "slice.kir"
        source.write_text(KIR.replace('@file 1 "math.kova"', '@file 1 ""'))
        self.addCleanup(source.write_text, KIR)
        legacy = self.direct("lkp")
        pir = self.direct("pir")
        self.assertEqual(pir.read_bytes(), legacy.read_bytes())
        self.assertIn("module.kova", self.command(self.dwarfdump, "--debug-line", pir, read=True))

    def test_llvm_elf_and_macho_reference_structure(self):
        for target in (LINUX, MACOS):
            with self.subTest(target=target):
                self.check_object(self.llvm_object(target), target)

    def test_automatic_route_falls_back_on_unrepresentable_span(self):
        source = self.directory / "slice.kir"
        source.write_text(KIR.replace("@loc 1 5 1 pub", "@loc 1 5 65536 pub"))
        self.addCleanup(source.write_text, KIR)
        legacy = self.direct("lkp")
        trace = self.command(self.binary, env=dict(
            self.env, KOVA_PIR_DIFF_ACTION="direct", KOVA_PIR_DIFF_TARGET=LINUX,
            KEEL_DIRECT_X86_64_IR="", KEEL_DIRECT_X86_64_IR_TIMINGS="1",
        ), read=True)
        self.assertIn("fallback=direct_x86_64 PIR bridge failed", trace)
        durations = self.route_timings(trace, "lkp")
        self.assertGreater(durations["bridge_ns"], 0)
        self.assertEqual(durations["ingest_ns"], 0)
        self.assertEqual((self.directory / "direct.o").read_bytes(), legacy.read_bytes())

    def test_pir_contains_fixed_width_instructions_and_extra_operands(self):
        self.command(self.binary, env=dict(self.env, KOVA_PIR_DIFF_ACTION="kpir"))
        data = (self.directory / "slice.kpir").read_bytes()
        self.assertEqual(struct.unpack_from("<4sH", data), (b"KPIR", 1))
        sections = {kind: (stride, off, count) for kind, stride, off, count in (
            struct.unpack_from("<IIQQ", data, 64 + 24 * i) for i in range(9)
        )}
        stride, offset, count = sections[2]
        self.assertEqual(stride, 32)
        instructions = list(struct.iter_unpack("<HH7I", data[offset:offset + count * stride]))
        kinds = {inst[0] for inst in instructions}
        self.assertTrue({3, 7, 8, 9, 12, 13, 14, 15, 19, 20} <= kinds)
        self.assertTrue(any(inst[0] == 13 and inst[5] == 9 for inst in instructions))
        self.assertTrue(any(inst[0] == 14 and inst[5] == 6 for inst in instructions))
        self.assertGreater(sections[4][2], 0)  # source spans
        self.assertGreater(sections[5][2], 0)  # control-flow edges
        self.assertGreater(sections[7][2], 0)  # variable operands

    @unittest.skipUnless(
        platform.system() == "Linux" and platform.machine().lower() in ("x86_64", "amd64"),
        "direct ELF execution requires a native x86_64 Linux host",
    )
    def test_native_observable_results(self):
        harness = self.directory / "harness.c"
        harness.write_text(NATIVE_DRIVER)
        cc = os.environ.get("KOVA_TEST_CC", "cc")
        results = []
        for route, obj in (("lkp", self.direct("lkp")), ("pir", self.direct("pir")),
                           ("llvm", self.llvm_object(LINUX))):
            binary = self.directory / route
            self.command(cc, harness, obj, "-o", binary)
            results.append(self.command(binary, read=True).strip())
            if route != "llvm":
                # The KIR LLVM lowerer passes aggregate fields as separate IR
                # parameters. Only the direct objects expose the SysV C shape.
                self.command(binary, "sysv-aggregates")
            for mode in ("surrogate", "unsigned-overflow", "signed-overflow"):
                self.command(binary, mode, status=77)
        self.assertEqual(results, ["64 94 86"] * 3)


class DirectSmokeFixtures(CompilerTest):
    def test_struct_string_equality_uses_value_comparison(self):
        source = self.directory / "string_equality.kova"
        source.write_text("""\
struct Label { text: String }
pub fn labels_equal(left: Label, right: Label) -> bool { return left == right }
fn main() -> i64 {
    let left = Label { text: "direct equality" }
    let right = Label { text: "direct " + "equality" }
    if labels_equal(left, right) { return 0 }
    return 1
}
""", encoding="utf-8")
        obj = self.directory / "string_equality.o"
        command = (self.compiler, "build", source, "--emit-obj", "-o", obj)
        self.command(*command, "--backend=direct-strict", f"--target={LINUX}")
        self.assertTrue(b"keel_str_eq_cstr\0" in obj.read_bytes(), "direct object lacks String equality")
        self.command(*command, "--backend=llvm")
        self.assertTrue(b"keel_str_value_eq\0" in obj.read_bytes(), "LLVM object lacks String equality")
        if platform.system() == "Linux" and platform.machine().lower() in ("x86_64", "amd64"):
            for backend in ("direct-strict", "llvm"):
                with self.subTest(backend=backend):
                    self.command(self.compiler, "run", source, f"--backend={backend}")

    def run_fixture(self, name):
        fixture = ROOT / "tests" / "stage1_conformance" / f"x86_64_direct_{name}_test.kova"
        source = self.directory / fixture.name
        source.write_text(fixture.read_text().replace(
            "import direct_x86_64.", "import stage1.direct_x86_64."
        ))
        self.command(self.compiler, "test", source, env=dict(self.env, KEEL_DIRECT_X86_64_IR="pir"))

    def test_elf_m0_m2(self):
        self.run_fixture("m0_m2")

    def test_elf_m3_m4(self):
        self.run_fixture("m3_m4")

    def test_win64(self):
        self.run_fixture("win64")


if __name__ == "__main__":
    unittest.main()
