#!/usr/bin/env python3
"""Build a Clang compiler executable with instrumentation PGO and ThinLTO ExtTSP.

Pass the same Clang inputs and common flags for both builds. Each --train file
is run once as a separate workload, with "check" as the default subcommand.
Holdout files are reserved for evaluation outside this driver.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence


EXT_TSP = "-enable-ext-tsp-block-placement=1"
# These flags go to the linker's ThinLTO backend, which places the blocks.
LINKERS = {
    "lld-elf": ("-fuse-ld=lld", "-Wl,--mllvm=" + EXT_TSP),
    "lld-macho": ("-fuse-ld=lld", "-Wl,-mllvm," + EXT_TSP),
    "gold": ("-fuse-ld=gold", "-Wl,-plugin-opt=" + EXT_TSP),
}
DEFAULT_LINKER = "lld-macho" if sys.platform == "darwin" else "lld-elf"


def _regular_files(paths: Sequence[Path]) -> dict[tuple[int, int], Path]:
    files = {}
    for path in sorted({path.resolve(strict=True) for path in paths}):
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"corpus input must be a regular file: {path}")
        files.setdefault((info.st_dev, info.st_ino), path)
    return files


def _find_profdata(clang: str, requested: str | None) -> str | None:
    if requested is not None:
        return shutil.which(requested)
    compiler = Path(clang)
    version = re.search(r"-(\d+)$", compiler.name)
    names = ("llvm-profdata",)
    if version:
        names = (f"llvm-profdata-{version[1]}", *names)
    # Prefer the compiler's toolchain over an unrelated version on PATH.
    for directory in (compiler.parent, compiler.resolve().parent):
        for name in names:
            tool = shutil.which(directory / name)
            if tool:
                return tool
    for name in names:
        tool = shutil.which(name)
        if tool:
            return tool
    return None


def build_compiler(
    sources: Sequence[Path],
    output: Path,
    train: Sequence[Path],
    holdout: Sequence[Path],
    *,
    clang: str = "clang",
    profdata: str | None = None,
    linker: str = DEFAULT_LINKER,
    flags: Sequence[str] = (),
    train_args: Sequence[str] = ("check",),
) -> bool:
    """Publish the compiler executable and return whether training was used."""
    if not sources or not train or not holdout:
        raise ValueError("build inputs and both corpus splits must be nonempty")
    if linker not in LINKERS:
        raise ValueError(f"unsupported linker: {linker}")
    compiler = shutil.which(clang)
    if compiler is None:
        raise ValueError(f"Clang executable not found: {clang}")

    training = _regular_files(train)
    evaluation = _regular_files(holdout)
    for identity, path in training.items():
        if identity in evaluation:
            raise ValueError(f"training and holdout overlap: {path} and {evaluation[identity]}")

    source_paths = [path.resolve(strict=True) for path in sources]
    output = output.absolute()
    if output.exists():
        info = output.stat()
        identity = (info.st_dev, info.st_ino)
        if identity in training or identity in evaluation or any(
            output.samefile(path) for path in source_paths
        ):
            raise ValueError(f"output would overwrite a build or corpus input: {output}")

    merger = _find_profdata(compiler, profdata)
    linker_flag, layout_flag = LINKERS[linker]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="compiler-pgo-") as temp:
        work = Path(temp)
        instrumented = work / "instrumented"
        release = work / "release"
        base = [compiler, *map(str, source_paths), *flags, linker_flag]
        release_flags = ["-O3", "-flto=thin"]
        if merger:
            subprocess.run(
                [*base, "-O2", "-fprofile-instr-generate", "-o", str(instrumented)],
                check=True,
            )
            raw_profiles = []
            for index, path in enumerate(training.values()):
                prefix = f"train-{index}-"
                env = {**os.environ, "LLVM_PROFILE_FILE": str(work / (prefix + "%m-%p.profraw"))}
                subprocess.run([str(instrumented), *train_args, str(path)], check=True, env=env)
                profiles = sorted(work.glob(prefix + "*.profraw"))
                if not profiles:
                    raise ValueError(f"training produced no LLVM profile for {path}")
                raw_profiles.extend(map(str, profiles))

            indexed = work / "train.profdata"
            subprocess.run([merger, "merge", "-o", str(indexed), *raw_profiles], check=True)
            if not indexed.is_file() or indexed.stat().st_size == 0:
                raise ValueError("llvm-profdata did not produce an indexed profile")
            release_flags.extend((
                f"-fprofile-instr-use={indexed}",
                "-Wno-profile-instr-unprofiled",
                "-ffunction-sections",
                layout_flag,
            ))

        subprocess.run([*base, *release_flags, "-o", str(release)], check=True)
        # Keep the build and profile paths independent of the output name.
        # Stage on the destination filesystem so publication is atomic.
        with tempfile.TemporaryDirectory(prefix=".compiler-pgo-", dir=output.parent) as staging:
            staged = Path(staging) / "release"
            shutil.copy2(release, staged)
            staged.replace(output)
    return merger is not None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", metavar="SOURCE", nargs="+", type=Path, help="Clang build inputs")
    parser.add_argument("-o", "--output", type=Path, required=True)
    parser.add_argument("--train", action="append", type=Path, required=True, help="training file, repeatable")
    parser.add_argument("--holdout", action="append", type=Path, required=True, help="held-out file, repeatable")
    parser.add_argument("--clang", default="clang", help="Clang driver executable")
    parser.add_argument("--profdata", help="llvm-profdata executable, normally detected next to Clang or on PATH")
    parser.add_argument("--linker", choices=LINKERS, default=DEFAULT_LINKER)
    parser.add_argument("--flag", action="append", default=[], help="common Clang flag, repeatable (e.g. --flag=-Wall)")
    parser.add_argument("--train-arg", action="append", help="argument before each training file, repeatable (default: check)")
    args = parser.parse_args(argv)

    try:
        profiled = build_compiler(
            args.sources, args.output, args.train, args.holdout,
            clang=args.clang, profdata=args.profdata, linker=args.linker, flags=args.flag,
            train_args=("check",) if args.train_arg is None else args.train_arg,
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    mode = "PGO, ThinLTO and ExtTSP" if profiled else "plain ThinLTO (llvm-profdata unavailable)"
    print(f"Built {args.output} with {mode}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
