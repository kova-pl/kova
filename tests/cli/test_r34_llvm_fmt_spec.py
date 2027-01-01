"""Regression tests for LLVM bridge FMT_SPEC floating-point format validation (PR-03)."""

import ctypes
import os
from pathlib import Path
import struct
import subprocess

import pytest


CBPIR_MAGIC = 0x52504243
CBPIR_HEADER_SIZE = 64
CBPIR_SECTION_COUNT = 14
CBPIR_DIR_ENTRY_SIZE = 24
CBPIR_PAYLOAD_OFFSET = CBPIR_HEADER_SIZE + CBPIR_SECTION_COUNT * CBPIR_DIR_ENTRY_SIZE
CBPIR_MOD_HAS_BLAKE3 = 1 << 3

CBPIR_SEC_STRTAB = 1
CBPIR_SEC_SYMTAB = 2
CBPIR_SEC_INSTTAB = 10
CBPIR_SEC_EXTRAU32TAB = 11
CBPIR_SEC_CONSTTAB = 12

CBPIR_OP_FMT_SPEC = 102
CBPIR_XTAG_SYM = 4
CBPIR_XTAG_CONST = 5

KOVA_LLVM_BRIDGE_OK = 0
KOVA_LLVM_BRIDGE_NATIVE = 1
KOVA_LLVM_BRIDGE_WASM32 = 2


class _BridgeError(ctypes.Structure):
    _fields_ = [("message", ctypes.c_char * 512)]


class _BridgeTarget(ctypes.Structure):
    _fields_ = [
        ("kind", ctypes.c_uint32),
        ("triple", ctypes.c_char_p),
    ]


class _BridgeCguOptions(ctypes.Structure):
    _fields_ = [
        ("target", _BridgeTarget),
        ("codegen_opt_level", ctypes.c_uint32),
        ("position_independent", ctypes.c_uint32),
        ("split_dwarf_name", ctypes.c_char_p),
    ]


class _BridgePirOptions(ctypes.Structure):
    _fields_ = [
        ("opt_level", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("sanitizer", ctypes.c_uint32),
        ("shard_fn_count", ctypes.c_uint32),
        ("shard_fn_ids", ctypes.POINTER(ctypes.c_uint32)),
        ("module_name", ctypes.c_char_p),
    ]


class _CguAnalysisV1(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_uint32),
        ("fn_count", ctypes.c_uint32),
        ("edge_count", ctypes.c_uint32),
        ("sym_count", ctypes.c_uint32),
        ("blob_addr", ctypes.c_size_t),
        ("blob_len", ctypes.c_size_t),
        ("flags", ctypes.POINTER(ctypes.c_uint32)),
        ("symbol_fn", ctypes.POINTER(ctypes.c_uint32)),
        ("sl_parent", ctypes.POINTER(ctypes.c_uint32)),
        ("edge_offsets", ctypes.POINTER(ctypes.c_uint32)),
        ("edge_targets", ctypes.POINTER(ctypes.c_uint32)),
        ("edge_kinds", ctypes.POINTER(ctypes.c_uint8)),
    ]


def _empty_analysis(blob_addr: int, blob: bytes):
    dirs = [struct.unpack_from("<IIQQ", blob, 64 + i * 24) for i in range(14)]
    sc = int(dirs[1][3])
    fc = int(dirs[6][3])
    flags = (ctypes.c_uint32 * max(1, fc))()
    sym_fn = (ctypes.c_uint32 * max(1, sc))(*([0xFFFFFFFF] * max(1, sc)))
    sl_parent = (ctypes.c_uint32 * max(1, fc))(*([0xFFFFFFFF] * max(1, fc)))
    edge_off = (ctypes.c_uint32 * (fc + 1))()
    an = _CguAnalysisV1(1, fc, 0, sc, blob_addr, len(blob), flags, sym_fn, sl_parent, edge_off, None, None)
    return an, (flags, sym_fn, sl_parent, edge_off)


def _align8(value: int) -> int:
    return (value + 7) & ~7


def _find_llvm_bridge(kova_bin: Path) -> Path | None:
    names = (
        "libkova_llvm_bridge.so",
        "libkova_llvm_bridge.dylib",
        "kova_llvm_bridge.dll",
        "libkova_llvm_bridge.so",
        "libkova_llvm_bridge.dylib",
        "kova_llvm_bridge.dll",
    )
    for base in (kova_bin.parent, kova_bin.parent.parent):
        for name in names:
            candidate = base / name
            if candidate.is_file():
                return candidate
    return None


