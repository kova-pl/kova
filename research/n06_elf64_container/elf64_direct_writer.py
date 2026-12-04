#!/usr/bin/env python3
"""Zero-dependency x86_64 ELF64 relocatable object (`.o`) writer for KOV-362 (N-06) & KOV-364 (N-08).

Emits spec-compliant SysV ELF64 relocatable objects (`ET_REL`, `EM_X86_64`) with:
- `.text` (`SHT_PROGBITS`, `SHF_ALLOC | SHF_EXECINSTR`)
- `.rela.text` (`SHT_RELA`, supporting `R_X86_64_PLT32`, `R_X86_64_PC32`, `R_X86_64_64`)
- `.note.GNU-stack` (non-executable stack marker)
- Optional custom sections (e.g. `.eh_frame`, `.debug_line`, `.debug_info`, `.debug_abbrev` + `.rela.*`)
- `.symtab`, `.strtab`, `.shstrtab`
"""

from __future__ import annotations

from dataclasses import dataclass
import struct


ET_REL = 1
EM_X86_64 = 62

SHT_NULL = 0
SHT_PROGBITS = 1
SHT_SYMTAB = 2
SHT_STRTAB = 3
SHT_RELA = 4

SHF_WRITE = 0x1
SHF_ALLOC = 0x2
SHF_EXECINSTR = 0x4
SHF_INFO_LINK = 0x40

STB_LOCAL = 0
STB_GLOBAL = 1

STT_NOTYPE = 0
STT_FUNC = 2
STT_SECTION = 3
STT_FILE = 4

SHN_UNDEF = 0
SHN_ABS = 0xFFF1

R_X86_64_64 = 1
R_X86_64_PC32 = 2
R_X86_64_PLT32 = 4


@dataclass(frozen=True)
class ElfSymbolDef:
    name: str
    offset: int
    size: int
    section_name: str = ".text"
    sym_type: int = STT_FUNC


@dataclass(frozen=True)
class ElfReloc:
    offset: int
    target_symbol: str
    reloc_type: int
    addend: int


@dataclass(frozen=True)
class ExtraSection:
    name: str
    sh_type: int
    sh_flags: int
    data: bytes
    align: int = 1
    relocs: tuple[ElfReloc, ...] = ()


class _StringTable:
    def __init__(self) -> None:
        self.buf = bytearray(b"\x00")
        self._offsets: dict[str, int] = {"": 0}

    def add(self, s: str) -> int:
        if s in self._offsets:
            return self._offsets[s]
        off = len(self.buf)
        self.buf.extend(s.encode("utf-8") + b"\x00")
        self._offsets[s] = off
        return off


def _align_pad(buf: bytearray, align: int) -> int:
    if align <= 1:
        return len(buf)
    rem = len(buf) % align
    if rem:
        buf.extend(b"\x00" * (align - rem))
    return len(buf)


