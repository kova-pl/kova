#!/usr/bin/env python3
"""Zero-LLVM direct ELF64 x86_64 relocatable .o emitter for H-03 native-debug patch slices."""

from __future__ import annotations

from pathlib import Path
import struct


def emit_native_leaf_patch_elf64(
    out_path: Path,
    symbol_name: str,
    *,
    scale_imm: int,
    badge_imm: int,
) -> int:
    """Emit a standard ELF64 x86_64 .o with .text, .eh_frame, .rela.eh_frame, and .note.GNU-stack."""
    # SysV x86_64: rdi = keel_ui_state_root_t*, rsi = int64_t delta
    text = bytearray()
    text += b"\x55"                                           # push %rbp
    text += b"\x48\x89\xe5"                                   # mov %rsp, %rbp
    text += b"\x48\x69\xf6" + struct.pack("<i", scale_imm)    # imul $scale_imm, %rsi, %rsi
    text += b"\x48\x01\x37"                                   # add %rsi, (%rdi)
    text += b"\x48\x81\x47\x08" + struct.pack("<i", badge_imm)  # addq $badge_imm, 8(%rdi)
    text += b"\x48\x8b\x07"                                   # mov (%rdi), %rax
    text += b"\x5d"                                           # pop %rbp
    text += b"\xc3"                                           # ret
    assert len(text) == 27

    # 24-byte CIE + 24-byte FDE (DW_EH_PE_pcrel | DW_EH_PE_sdata4 = 0x1b)
    cie_body = (
        struct.pack("<I", 0)
        + b"\x01"
        + b"zR\x00"
        + b"\x01\x78\x10"
        + b"\x01\x1b"
        + b"\x0c\x07\x08\x90\x01\x00\x00"
    )
    assert len(cie_body) == 20
    fde_body = (
        struct.pack("<I", 28)
        + struct.pack("<i", 0)
        + struct.pack("<I", len(text))
        + b"\x00"
        + b"\x41\x0e\x10\x86\x02\x43\x00"
    )
    assert len(fde_body) == 20
    eh_frame = struct.pack("<I", 20) + cie_body + struct.pack("<I", 20) + fde_body
    assert len(eh_frame) == 48

    shstrtab = (
        b"\x00.text\x00.eh_frame\x00.rela.eh_frame\x00.note.GNU-stack\x00"
        b".symtab\x00.strtab\x00.shstrtab\x00"
    )
    sym_bytes = symbol_name.encode("ascii")
    strtab = b"\x00" + sym_bytes + b"\x00"

    sym_null = struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0)
    sym_text_sec = struct.pack("<IBBHQQ", 0, (0 << 4) | 3, 0, 1, 0, 0)
    sym_func = struct.pack("<IBBHQQ", 1, (1 << 4) | 2, 0, 1, 0, len(text))
    symtab = sym_null + sym_text_sec + sym_func

    r_info = (1 << 32) | 2  # sym 1 (.text), R_X86_64_PC32
    rela_eh = struct.pack("<QQq", 32, r_info, 0)

    def _align8(b: bytes) -> bytes:
        rem = len(b) % 8
        return b if rem == 0 else b + b"\x00" * (8 - rem)

    text_off = 64
    blob = bytearray(_align8(bytes(text)))
    eh_off = 64 + len(blob)
    blob += _align8(eh_frame)
    rela_off = 64 + len(blob)
    blob += _align8(rela_eh)
    note_off = 64 + len(blob)
    sym_off = 64 + len(blob)
    blob += _align8(symtab)
    str_off = 64 + len(blob)
    blob += _align8(strtab)
    shstr_off = 64 + len(blob)
    blob += _align8(shstrtab)
    shdr_off = 64 + len(blob)

    def _sh_name(s: bytes) -> int:
        return shstrtab.index(s + b"\x00")

    def _shdr(
        name: int,
        sht: int,
        flags: int,
        offset: int,
        size: int,
        link: int = 0,
        info: int = 0,
        align: int = 1,
        entsize: int = 0,
    ) -> bytes:
        return struct.pack(
            "<IIQQQQIIQQ", name, sht, flags, 0, offset, size, link, info, align, entsize
        )

    shdrs = b"".join(
        [
            _shdr(0, 0, 0, 0, 0, align=0),
            _shdr(_sh_name(b".text"), 1, 0x6, text_off, len(text), align=16),
            _shdr(_sh_name(b".eh_frame"), 1, 0x2, eh_off, len(eh_frame), align=8),
            _shdr(_sh_name(b".rela.eh_frame"), 4, 0x40, rela_off, len(rela_eh), link=5, info=2, align=8, entsize=24),
            _shdr(_sh_name(b".note.GNU-stack"), 1, 0x0, note_off, 0, align=1),
            _shdr(_sh_name(b".symtab"), 2, 0, sym_off, len(symtab), link=6, info=2, align=8, entsize=24),
            _shdr(_sh_name(b".strtab"), 3, 0, str_off, len(strtab), align=1),
            _shdr(_sh_name(b".shstrtab"), 3, 0, shstr_off, len(shstrtab), align=1),
        ]
    )

    e_ident = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    ehdr = e_ident + struct.pack(
        "<HHIQQQIHHHHHH",
        1, 62, 1, 0, 0, shdr_off, 0, 64, 0, 0, 64, 8, 7,
    )
    final_bytes = ehdr + bytes(blob) + shdrs
    out_path.write_bytes(final_bytes)
    return len(final_bytes)
