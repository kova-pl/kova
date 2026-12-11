"""Precompile battery packages into a target-specific offline SDK overlay."""

import argparse
from contextlib import contextmanager
import errno
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time

from generate_std_capability_index import FILE_LIST, generate, scan_std, signatures_in_module


ROOT = Path(__file__).resolve().parents[1]
TRIPLE = re.compile(r"[A-Za-z0-9_]+(?:-[A-Za-z0-9_.]+){2,}")


def package_entries(root, requested):
    manifest = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    batteries = {
        name: row for name, row in manifest["packages"].items()
        if name.startswith("std.") and row["tier"] != "core"
    }
    sources, modules = scan_std(root, batteries)
    modules = {name: source for name, source in modules.items() if signatures_in_module(source, sources, modules)}
    if requested:
        for name in sorted(set(requested)):
            if name not in modules:
                raise ValueError(f"no battery package entry for {name!r}")
            yield name, modules[name]
        return

    # Select the canonical import for each declared package. Split modules
    # without a matching entry use the source file that imports the other
    # members, then the shortest import path for that entry.
    entries = {}
    for name, source in modules.items():
        declared, _, imports = sources[source]
        rank = (declared != name, name.count("."), -len(imports), name)
        if declared not in entries or rank < entries[declared][0]:
            entries[declared] = (rank, name, source)
    for _, name, source in sorted(entries.values(), key=lambda entry: entry[1]):
        yield name, source


def invoke(command, root, env, log_path, output=None):
    with log_path.open("wb") as log:
        if output:
            with output.open("wb") as stream:
                status = subprocess.run(command, cwd=root, env=env, stdout=stream, stderr=log).returncode
        else:
            status = subprocess.run(command, cwd=root, env=env, stdout=log, stderr=log).returncode
    if status:
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        raise RuntimeError(f"{' '.join(map(str, command))} failed ({status})\n" + "\n".join(tail))


def precompile(args, root, staging):
    env = {
        **os.environ, "KEEL_SOURCE_ROOT": str(root), "KOVA_STD_DIR": str(root / "std"),
        "KEEL_STD_DIR": str(root / "std"), "KEEL_NO_CACHE": "1",
    }
    env.pop("KEEL_INSTALLED_ROOT", None)
    cache = staging / "std" / "cache" / args.target
    cache.mkdir(parents=True)
    log = staging / "tool.log"
    obj = staging / "package.o"
    ir = staging / "package.ll"
    wasm = args.target.startswith(("wasm32-", "wasm64-"))
    packages = {}
    for name, relative in package_entries(root, args.package):
        metadata = cache / "bmeta" / relative.with_suffix(".bmeta")
        library = cache / "lib" / f"lib{name}.a"
        metadata.parent.mkdir(parents=True, exist_ok=True)
        library.parent.mkdir(parents=True, exist_ok=True)
        source = root / relative
        options = [source, f"--target={args.target}", "--opt=0", "--backend=llvm"]
        if wasm:
            invoke([args.kova, "check", *options, "--emit-bmeta"], root, env, log, metadata)
            invoke([args.kova, "check", *options, "--emit-llvm"], root, env, log, ir)
            invoke([
                args.clang, f"--target={args.target}", "-O0", "-ffunction-sections",
                "-fdata-sections", "-Wno-override-module", "-c", ir, "-o", obj,
            ], root, env, log)
        else:
            # The native LLVM object path enables function/data sections on
            # ELF and COFF. Mach-O uses subsections via symbols for dead strip.
            invoke([
                args.kova, "build", *options, "--emit-obj", "--emit-bmeta", "-o", obj,
            ], root, env, log, metadata)
        document = json.loads(metadata.read_text(encoding="utf-8"))
        if document.get("version") != 1 or not document.get("fingerprint"):
            raise ValueError(f"invalid metadata emitted for {name}")
        invoke([args.ar, "rcsD", library, obj], root, env, log)
        row = {
            "bmeta": metadata.relative_to(cache).as_posix(),
            "archive": library.relative_to(cache).as_posix(),
        }
        companion = metadata.with_suffix(".comptime")
        if companion.is_file():
            row["comptime"] = companion.relative_to(cache).as_posix()
        packages[name] = row
    (cache / "packages.json").write_text(
        json.dumps({"target": args.target, "packages": packages}, indent=2) + "\n",
        encoding="utf-8", newline="\n",
    )
    return cache, len(packages)


def write_archive(output, cache, index, triple):
    files = [
        (f"std/cache/{triple}/{file.relative_to(cache).as_posix()}", file)
        for file in cache.rglob("*") if file.is_file()
    ]
    files.extend(
        (f"index/{name}", index / name)
        for name in (index / FILE_LIST).read_text(encoding="ascii").splitlines()
    )
    with output.open("wb") as stream, gzip.GzipFile(fileobj=stream, filename="", mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            for name, path in sorted(files):
                info = tarfile.TarInfo(name)
                info.size = path.stat().st_size
                info.mode = 0o644
                with path.open("rb") as contents:
                    archive.addfile(info, contents)


@contextmanager
def publication_lock(path):
    # Leave the lock file in place so waiters always lock the same inode.
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def publish(cache, archive, final_cache, final_archive):
    previous = archive.with_name("previous")
    with publication_lock(final_cache.parent / f".{final_cache.name}.lock"):
        if final_cache.exists():
            final_cache.rename(previous)
        try:
            cache.rename(final_cache)
            archive.replace(final_archive)
        except OSError:
            if final_cache.exists():
                final_cache.rename(cache)
            if previous.exists():
                previous.rename(final_cache)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, required=True, help="SDK overlay output directory")
    parser.add_argument("--target", required=True)
    parser.add_argument("--kova", type=Path, required=True)
    parser.add_argument("--ar", default="llvm-ar")
    parser.add_argument("--clang", default="clang")
    parser.add_argument("--index", type=Path, help="use an already generated offline index")
    parser.add_argument("--package", action="append", default=[], help="precompile a specific battery package")
    args = parser.parse_args()
    if not TRIPLE.fullmatch(args.target):
        parser.error("expected a target triple")
    root = args.root.resolve()
    args.kova = args.kova.resolve()
    output = args.out.resolve()
    final_cache = output / "std" / "cache" / args.target
    final_cache.parent.mkdir(parents=True, exist_ok=True)
    archive_name = f"kova-std-{args.target}.tar.gz"
    try:
        with tempfile.TemporaryDirectory(prefix=".kova-std-", dir=output) as directory:
            staging = Path(directory)
            cache, count = precompile(args, root, staging)
            index = args.index
            if index is None:
                index = staging / "index"
                generate(root, index)
            archive = staging / archive_name
            write_archive(archive, cache, index, args.target)
            publish(cache, archive, final_cache, output / archive_name)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Precompiled {count} std battery packages for {args.target}")


if __name__ == "__main__":
    main()
