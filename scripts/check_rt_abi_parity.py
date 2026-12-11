#!/usr/bin/env python3
"""Compare defined external linker symbols and count physical runtime source lines."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


MACHO_MAGIC = {bytes.fromhex(value) for value in ("feedface", "feedfacf", "cefaedfe", "cffaedfe")}
COFF_MACHINES = {b"\x4c\x01": "coff-x86", b"\x64\x86": "coff", b"\x64\xaa": "coff"}
DEFINED_NM_TYPES = frozenset("ABCDGIRSTVWiu")
MANIFEST_KEYS = ("allow_missing", "allow_extra")
ROOT = Path(__file__).resolve().parents[1]


def object_format(path):
    """Read object magic, skipping archive indexes and BSD extended names."""
    with path.open("rb") as stream:
        magic = stream.read(8)
        if magic == b"!<arch>\n":
            while header := stream.read(60):
                if len(header) != 60 or header[58:60] != b"`\n":
                    raise ValueError(f"invalid archive header in {path}")
                member = header[:16].rstrip()
                size = int(header[48:58])
                next_member = stream.tell() + size + (size % 2)
                if member.startswith(b"#1/"):
                    member = stream.read(int(member[3:])).rstrip(b"\0")
                if member not in (b"/", b"//", b"/SYM64/") and not member.startswith(b"__.SYMDEF"):
                    magic = stream.read(8)
                    if magic[:4] != b"\0\0\xff\xff" or magic[6:8] in COFF_MACHINES:
                        break
                stream.seek(next_member)
        if magic[:4] in MACHO_MAGIC or magic[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            return "macho"
        machine = magic[6:8] if magic[:4] == b"\0\0\xff\xff" else magic[:2]
        return COFF_MACHINES.get(machine, "")


def normalize(symbol, fmt):
    if fmt == "macho":
        return symbol.removeprefix("_")
    if fmt.startswith("coff"):
        symbol = re.sub(r"@@\d+$", "", symbol)
        if fmt == "coff-x86":
            symbol = re.sub(r"@\d+$", "", symbol)
            if not symbol.startswith("__imp_"):
                symbol = symbol.removeprefix("_").removeprefix("@")
    return symbol


def nm_definitions(output):
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[1] in DEFINED_NM_TYPES:
            yield fields[0]


def dumpbin_definitions(output):
    for line in output.splitlines():
        description, separator, name = line.partition("|")
        fields = description.split()
        if (separator and len(fields) >= 4 and fields[-1] == "External"
                and (fields[2] != "UNDEF" or int(fields[1], 16) != 0)):
            yield name.strip()


def read_symbols(path, commands):
    fmt = object_format(path)
    failures = []
    for command, options, parse in commands:
        result = subprocess.run([command, *options, str(path.resolve())],
                                capture_output=True, text=True, errors="replace",
                                env={**os.environ, "LC_ALL": "C"})
        if result.returncode == 0:
            return {normalize(symbol, fmt) for symbol in parse(result.stdout)}
        failures.append(f"{Path(command).name}: {result.stderr.strip() or result.stdout.strip()}")
    raise ValueError(f"cannot read symbols from {path}: " + "\n".join(failures))


def read_manifest(path):
    if path is None:
        return {}
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.keys() - set(MANIFEST_KEYS):
        raise ValueError("manifest must be an object with allow_missing and/or allow_extra lists")
    for key, names in manifest.items():
        if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
            raise ValueError(f"manifest {key} must be a list of nonempty symbol names")
    return manifest


def audit_runtime_loc(root):
    groups = {
        "C sources": sorted(root.glob("runtime/native/*.c")),
        "C headers": sorted([*root.glob("runtime/native/*.h"), *root.glob("runtime/abi/include/keel/runtime/*.h")]),
        "Kova sources": sorted(root.glob("runtime/**/*.kova")),
    }
    totals = {}
    for label, paths in groups.items():
        total = 0
        for path in paths:
            content = path.read_bytes()
            lines = content.count(b"\n") + int(bool(content) and not content.endswith(b"\n"))
            print(f"{lines:7d}  {path.relative_to(root).as_posix()}")
            total += lines
        totals[label] = total
        print(f"{total:7d}  {label} total")
    print(f"{totals['C sources'] + totals['C headers']:7d}  C runtime total")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-obj", type=Path, nargs="+", action="extend", default=[])
    parser.add_argument("--candidate-obj", type=Path, nargs="+", action="extend", default=[])
    parser.add_argument("--allow-missing", action="append", default=[])
    parser.add_argument("--allow-extra", action="append", default=[])
    parser.add_argument("--strict-extra", action="store_true", help="fail on unexpected extra symbols")
    parser.add_argument("--manifest", type=Path, help="JSON lists allow_missing and allow_extra")
    parser.add_argument("--audit-runtime-loc", action="store_true",
                        help="print per-file physical source lines, including comments and blank lines")
    args = parser.parse_args(argv)
    if args.audit_runtime_loc:
        if any((args.baseline_obj, args.candidate_obj, args.allow_missing, args.allow_extra, args.strict_extra, args.manifest)):
            parser.error("--audit-runtime-loc is a standalone mode")
        audit_runtime_loc(ROOT)
        return 0
    if not args.baseline_obj or not args.candidate_obj:
        parser.error("both --baseline-obj and --candidate-obj are required")

    commands = []
    for name in ("llvm-nm", "nm", "dumpbin"):
        if command := shutil.which(name):
            options, parse = (("/nologo", "/symbols"), dumpbin_definitions) if name == "dumpbin" else (
                ("-P", "-g"), nm_definitions)
            commands.append((command, options, parse))
    if not commands:
        parser.error("install llvm-nm, nm or dumpbin to inspect native symbols")
    try:
        manifest = read_manifest(args.manifest)
        baseline = set().union(*(read_symbols(path, commands) for path in args.baseline_obj))
        candidate = set().union(*(read_symbols(path, commands) for path in args.candidate_obj))
    except (OSError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")

    missing = baseline - candidate - set(args.allow_missing) - set(manifest.get("allow_missing", []))
    extra = candidate - baseline - set(args.allow_extra) - set(manifest.get("allow_extra", []))
    for label, symbols in (("Missing", missing), ("Extra", extra)):
        for name in sorted(symbols):
            print(f"{label}: {name}")
    failed = bool(missing or (args.strict_extra and extra))
    if not failed:
        print(f"ABI parity passed ({len(baseline)} baseline, {len(candidate)} candidate symbols)")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