def build_elf64_relocatable(
    *,
    source_filename: str,
    text_bytes: bytes,
    defined_symbols: list[ElfSymbolDef],
    external_symbols: list[str] | None = None,
    text_relocs: list[ElfReloc] | None = None,
    extra_sections: list[ExtraSection] | None = None,
) -> bytes:
    """Assemble a complete x86_64 ELF64 `.o` byte buffer ready for `ld` / `lld` / `clang++`."""
    external_symbols = external_symbols or []
    text_relocs = text_relocs or []
    extra_sections = extra_sections or []

    shstr = _StringTable()
    strtab = _StringTable()

    # Track section metadata before laying out bytes: (name, sh_type, sh_flags, align, payload, link_kind, info_val)
    sec_specs: list[dict] = [
        {"name": "", "type": SHT_NULL, "flags": 0, "align": 0, "data": b"", "entsize": 0, "link": 0, "info": 0},
        {
            "name": ".text",
            "type": SHT_PROGBITS,
            "flags": SHF_ALLOC | SHF_EXECINSTR,
            "align": 16,
            "data": text_bytes,
            "entsize": 0,
            "link": 0,
            "info": 0,
        },
        {
            "name": ".note.GNU-stack",
            "type": SHT_PROGBITS,
            "flags": 0,
            "align": 1,
            "data": b"",
            "entsize": 0,
            "link": 0,
            "info": 0,
        },
    ]

    sec_index_by_name: dict[str, int] = {".text": 1, ".note.GNU-stack": 2}
    pending_rela: list[tuple[str, int, list[ElfReloc]]] = []
    if text_relocs:
        pending_rela.append((".rela.text", 1, list(text_relocs)))

    for ex in extra_sections:
        idx = len(sec_specs)
        sec_index_by_name[ex.name] = idx
        sec_specs.append(
            {
                "name": ex.name,
                "type": ex.sh_type,
                "flags": ex.sh_flags,
                "align": ex.align,
                "data": ex.data,
                "entsize": 0,
                "link": 0,
                "info": 0,
            }
        )
        if ex.relocs:
            pending_rela.append((f".rela{ex.name}", idx, list(ex.relocs)))

    # Build symbol table:
    # [0] null local
    # [1] STT_FILE local
    # [2..] STT_SECTION locals for .text and each extra section (so section-relative DWARF/eh_frame relocs work!)
    # [first_global..] STB_GLOBAL defined symbols + SHN_UNDEF externals
    sym_entries: list[bytes] = [struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0)]
    sym_index_by_name: dict[str, int] = {}

    file_name_off = strtab.add(source_filename)
    sym_entries.append(
        struct.pack("<IBBHQQ", file_name_off, (STB_LOCAL << 4) | STT_FILE, 0, SHN_ABS, 0, 0)
    )

    for sname, sidx in sec_index_by_name.items():
        if sname == ".note.GNU-stack":
            continue
        sym_idx = len(sym_entries)
        sym_index_by_name[sname] = sym_idx
        sym_entries.append(
            struct.pack("<IBBHQQ", 0, (STB_LOCAL << 4) | STT_SECTION, 0, sidx, 0, 0)
        )

    first_global_sym_idx = len(sym_entries)

    for dsym in defined_symbols:
        if dsym.name in sym_index_by_name:
            continue
        sidx = sec_index_by_name[dsym.section_name]
        noff = strtab.add(dsym.name)
        sym_index_by_name[dsym.name] = len(sym_entries)
        sym_entries.append(
            struct.pack(
                "<IBBHQQ",
                noff,
                (STB_GLOBAL << 4) | dsym.sym_type,
                0,
                sidx,
                dsym.offset,
                dsym.size,
            )
        )

    for ext in external_symbols:
        if ext in sym_index_by_name:
            continue
        noff = strtab.add(ext)
        sym_index_by_name[ext] = len(sym_entries)
        sym_entries.append(
            struct.pack("<IBBHQQ", noff, (STB_GLOBAL << 4) | STT_NOTYPE, 0, SHN_UNDEF, 0, 0)
        )

    # Reserve indices for .rela.*, .symtab, .strtab, .shstrtab
    symtab_sec_idx = len(sec_specs) + len(pending_rela)
    strtab_sec_idx = symtab_sec_idx + 1
    shstrtab_sec_idx = symtab_sec_idx + 2

    for rela_name, target_sec_idx, rlist in pending_rela:
        rela_buf = bytearray()
        for rel in rlist:
            sym_i = sym_index_by_name[rel.target_symbol]
            r_info = (sym_i << 32) | (rel.reloc_type & 0xFFFFFFFF)
            rela_buf.extend(struct.pack("<QQq", rel.offset, r_info, rel.addend))
        sec_specs.append(
            {
                "name": rela_name,
                "type": SHT_RELA,
                "flags": SHF_INFO_LINK,
                "align": 8,
                "data": bytes(rela_buf),
                "entsize": 24,
                "link": symtab_sec_idx,
                "info": target_sec_idx,
            }
        )

    sec_specs.append(
        {
            "name": ".symtab",
            "type": SHT_SYMTAB,
            "flags": 0,
            "align": 8,
            "data": b"".join(sym_entries),
            "entsize": 24,
            "link": strtab_sec_idx,
            "info": first_global_sym_idx,
        }
    )
    sec_specs.append(
        {
            "name": ".strtab",
            "type": SHT_STRTAB,
            "flags": 0,
            "align": 1,
            "data": bytes(strtab.buf),
            "entsize": 0,
            "link": 0,
            "info": 0,
        }
    )

    for sp in sec_specs:
        if sp["name"]:
            shstr.add(sp["name"])
    shstr.add(".shstrtab")

    sec_specs.append(
        {
            "name": ".shstrtab",
            "type": SHT_STRTAB,
            "flags": 0,
            "align": 1,
            "data": bytes(shstr.buf),
            "entsize": 0,
            "link": 0,
            "info": 0,
        }
    )

    # Assemble binary file: 64B Ehdr + section payloads + section header table.
    out = bytearray(64)
    shdrs: list[bytes] = []
    for idx, sp in enumerate(sec_specs):
        if idx == 0:
            shdrs.append(b"\x00" * 64)
            continue
        name_off = shstr.add(sp["name"])
        data: bytes = sp["data"]
        if data:
            f_off = _align_pad(out, max(1, sp["align"]))
            out.extend(data)
        else:
            f_off = len(out)
        shdrs.append(
            struct.pack(
                "<IIQQQQIIQQ",
                name_off,
                sp["type"],
                sp["flags"],
                0,  # sh_addr
                f_off,
                len(data),
                sp["link"],
                sp["info"],
                sp["align"],
                sp["entsize"],
            )
        )

    shoff = _align_pad(out, 8)
    for sh in shdrs:
        out.extend(sh)

    e_ident = b"\x7fELF" + bytes([2, 1, 1, 0]) + (b"\x00" * 8)
    ehdr = struct.pack(
        "<16sHHIQQQIHHHHHH",
        e_ident,
        ET_REL,
        EM_X86_64,
        1,
        0,
        0,
        shoff,
        0,
        64,
        0,
        0,
        64,
        len(sec_specs),
        shstrtab_sec_idx,
    )
    out[:64] = ehdr
    return bytes(out)


