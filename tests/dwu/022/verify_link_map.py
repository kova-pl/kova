#!/usr/bin/env python3
"""Reject foreign LLVM target families and monolithic LLVM in a Release map."""

import argparse
from pathlib import Path
import re


def verify(text, allowed, known):
    if not text.strip():
        raise ValueError("empty Release link map")
    # Only the COFF Lib:Object column uses extensionless library names.
    # ELF symbols and Mach-O literal strings can also contain "LLVM:".
    coff_libraries = set(re.findall(
        r"^[ \t]*[0-9a-fA-F]+:[0-9a-fA-F]+[ \t]+\S+[ \t]+[0-9a-fA-F]+"
        r"(?:[ \t]+[fi])*[ \t]+(?:lib)?(LLVM[\w.-]*):[^:\s][^\r\n]*$",
        text, re.MULTILINE,
    ))
    if (re.search(r"(?:lib)?LLVM(?:[-.][\d.]+)?\.(?:a|lib|dylib|so|dll)\b", text)
            or any(re.fullmatch(r"LLVM(?:[-.][\d.]+)?", lib) for lib in coff_libraries)):
        raise ValueError("monolithic LLVM is present in the Release link map")
    if re.search(r"(?:lib)?(?:LLVM|lld)\w*(?:[-.][\d.]+)?\.(?:dylib|so|dll)\b", text):
        raise ValueError("shared LLVM/LLD is present in the Release link map")
    libraries = set(re.findall(r"(?:lib)?LLVM(\w+)\.(?:a|lib)\b", text))
    libraries.update(lib.removeprefix("LLVM") for lib in coff_libraries)
    observed = set()
    for library in libraries:
        for family in known:
            if library.startswith(family):
                observed.add(family)
    foreign = observed - allowed
    if foreign:
        raise ValueError(f"foreign LLVM target families: {', '.join(sorted(foreign))}")
    missing = {family for family in allowed if family + "CodeGen" not in libraries}
    if missing:
        raise ValueError(f"missing LLVM target code generators: {', '.join(sorted(missing))}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("map", type=Path)
    parser.add_argument("--allowed", required=True)
    parser.add_argument("--known", required=True)
    args = parser.parse_args()
    allowed = set(args.allowed.split(","))
    known = set(args.known.split(","))
    if not allowed <= known or "WebAssembly" not in allowed:
        parser.exit(1, "invalid LLVM target-family inventory\n")
    try:
        verify(args.map.read_text(encoding="utf-8"), allowed, known)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{args.map}: {error}\n")
    print("Release link map contains only " + ", ".join(sorted(allowed)))


if __name__ == "__main__":
    main()
