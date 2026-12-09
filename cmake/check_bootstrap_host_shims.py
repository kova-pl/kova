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


def archive_symbols(path):
    with path.open("rb") as archive:
        if archive.read(8) != b"!<arch>\n":
            return
        header = archive.read(60)
        size_field = header[48:58].strip()
        if header[58:] != b"`\n" or not size_field.isdigit():
            return
        size = int(size_field)
        if size > os.fstat(archive.fileno()).st_size - archive.tell():
            return
        name = header[:16].rstrip()
        # BSD archives can store the index member name in an extended header.
        if name.startswith(b"#1/"):
            if not name[3:].isdigit() or int(name[3:]) > size:
                return
            name_size = int(name[3:])
            name = archive.read(name_size).rstrip(b"\0")
            size -= name_size
        if name in (b"/", b"/SYM64/"):
            # GNU and the first COFF linker member use big-endian file offsets.
            width = 8 if name == b"/SYM64/" else 4
            count = int.from_bytes(archive.read(width), "big")
            strings_size = size - width * (count + 1)
            if 0 < count <= strings_size:
                archive.seek(width * count, os.SEEK_CUR)
                yield from archive.read(strings_size).split(b"\0", count)[:count]
        elif name in (b"__.SYMDEF", b"__.SYMDEF SORTED", b"__.SYMDEF_64", b"__.SYMDEF_64 SORTED"):
            width = 8 if b"_64" in name else 4
            index = archive.read(size)
            for byteorder in ("little", "big"):
                yield from bsd_symbols(index, width, byteorder)


def main(paths):
    missing = HOST_SHIMS.copy()
    for path in dict.fromkeys(paths):
        # Mach-O prefixes C symbols with an underscore. Archive indexes only list definitions.
        missing.difference_update(symbol.removeprefix(b"_") for symbol in archive_symbols(Path(path)))
        if not missing:
            return 0
    print(", ".join(symbol.decode("ascii") for symbol in sorted(missing)))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
