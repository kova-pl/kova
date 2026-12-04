#!/usr/bin/env python3
"""Direct binary encoder for `.eh_frame` CFI and DWARF `.debug_info` / `.debug_abbrev` / `.debug_line` (KOV-364 / N-08).

Emits DWARF v4/v5-compatible compile unit, subprogram, `DW_OP_fbreg` stack-slot variable descriptors,
source line program, and SysV x86_64 `.eh_frame` CIE/FDE records verified by `llvm-dwarfdump --verify`,
`_Unwind_Backtrace`, and `llvm-symbolizer`.
"""

from __future__ import annotations

import struct
from typing import Iterable

from research.n06_elf64_container.elf64_direct_writer import (
    ElfReloc,
    ElfSymbolDef,
    ExtraSection,
    R_X86_64_64,
    R_X86_64_PC32,
    SHF_ALLOC,
    SHT_PROGBITS,
    build_elf64_relocatable,
)

R_X86_64_32 = 10


def uleb128(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def sleb128(v: int) -> bytes:
    out = bytearray()
    more = True
    while more:
        b = v & 0x7F
        v >>= 7
        if (v == 0 and (b & 0x40) == 0) or (v == -1 and (b & 0x40) != 0):
            more = False
        else:
            b |= 0x80
        out.append(b)
    return bytes(out)


def build_eh_frame_section(fn_ranges: list[tuple[int, int]]) -> ExtraSection:
    """Build `.eh_frame` with one CIE (`zR`, pcrel|sdata4) and one FDE per standard `push rbp; mov rbp, rsp` function."""
    cie_body = (
        struct.pack("<I", 0)
        + bytes([1])
        + b"zR\x00"
        + uleb128(1)
        + sleb128(-8)
        + uleb128(16)
        + uleb128(1)
        + bytes([0x1B])  # DW_EH_PE_pcrel | DW_EH_PE_sdata4
        + bytes([0x0C, 0x07, 0x08, 0x90, 0x01])  # DW_CFA_def_cfa rsp,8; DW_CFA_offset rip,1
    )
    while (len(cie_body) + 4) % 8 != 0:
        cie_body += b"\x00"
    buf = bytearray(struct.pack("<I", len(cie_body)) + cie_body)
    relocs: list[ElfReloc] = []

    for fn_off, fn_len in fn_ranges:
        fde_start = len(buf)
        pc_reloc_off = fde_start + 8
        # Standard prologue CFA transitions: +1 push rbp (cfa rsp+16, rbp@-16); +3 mov rbp, rsp (cfa rbp+16)
        fde_body = (
            struct.pack("<I", fde_start + 4)
            + struct.pack("<i", 0)
            + struct.pack("<I", fn_len)
            + uleb128(0)
            + bytes([0x41, 0x0E, 0x10, 0x86, 0x02, 0x43, 0x0D, 0x06])
        )
        while (len(fde_body) + 4) % 8 != 0:
            fde_body += b"\x00"
        buf.extend(struct.pack("<I", len(fde_body)) + fde_body)
        relocs.append(ElfReloc(offset=pc_reloc_off, target_symbol=".text", reloc_type=R_X86_64_PC32, addend=fn_off))

    buf.extend(struct.pack("<I", 0))  # Zero-length terminator FDE
    return ExtraSection(".eh_frame", SHT_PROGBITS, SHF_ALLOC, bytes(buf), align=8, relocs=tuple(relocs))


def build_dwarf4_sections(
    *,
    dir_name: str,
    file_name: str,
    functions: list[dict],
    total_text_size: int,
) -> list[ExtraSection]:
    """Emit `.debug_abbrev`, `.debug_line`, and `.debug_info` (with subprogram + `DW_OP_fbreg` local variables).

    Each item in `functions` has:
      `{"name": str, "offset": int, "size": int, "lines": list[tuple[int, int]], "locals": list[tuple[str, int]]}`
    where `lines` are `(pc_offset_in_text, source_line)` sorted ascending, and `locals` are `(var_name, rbp_disp)`.
    """
    # Abbrev table:
    # 1: DW_TAG_compile_unit (0x11), has_children=1
    #    DW_AT_name(0x03) DW_FORM_string(0x08), DW_AT_comp_dir(0x1b) DW_FORM_string(0x08),
    #    DW_AT_stmt_list(0x10) DW_FORM_sec_offset(0x17), DW_AT_low_pc(0x11) DW_FORM_addr(0x01), DW_AT_high_pc(0x12) DW_FORM_data8(0x07)
    # 2: DW_TAG_subprogram (0x2e), has_children=1
    #    DW_AT_name(0x03) DW_FORM_string(0x08), DW_AT_low_pc(0x11) DW_FORM_addr(0x01),
    #    DW_AT_high_pc(0x12) DW_FORM_data8(0x07), DW_AT_frame_base(0x40) DW_FORM_exprloc(0x18)
    # 3: DW_TAG_variable (0x34), has_children=0
    #    DW_AT_name(0x03) DW_FORM_string(0x08), DW_AT_type(0x49) DW_FORM_ref4(0x13), DW_AT_location(0x02) DW_FORM_exprloc(0x18)
    # 4: DW_TAG_base_type (0x24), has_children=0
    #    DW_AT_name(0x03) DW_FORM_string(0x08), DW_AT_encoding(0x3e) DW_FORM_data1(0x0b), DW_AT_byte_size(0x0b) DW_FORM_data1(0x0b)
    debug_abbrev = bytes(
        [
            1, 0x11, 1,
            0x03, 0x08, 0x1B, 0x08, 0x10, 0x17, 0x11, 0x01, 0x12, 0x07, 0, 0,
            2, 0x2E, 1,
            0x03, 0x08, 0x11, 0x01, 0x12, 0x07, 0x40, 0x18, 0, 0,
            3, 0x34, 0,
            0x03, 0x08, 0x49, 0x13, 0x02, 0x18, 0, 0,
            4, 0x24, 0,
            0x03, 0x08, 0x3E, 0x0B, 0x0B, 0x0B, 0, 0,
            0,
        ]
    )

    # Build .debug_line
    std_op_lens = bytes([0, 1, 1, 1, 1, 0, 0, 0, 1, 0, 0, 1])
    inc_dirs = dir_name.encode("utf-8") + b"\x00\x00"
    file_names = file_name.encode("utf-8") + b"\x00" + uleb128(1) + uleb128(0) + uleb128(0) + b"\x00"
    hdr_body = bytes([1, 1, 1]) + struct.pack("<bB", -5, 14) + bytes([13]) + std_op_lens + inc_dirs + file_names

    prog_start_in_sec = 4 + 2 + 4 + len(hdr_body)
    set_addr_reloc_off = prog_start_in_sec + 3
    prog = bytearray()
    prog.extend(b"\x00\x09\x02" + struct.pack("<Q", 0))  # DW_LNE_set_address(.text + 0)

    all_rows: list[tuple[int, int]] = []
    for fn in functions:
        all_rows.extend(fn["lines"])
    all_rows.sort(key=lambda r: r[0])

    cur_pc = 0
    cur_line = 1
    for pc, line_no in all_rows:
        if pc > cur_pc:
            prog.extend(bytes([2]) + uleb128(pc - cur_pc))  # DW_LNS_advance_pc
            cur_pc = pc
        if line_no != cur_line:
            prog.extend(bytes([3]) + sleb128(line_no - cur_line))  # DW_LNS_advance_line
            cur_line = line_no
        prog.extend(bytes([1]))  # DW_LNS_copy

    if total_text_size > cur_pc:
        prog.extend(bytes([2]) + uleb128(total_text_size - cur_pc))
    prog.extend(b"\x00\x01\x01")  # DW_LNE_end_sequence

    line_unit_body = struct.pack("<HI", 4, len(hdr_body)) + hdr_body + bytes(prog)
    debug_line = struct.pack("<I", len(line_unit_body)) + line_unit_body
    line_relocs = (ElfReloc(offset=set_addr_reloc_off, target_symbol=".text", reloc_type=R_X86_64_64, addend=0),)

    # Build .debug_info (offsets measured from start of CU = 0)
    info = bytearray(b"\x00\x00\x00\x00")  # unit_length placeholder
    info.extend(struct.pack("<HIb", 4, 0, 8))  # version=4, abbrev_offset=0 (relocated), address_size=8

    # DIE 1: DW_TAG_compile_unit (relocate abbrev_offset @ byte 6 so multi-TU linking merges .debug_abbrev!)
    info.append(1)
    info.extend(f"{dir_name}/{file_name}".encode("utf-8") + b"\x00")
    info.extend(b"/workspace\x00")
    info_relocs: list[ElfReloc] = [
        ElfReloc(offset=6, target_symbol=".debug_abbrev", reloc_type=R_X86_64_32, addend=0),
    ]
    stmt_off = len(info)
    info_relocs.append(ElfReloc(offset=stmt_off, target_symbol=".debug_line", reloc_type=R_X86_64_32, addend=0))
    info.extend(struct.pack("<I", 0))
    cu_low_pc_off = len(info)
    info_relocs.append(ElfReloc(offset=cu_low_pc_off, target_symbol=".text", reloc_type=R_X86_64_64, addend=0))
    info.extend(struct.pack("<Q", 0))
    info.extend(struct.pack("<Q", total_text_size))

    # Emit i64 base type DIE first so variables can reference its exact CU-relative offset!
    i64_type_cu_offset = len(info)
    info.append(4)  # Abbrev 4: DW_TAG_base_type
    info.extend(b"i64\x00")
    info.extend(bytes([0x05, 8]))  # DW_ATE_signed (0x05), byte_size = 8

    for fn in functions:
        info.append(2)  # Abbrev 2: DW_TAG_subprogram
        info.extend(fn["name"].encode("utf-8") + b"\x00")
        fn_low_off = len(info)
        info_relocs.append(
            ElfReloc(offset=fn_low_off, target_symbol=".text", reloc_type=R_X86_64_64, addend=int(fn["offset"]))
        )
        info.extend(struct.pack("<Q", 0))
        info.extend(struct.pack("<Q", int(fn["size"])))
        # DW_AT_frame_base = exprloc [DW_OP_reg6 (rbp = 0x56)] (or DW_OP_call_frame_cfa = 0x9c; let's use DW_OP_reg6 0x56 so fbreg is direct rbp disp!)
        info.extend(uleb128(1) + bytes([0x56]))

        for var_name, rbp_disp in fn.get("locals", ()):
            info.append(3)  # Abbrev 3: DW_TAG_variable
            info.extend(var_name.encode("utf-8") + b"\x00")
            info.extend(struct.pack("<I", i64_type_cu_offset))
            # DW_OP_fbreg (0x91) <sleb128(rbp_disp)>
            expr = bytes([0x91]) + sleb128(rbp_disp)
            info.extend(uleb128(len(expr)) + expr)

        info.append(0)  # End subprogram children

    info.append(0)  # End compile_unit children
    struct.pack_into("<I", info, 0, len(info) - 4)

    return [
        ExtraSection(".debug_abbrev", SHT_PROGBITS, 0, debug_abbrev, align=1),
        ExtraSection(".debug_line", SHT_PROGBITS, 0, debug_line, align=1, relocs=line_relocs),
        ExtraSection(".debug_info", SHT_PROGBITS, 0, bytes(info), align=1, relocs=tuple(info_relocs)),
    ]


def build_debug_elf64_object(
    *,
    dir_name: str,
    file_name: str,
    text_bytes: bytes,
    defined_symbols: list[ElfSymbolDef],
    external_symbols: list[str] | None,
    text_relocs: list[ElfReloc] | None,
    functions_debug: list[dict],
) -> bytes:
    fn_ranges = [(int(f["offset"]), int(f["size"])) for f in functions_debug]
    extras = [build_eh_frame_section(fn_ranges)] + build_dwarf4_sections(
        dir_name=dir_name,
        file_name=file_name,
        functions=functions_debug,
        total_text_size=len(text_bytes),
    )
    return build_elf64_relocatable(
        source_filename=file_name,
        text_bytes=text_bytes,
        defined_symbols=defined_symbols,
        external_symbols=external_symbols,
        text_relocs=text_relocs,
        extra_sections=extras,
    )