def emit_x86_64_kov_call_host_mul_add() -> tuple[bytes, list[ElfReloc]]:
    """Emit `int64_t kov_call_host_mul_add(int64_t a, int64_t b)` -> `host_c_helper(a) + b`."""
    # push rbx (0x53); mov rbx, rsi (48 89 f3); call host_c_helper (e8 00 00 00 00); add rax, rbx (48 01 d8); pop rbx (0x5b); ret (0xc3)
    code = bytes([0x53, 0x48, 0x89, 0xF3, 0xE8, 0x00, 0x00, 0x00, 0x00, 0x48, 0x01, 0xD8, 0x5B, 0xC3])
    relocs = [ElfReloc(offset=5, target_symbol="host_c_helper", reloc_type=R_X86_64_PLT32, addend=-4)]
    return code, relocs


def emit_x86_64_kov_make_triple24_sret() -> bytes:
    """Emit `Triple24 kov_make_triple24(int64_t a, int64_t b)` using SysV64 HiddenSret in RDI (`{a, b, a ^ b}`)."""
    # rdi = sret_ptr, rsi = a, rdx = b
    # mov [rdi], rsi       -> 48 89 37
    # mov [rdi+8], rdx     -> 48 89 57 08
    # mov rax, rsi         -> 48 89 f0
    # xor rax, rdx         -> 48 31 d0
    # mov [rdi+16], rax    -> 48 89 47 10
    # mov rax, rdi         -> 48 89 f8
    # ret                  -> c3
    return bytes(
        [
            0x48, 0x89, 0x37,
            0x48, 0x89, 0x57, 0x08,
            0x48, 0x89, 0xF0,
            0x48, 0x31, 0xD0,
            0x48, 0x89, 0x47, 0x10,
            0x48, 0x89, 0xF8,
            0xC3,
        ]
    )


def emit_x86_64_kov_checked_add_i64() -> bytes:
    """Emit `int64_t kov_checked_add_i64(int64_t a, int64_t b, int64_t* overflow_out)`."""
    # mov qword ptr [rdx], 0 -> 48 c7 02 00 00 00 00 (7B)
    # mov rax, rdi           -> 48 89 f8             (3B)
    # add rax, rsi           -> 48 01 f0             (3B)
    # jno +8                 -> 71 08                (2B)
    # mov qword ptr [rdx], 1 -> 48 c7 02 01 00 00 00 (7B)
    # ret                    -> c3                   (1B) -> Wait: jno +7 skips 7B mov!
    return bytes(
        [
            0x48, 0xC7, 0x02, 0x00, 0x00, 0x00, 0x00,
            0x48, 0x89, 0xF8,
            0x48, 0x01, 0xF0,
            0x71, 0x07,
            0x48, 0xC7, 0x02, 0x01, 0x00, 0x00, 0x00,
            0xC3,
        ]
    )


def emit_x86_64_leaf_arith_fn(imm_const: int) -> bytes:
    """Emit `int64_t kov_fn_<k>(int64_t x)` -> `(x * 3) + imm_const`."""
    # lea rax, [rdi + rdi*2] -> 48 8d 04 7f
    # add rax, imm32         -> 48 05 <imm32>
    # ret                    -> c3
    return b"\x48\x8d\x04\x7f\x48\x05" + struct.pack("<i", imm_const) + b"\xc3"
