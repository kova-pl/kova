"""Retarget a compiler depfile and resolve harness copies to checkout sources."""

import argparse
import os
from pathlib import Path
import re
import zipfile


ROOT = Path(__file__).resolve().parents[1]
# kova emits one rule and escapes spaces and backslashes at token boundaries.
PREREQUISITE = re.compile(r"(?:\\.|[^\\ \n])+")


def escape_path(path):
    escaped = []
    backslashes = 0
    for index, char in enumerate(path.as_posix()):
        if char in " \t#" or (char == ":" and not (os.name == "nt" and index == 1)):
            escaped.append("\\" * (backslashes + 1))
        elif char == "$":
            escaped.append("$")
        escaped.append(char)
        backslashes = backslashes + 1 if char == "\\" else 0
    escaped.append("\\" * backslashes)
    return "".join(escaped)


def rewrite_depfile(depfile, output, staged=None, fixtures=()):
    _, separator, inputs = depfile.read_text(encoding="utf-8").partition(": ")
    if not separator:
        raise ValueError(f"expected one nonempty kova depfile rule in {depfile}")
    if not staged:
        # The compiler names the temporary executable even when Ninja tracks
        # the archive saved by --keep-obj.
        depfile.write_bytes(f"{escape_path(output)}: {inputs}".encode("utf-8"))
        return

    prefix = escape_path(staged.resolve()) + "/"
    checkout = escape_path(ROOT) + "/"
    copied_fixtures = {escape_path(Path("compiler") / path.name): escape_path(path)
                       for path in fixtures}
    # Some pinned modules have no checkout equivalent. Track their actual input.
    archive = ROOT / "cmake/stage0_std.zip"
    with zipfile.ZipFile(archive) as pinned:
        for name in pinned.namelist():
            if name.endswith(".kova"):
                copied_fixtures[escape_path(Path(name))] = escape_path(archive)
    prerequisites = set()
    for path in PREREQUISITE.findall(inputs):
        if path.startswith(prefix):
            relative = path[len(prefix):]
            path = copied_fixtures.get(relative, checkout + relative)
        prerequisites.add(path)
    rule = " ".join([f"{escape_path(output)}:", *sorted(prerequisites)])
    depfile.write_bytes(f"{rule}\n".encode("utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("depfile", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--staged", type=Path)
    parser.add_argument("--membership-hash")
    parser.add_argument("fixtures", type=Path, nargs="*")
    args = parser.parse_intermixed_args()
    rewrite_depfile(args.depfile, args.output, args.staged, args.fixtures)


if __name__ == "__main__":
    main()