def _load_bridge(bridge_path: Path):
    lib = ctypes.CDLL(str(bridge_path))
    lib.kova_llvm_bridge_cgu_create.argtypes = [
        ctypes.POINTER(_BridgeCguOptions),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_BridgeError),
    ]
    lib.kova_llvm_bridge_cgu_create.restype = ctypes.c_int32

    lib.kova_llvm_bridge_cgu_lower_pir_analyzed.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(_BridgePirOptions),
        ctypes.POINTER(_CguAnalysisV1),
        ctypes.POINTER(_BridgeError),
    ]
    lib.kova_llvm_bridge_cgu_lower_pir_analyzed.restype = ctypes.c_int32

    lib.kova_llvm_bridge_cgu_emit_ir.argtypes = [
        ctypes.c_void_p,
        ctypes.c_char_p,
        ctypes.POINTER(_BridgeError),
    ]
    lib.kova_llvm_bridge_cgu_emit_ir.restype = ctypes.c_int32

    lib.kova_llvm_bridge_cgu_destroy.argtypes = [ctypes.c_void_p]
    lib.kova_llvm_bridge_cgu_destroy.restype = None
    return lib


def _rewrite_cbpir_fmt_spec(blob: bytes, new_spec: bytes, use_const: bool) -> bytes:
    """Replace the first CBPIR_OP_FMT_SPEC hole specifier via XTAG_SYM or XTAG_CONST."""
    magic, version, header_size, total_size, dir_offset, section_count, module_flags = (
        struct.unpack_from("<IHHQQII", blob, 0)
    )
    assert magic == CBPIR_MAGIC
    assert header_size == CBPIR_HEADER_SIZE
    assert dir_offset == CBPIR_HEADER_SIZE
    assert section_count == CBPIR_SECTION_COUNT
    assert total_size == len(blob)

    sections = []
    for idx in range(CBPIR_SECTION_COUNT):
        kind, stride, offset, count = struct.unpack_from(
            "<IIQQ", blob, CBPIR_HEADER_SIZE + idx * CBPIR_DIR_ENTRY_SIZE
        )
        raw = bytearray(blob[offset : offset + count * stride])
        sections.append([kind, stride, raw, count])

    strtab_sec = sections[CBPIR_SEC_STRTAB - 1]
    symtab_sec = sections[CBPIR_SEC_SYMTAB - 1]
    insttab_sec = sections[CBPIR_SEC_INSTTAB - 1]
    extra_sec = sections[CBPIR_SEC_EXTRAU32TAB - 1]
    const_sec = sections[CBPIR_SEC_CONSTTAB - 1]

    # Append the new specifier string (NUL-terminated) to STRTAB.
    spec_off = len(strtab_sec[2])
    spec_len = len(new_spec)
    strtab_sec[2].extend(new_spec)
    strtab_sec[2].append(0)
    strtab_sec[3] = len(strtab_sec[2])

    # Locate the first CBPIR_OP_FMT_SPEC instruction and its spec tagged-arg slot.
    inst_bytes = insttab_sec[2]
    inst_count = insttab_sec[3]
    extra_words = list(struct.unpack(f"<{extra_sec[3]}I", extra_sec[2]))
    patched = False
    for ii in range(inst_count):
        base = ii * 32
        opcode, _flags, _res, _tid, op0, op1, _op2, _span, _scope = struct.unpack_from(
            "<HHIIIIIII", inst_bytes, base
        )
        if opcode != CBPIR_OP_FMT_SPEC:
            continue
        # Tagged args layout: [XTAG_CONST, lit0, XTAG_SYM/XTAG_CONST, spec, XTAG_VALUE, val, ...]
        assert op1 >= 6
        lit0_tag = extra_words[op0]
        lit0_const_id = extra_words[op0 + 1]
        spec_tag_idx = op0 + 2
        assert lit0_tag == CBPIR_XTAG_CONST
        assert extra_words[spec_tag_idx] in (CBPIR_XTAG_SYM, CBPIR_XTAG_CONST)

        if use_const:
            # Reuse the string type_id from lit0_const_id.
            _, _, str_tid = struct.unpack_from("<QII", const_sec[2], lit0_const_id * 16)
            new_const_id = const_sec[3]
            const_sec[2].extend(struct.pack("<QII", spec_off, spec_len, str_tid))
            const_sec[3] = new_const_id + 1
            extra_words[spec_tag_idx] = CBPIR_XTAG_CONST
            extra_words[spec_tag_idx + 1] = new_const_id
        else:
            new_sym_id = symtab_sec[3]
            symtab_sec[2].extend(struct.pack("<IIQ", spec_off, spec_len, 0))
            symtab_sec[3] = new_sym_id + 1
            extra_words[spec_tag_idx] = CBPIR_XTAG_SYM
            extra_words[spec_tag_idx + 1] = new_sym_id

        extra_sec[2] = bytearray(struct.pack(f"<{len(extra_words)}I", *extra_words))
        patched = True
        break

    assert patched, "expected at least one CBPIR_OP_FMT_SPEC instruction in emitted CBPIR"

    # Rebuild the binary blob with 8-byte zero-padded sections.
    header = bytearray(blob[:CBPIR_HEADER_SIZE])
    struct.pack_into("<I", header, 28, module_flags & ~CBPIR_MOD_HAS_BLAKE3)

    dirs = bytearray()
    payload = bytearray()
    cur_off = CBPIR_PAYLOAD_OFFSET
    for kind, stride, raw, count in sections:
        assert len(raw) == count * stride
        dirs.extend(struct.pack("<IIQQ", kind, stride, cur_off, count))
        payload.extend(raw)
        next_off = _align8(cur_off + len(raw))
        payload.extend(b"\0" * (next_off - (cur_off + len(raw))))
        cur_off = next_off

    struct.pack_into("<Q", header, 8, cur_off)
    out = bytes(header + dirs + payload)
    assert len(out) == cur_off and (len(out) & 7) == 0
    return out


