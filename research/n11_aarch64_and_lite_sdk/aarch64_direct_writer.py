#!/usr/bin/env python3
"""Zero-LLVM direct AArch64 machine-code & object emitter for ELF_aarch64 and MachO_arm64 (KOV-367 / N-11)."""

from __future__ import annotations

from pathlib import Path
import struct


def encode_aapcs64_linear_call_body(add_imm12: int) -> bytes:
    """Encode AAPCS64 function:
      stp x29, x30, [sp, #-16]!   (0xa9bf7bfd)
      mov x29, sp                 (0x910003fd)
      add x0, x0, #imm12          (0x91000000 | (imm12 << 10))
      bl  0 (relocated @ +12)     (0x94000000)
      ldp x29, x30, [sp], #16     (0xa8c17bfd)
      ret                         (0xd65f03c0)
    """
    imm = add_imm12 & 0xFFF
    insns = (
        0xA9BF7BFD,
        0x910003FD,
        0x91000000 | (imm << 10),
        0x94000000,
        0xA8C17BFD,
        0xD65F03C0,
    )
    return struct.pack("<6I", *insns)


def emit_elf64_aarch64_obj(out_path: Path, fn_sym: str, callee_sym: str, *, add_imm12: int = 7) -> int:
    """Emit a standard ELF64 EM_AARCH64 (183) .o with R_AARCH64_CALL26 (283) relocation."""
    text = encode_aapcs64_linear_call_body(add_imm12)
    shstrtab = b"\x00.text\x00.rela.text\x00.note.GNU-stack\x00.symtab\x00.strtab\x00.shstrtab\x00"
    fn_b = fn_sym.encode("ascii")
    cal_b = callee_sym.encode("ascii")
    strtab = b"\x00" + fn_b + b"\x00" + cal_b + b"\x00"
    cal_str_off = 1 + len(fn_b) + 1

    # Symbols: [0] null, [1] local .text section, [2] global FUNC fn_sym, [3] UND global callee_sym
    sym_null = struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0)
    sym_sec = struct.pack("<IBBHQQ", 0, 3, 0, 1, 0, 0)
    sym_def = struct.pack("<IBBHQQ", 1, (1 << 4) | 2, 0, 1, 0, len(text))
    sym_und = struct.pack("<IBBHQQ", cal_str_off, (1 << 4) | 0, 0, 0, 0, 0)
    symtab = sym_null + sym_sec + sym_def + sym_und

    # R_AARCH64_CALL26 = 283 targeting sym index 3 at offset 12 (`bl` instruction)
    r_info = (3 << 32) | 283
    rela_text = struct.pack("<QQq", 12, r_info, 0)

    def a8(b: bytes) -> bytes:
        r = len(b) % 8
        return b if r == 0 else b + b"\x00" * (8 - r)

    text_off = 64
    blob = bytearray(a8(text))
    rela_off = 64 + len(blob); blob += a8(rela_text)
    note_off = 64 + len(blob)
    sym_off = 64 + len(blob); blob += a8(symtab)
    str_off = 64 + len(blob); blob += a8(strtab)
    shstr_off = 64 + len(blob); blob += a8(shstrtab)
    shdr_off = 64 + len(blob)

    def shn(s: bytes) -> int:
        return shstrtab.index(s + b"\x00")

    def shdr(n: int, t: int, f: int, o: int, sz: int, lk: int = 0, inf: int = 0, al: int = 1, es: int = 0) -> bytes:
        return struct.pack("<IIQQQQIIQQ", n, t, f, 0, o, sz, lk, inf, al, es)

    shdrs = b"".join([
        shdr(0, 0, 0, 0, 0, al=0),
        shdr(shn(b".text"), 1, 0x6, text_off, len(text), al=4),
        shdr(shn(b".rela.text"), 4, 0x40, rela_off, len(rela_text), lk=4, inf=1, al=8, es=24),
        shdr(shn(b".note.GNU-stack"), 1, 0x0, note_off, 0, al=1),
        shdr(shn(b".symtab"), 2, 0, sym_off, len(symtab), lk=5, inf=2, al=8, es=24),
        shdr(shn(b".strtab"), 3, 0, str_off, len(strtab), al=1),
        shdr(shn(b".shstrtab"), 3, 0, shstr_off, len(shstrtab), al=1),
    ])
    # EM_AARCH64 = 183
    ehdr = b"\x7fELF\x02\x01\x01" + b"\x00" * 9 + struct.pack("<HHIQQQIHHHHHH", 1, 183, 1, 0, 0, shdr_off, 0, 64, 0, 0, 64, 7, 6)
    raw = ehdr + bytes(blob) + shdrs
    out_path.write_bytes(raw)
    return len(raw)


