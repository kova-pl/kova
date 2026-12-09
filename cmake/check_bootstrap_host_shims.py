"""Check that the linker indexes of prebuilt archives define the Stage-1 host shims."""

import os
from pathlib import Path
import sys


# Compiler-facing declarations in runtime/abi/include/keel/runtime/rt_host_os.h.
HOST_SHIMS = {
    b"keel_host_clonefile",
    b"keel_host_file_fileno",
    b"keel_host_fsync",
    b"keel_host_hard_link",
    b"keel_host_lstat_raw",
    b"keel_host_pwrite",
    b"keel_host_sha256",
}

ARCHIVE_MAGICS = (b"!<arch>\n", b"!<thin>\n")
GNU_INDEX_NAMES = (b"/", b"/SYM64/")
MACHO_INDEX_NAMES = (b"__.SYMDEF", b"__.SYMDEF SORTED", b"__.SYMDEF_64", b"__.SYMDEF_64 SORTED")
GNU_INDEX = "gnu"
MACHO_INDEX = "mach-o"


def bsd_symbols(index, width, byteorder):
    def word(offset):
        return int.from_bytes(index[offset:offset + width], byteorder)

    table_size = word(0)
    end = width + table_size
    if table_size % (2 * width) or end + width > len(index):
        return
    strings = index[end + width:end + width + word(end)]
    if len(strings) != word(end):
        return
    for entry in range(width, end, 2 * width):
        offset = word(entry)
        terminator = strings.find(b"\0", offset)
        if terminator != -1:
            yield strings[offset:terminator]


def nul_terminated_symbols(data, count):
    symbols = data.rstrip(b"\0").split(b"\0")
    if len(symbols) != count or not all(symbols):
        return []
    return symbols


def gnu_symbols(index, width):
    if len(index) < width:
        return []
    count = int.from_bytes(index[:width], "big")
    if count == 0:
        return []
    offsets_end = width * (count + 1)
    if offsets_end > len(index):
        return []
    return nul_terminated_symbols(index[offsets_end:], count)


def coff_second_symbols(index):
    if len(index) < 8:
        return []
    members = int.from_bytes(index[:4], "little")
    offsets_end = 4 + 4 * members
    if offsets_end + 4 > len(index):
        return []
    count = int.from_bytes(index[offsets_end:offsets_end + 4], "little")
    if count == 0:
        return []
    names_start = offsets_end + 4 + 2 * count
    if names_start > len(index):
        return []
    return nul_terminated_symbols(index[names_start:], count)


def archive_symbols_with_format(path):
    with path.open("rb") as archive:
        magic = archive.read(8)
        if magic not in ARCHIVE_MAGICS:
            return
        thin = magic == ARCHIVE_MAGICS[1]
        file_size = os.fstat(archive.fileno()).st_size
        gnu_indexes = 0
        while (header := archive.read(60)):
            if len(header) != 60 or header[58:60] != b"`\n":
                return
            size_field = header[48:58].strip()
            if not size_field.isdigit():
                return
            member_size = int(size_field)
            member_start = archive.tell()
            name = header[:16].rstrip()
            member_end = member_start + member_size
            next_member = member_end + member_size % 2
            if name.startswith(b"#1/"):
                if (not name[3:].isdigit() or int(name[3:]) > member_size
                        or member_end > file_size):
                    return
                name_size = int(name[3:])
                name = archive.read(name_size).rstrip(b"\0")
                member_size -= name_size
            data_start = archive.tell()
            if name == b"//":
                archive.seek(next_member)
                continue
            if data_start + member_size > file_size:
                if thin:
                    archive.seek(next_member)
                    continue
                return
            if name in GNU_INDEX_NAMES:
                index = archive.read(member_size)
                if gnu_indexes == 0:
                    width = 8 if name == b"/SYM64/" else 4
                    symbols = gnu_symbols(index, width)
                else:
                    # COFF archives carry a second linker member after the first.
                    symbols = coff_second_symbols(index)
                yield from ((GNU_INDEX, symbol) for symbol in symbols)
                gnu_indexes += 1
            elif name in MACHO_INDEX_NAMES:
                index = archive.read(member_size)
                width = 8 if b"_64" in name else 4
                for byteorder in ("little", "big"):
                    yield from ((MACHO_INDEX, symbol) for symbol in
                                bsd_symbols(index, width, byteorder))
            else:
                # Only linker/string indexes precede archive members.
                return
            archive.seek(next_member)


def archive_symbols(path):
    for _, symbol in archive_symbols_with_format(path):
        yield symbol


def normalize_symbol(symbol, index_format):
    if index_format == MACHO_INDEX:
        return symbol.removeprefix(b"_")
    return symbol


def main(paths):
    missing = HOST_SHIMS.copy()
    for path in dict.fromkeys(paths):
        # Mach-O uses one Darwin C ABI prefix; ELF and x64 COFF names are unprefixed.
        missing.difference_update(
            normalize_symbol(symbol, index_format)
            for index_format, symbol in archive_symbols_with_format(Path(path))
        )
        if not missing:
            return 0
    print(", ".join(symbol.decode("ascii") for symbol in sorted(missing)))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