def _lower_cbpir_with_bridge(
    lib, blob: bytes, *, wasm: bool, ir_out: Path | None = None
) -> tuple[int, str, str]:
    target = _BridgeTarget(
        kind=KOVA_LLVM_BRIDGE_WASM32 if wasm else KOVA_LLVM_BRIDGE_NATIVE,
        triple=b"wasm32-unknown-unknown" if wasm else None,
    )
    cgu_opts = _BridgeCguOptions(
        target=target,
        codegen_opt_level=0,
        position_independent=0,
        split_dwarf_name=None,
    )
    cgu = ctypes.c_void_p()
    err = _BridgeError()
    rc = lib.kova_llvm_bridge_cgu_create(
        ctypes.byref(cgu_opts), ctypes.byref(cgu), ctypes.byref(err)
    )
    assert rc == KOVA_LLVM_BRIDGE_OK, err.message.decode("utf-8", errors="replace")

    try:
        # Ensure 8-byte alignment required by CbpirView::parse.
        aligned_buf = (ctypes.c_uint64 * ((len(blob) + 7) // 8))()
        ctypes.memmove(aligned_buf, blob, len(blob))

        pir_opts = _BridgePirOptions(
            opt_level=0,
            flags=0,
            sanitizer=0,
            shard_fn_count=0,
            shard_fn_ids=None,
            module_name=b"r34_fmt_spec",
        )
        an, _keep = _empty_analysis(ctypes.addressof(aligned_buf), blob)
        rc = lib.kova_llvm_bridge_cgu_lower_pir_analyzed(
            cgu,
            ctypes.cast(aligned_buf, ctypes.c_void_p),
            len(blob),
            ctypes.byref(pir_opts),
            ctypes.byref(an),
            ctypes.byref(err),
        )
        msg = err.message.decode("utf-8", errors="replace")
        ir_text = ""
        if rc == KOVA_LLVM_BRIDGE_OK and ir_out is not None:
            ir_rc = lib.kova_llvm_bridge_cgu_emit_ir(
                cgu, os.fsencode(str(ir_out)), ctypes.byref(err)
            )
            assert ir_rc == KOVA_LLVM_BRIDGE_OK, err.message.decode("utf-8", errors="replace")
            ir_text = ir_out.read_text(encoding="utf-8", errors="replace")
        return rc, msg, ir_text
    finally:
        lib.kova_llvm_bridge_cgu_destroy(cgu)


def test_valid_float_specs_and_invariants_e2e(kova):
    source = kova.source(
        "valid_fp_fmt.kova",
        """fn main() -> i64 {
    let d: f64 = 1.256
    let s: f32 = 1.25
    let nz: f64 = -0.0
    let nan_v: f64 = 0.0 / 0.0
    let z32: f32 = 0.0
    let nan32: f32 = z32 / z32
    let neg_i: i64 = -42
    let hex_v: i64 = 190
    let ch: char = 'k'
    let txt: String = "hi"

    println(f"{d}")
    println(f"{d:.0f}")
    println(f"{d:.2f}")
    println(f"{d:.18f}")
    println(f"{s} {s:.2f}")
    println(f"{nz} {nz:.2f}")
    println(f"{nan_v} {nan_v:.2f} {nan32} {nan32:.2f}")
    println(f"{neg_i} {hex_v:x} {hex_v:X} {ch} {ch:?} {txt} {txt:?}")
    return 0
}
""",
    )
    result = kova.run("run", "--backend=llvm", "--verify-llvm", "--opt=0", source, status=0)
    lines = result.stdout.decode("utf-8").splitlines()
    assert lines[0] == "1.256", lines
    assert lines[1] == "1", lines
    assert lines[2] == "1.26", lines
    assert lines[3].startswith("1.256000000000000"), lines
    assert len(lines[3].split(".")[1]) == 18, lines
    assert lines[4] == "1.25 1.25", lines
    assert lines[5] == "-0.0 -0.00", lines
    assert lines[6] == "nan nan nan nan", lines
    assert lines[7] == '-42 be BE k \'k\' hi "hi"', lines


@pytest.mark.parametrize(
    "bad_spec",
    [
        ".19f",
        ".2",
        ".f",
        ".999999999999999999999999999999f",
        ".4e",
        ".6g",
        ".0F",
        ".2f%n",
        ".2x",
    ],
)
def test_invalid_float_specs_rejected_at_compile_time(kova, tmp_path, bad_spec):
    source = kova.source(
        "invalid_fp_fmt.kova",
        f"""fn main() -> i64 {{
    let x: f64 = 1.25
    let out = f"{{x:{bad_spec}}}"
    println(out)
    return 0
}}
""",
    )
    out_bin = tmp_path / "should_not_exist"
    result = subprocess.run(
        [
            str(kova.executable),
            "build",
            "--backend=llvm",
            "--verify-llvm",
            "--opt=0",
            source,
            "-o",
            str(out_bin),
        ],
        cwd=kova.directory,
        capture_output=True,
        timeout=90,
    )
    assert result.returncode != 0, (bad_spec, result.stdout, result.stderr)
    assert not out_bin.exists(), (bad_spec, "invalid format must not emit an executable")


@pytest.mark.parametrize("use_const", [False, True], ids=["XTAG_SYM", "XTAG_CONST"])
@pytest.mark.parametrize("wasm", [False, True], ids=["native", "wasm32"])
def test_bridge_lower_pir_validates_fp_specs_uniformly(kova, tmp_path, use_const, wasm):
    bridge_path = _find_llvm_bridge(kova.executable)
    if bridge_path is None:
        pytest.skip("shared llvm bridge library not present next to KOVA_BIN")

    source = kova.source(
        "bridge_fp_seed.kova",
        """fn main() -> i64 {
    let x: f64 = 1.256
    let s = f"{x:.2f}"
    println(s)
    return 0
}
""",
    )
    cbpir_path = tmp_path / "seed.cbpir"
    kova.run("check", source, "--emit-cbpir", str(cbpir_path), status=0)
    seed_blob = cbpir_path.read_bytes()

    lib = _load_bridge(bridge_path)

    valid_cases = [
        (b"", "%.17g"),
        (b"-", "%.17g"),
        (b".0f", "%.0f"),
        (b".2f", "%.2f"),
        (b".02f", "%.2f"),
        (b".18f", "%.18f"),
    ]
    for raw_spec, expected_fmt in valid_cases:
        patched = _rewrite_cbpir_fmt_spec(seed_blob, raw_spec, use_const=use_const)
        ir_path = tmp_path / f"ok_{len(raw_spec)}_{expected_fmt.replace('%', 'p')}.ll"
        rc, msg, ir_text = _lower_cbpir_with_bridge(lib, patched, wasm=wasm, ir_out=ir_path)
        assert rc == KOVA_LLVM_BRIDGE_OK, (raw_spec, use_const, wasm, msg)
        assert expected_fmt in ir_text, (raw_spec, expected_fmt, use_const, wasm)

    invalid_cases = [
        b".19f",
        b".2",
        b".f",
        b".",
        b".999999999999999999999999999999f",
        b".0000000000000000000000000000019f",
        b".4e",
        b".6g",
        b".0F",
        b".2f%n",
        b".2f%s",
        b".2%nf",
        b".-2f",
        b".2x",
        b"x",
        b"X",
        b"2f",
    ]
    for raw_spec in invalid_cases:
        patched = _rewrite_cbpir_fmt_spec(seed_blob, raw_spec, use_const=use_const)
        rc, msg, _ = _lower_cbpir_with_bridge(lib, patched, wasm=wasm)
        assert rc != KOVA_LLVM_BRIDGE_OK, (raw_spec, use_const, wasm)
        assert "invalid floating-point format specifier" in msg, (raw_spec, use_const, wasm, msg)