def emit_macho_arm64_obj(out_path: Path, fn_sym: str, callee_sym: str, *, add_imm12: int = 7) -> int:
    """Emit a standard Mach-O 64-bit arm64 MH_OBJECT (.o) with ARM64_RELOC_BRANCH26 relocation."""
    text = encode_aapcs64_linear_call_body(add_imm12)

    # Mach-O symbols are prefixed with '_'
    def_name = ("_" + fn_sym).encode("ascii")
    und_name = ("_" + callee_sym).encode("ascii")
    strtab = b"\x00" + def_name + b"\x00" + und_name + b"\x00"
    while len(strtab) % 8 != 0:
        strtab += b"\x00"
    und_strx = 1 + len(def_name) + 1

    # Header (32B) + LC_SEGMENT_64 (72B + 1 section_64 80B = 152B) + LC_SYMTAB (24B) = 208B
    hdr_sz = 32
    seg_cmd_sz = 72 + 80
    sym_cmd_sz = 24
    sizeofcmds = seg_cmd_sz + sym_cmd_sz
    text_fileoff = hdr_sz + sizeofcmds  # 208 (8-byte aligned)
    reloff = text_fileoff + len(text)   # 208 + 24 = 232
    symoff = reloff + 8                 # 1 relocation_info (8B) -> 240

    # relocation_info: r_address=12, bitfield=(r_symbolnum=1) | (r_pcrel=1<<24) | (r_length=2<<25) | (r_extern=1<<27) | (ARM64_RELOC_BRANCH26=2<<28)
    r_info_bits = 1 | (1 << 24) | (2 << 25) | (1 << 27) | (2 << 28)
    reloc_bytes = struct.pack("<iI", 12, r_info_bits)

    # nlist_64 (16B): n_strx(I), n_type(B), n_sect(B), n_desc(H), n_value(Q)
    # [0] defined external in sect 1: N_SECT(0xe) | N_EXT(0x1) = 0x0f
    # [1] undefined external: N_UNDF(0x0) | N_EXT(0x1) = 0x01
    nl_def = struct.pack("<IBBHQ", 1, 0x0F, 1, 0, 0)
    nl_und = struct.pack("<IBBHQ", und_strx, 0x01, 0, 0, 0)
    symtab_bytes = nl_def + nl_und
    stroff = symoff + len(symtab_bytes)

    # mach_header_64: MH_MAGIC_64=0xfeedfacf, CPU_TYPE_ARM64=0x0100000c, subtype=0, MH_OBJECT=1, ncmds=2, sizeofcmds, flags=MH_SUBSECTIONS_VIA_SYMBOLS(0x2000)
    mh = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 1, 2, sizeofcmds, 0x2000, 0)

    # LC_SEGMENT_64 = 0x19
    lc_seg = struct.pack(
        "<II16sQQQQIIII",
        0x19, seg_cmd_sz, b"\x00" * 16,
        0, len(text), text_fileoff, len(text),
        0x7, 0x7, 1, 0,
    )
    # section_64: sectname="__text", segname="__TEXT", S_REGULAR|S_ATTR_PURE_INSTRUCTIONS|S_ATTR_SOME_INSTRUCTIONS = 0x80000400
    sec_text = struct.pack(
        "<16s16sQQIIIIIIII",
        b"__text\x00" + b"\x00" * 9,
        b"__TEXT\x00" + b"\x00" * 9,
        0, len(text), text_fileoff, 2, reloff, 1, 0x80000400, 0, 0, 0,
    )
    # LC_SYMTAB = 0x2
    lc_sym = struct.pack("<IIIIII", 0x2, sym_cmd_sz, symoff, 2, stroff, len(strtab))

    raw = mh + lc_seg + sec_text + lc_sym + text + reloc_bytes + symtab_bytes + strtab
    out_path.write_bytes(raw)
    return len(raw)
