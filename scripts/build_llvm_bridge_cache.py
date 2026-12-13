#!/usr/bin/env python3
"""Build or restore a self-contained LLVM bridge ar archive on macOS and Linux.

Pass the compiler command as a JSON array. It runs from a read-only snapshot
root containing the bridge directory and its runtime relocator header, with
{output} replaced by a private artifact path. Use paths relative to that root
for bridge inputs (including -Iruntime/native) and absolute paths for files
outside the snapshot. The command template is hashed along
with the supplied target, toolchain identities and effective build options.
Include relevant environment settings and external dependencies in those objects.

A successful run prints the cache key. A damaged entry stops the build with
an error and must be removed before retrying. On failure any existing output
is left intact.
"""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from check_cpp_loc_guard import (
    BRIDGE_DIR, HOTPATCH_RELOC_HEADER, ROOT, bridge_cache_key, raise_walk_error,
)


ENTRY_SCHEMA = "keel-llvm-bridge-artifact-v1"
ARTIFACT = "artifact"
METADATA = "metadata.json"
ARCHIVE_MAGIC = b"!<arch>\n"
ARCHIVE_HEADER_SIZE = 60
OUTPUT_LOCKS = ".llvm-bridge-locks"


def artifact_digest(artifact, destination=None):
    info = artifact.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        raise ValueError(f"expected a nonempty regular bridge artifact: {artifact}")
    digest = hashlib.sha256()
    with artifact.open("rb") as source:
        def read_block(size):
            block = source.read(size)
            digest.update(block)
            if destination is not None:
                destination.write(block)
            return block

        if read_block(len(ARCHIVE_MAGIC)) != ARCHIVE_MAGIC:
            raise ValueError(f"expected a self-contained ar archive: {artifact}")
        while header := read_block(ARCHIVE_HEADER_SIZE):
            name = header[:16].rstrip(b" ")
            if len(header) != ARCHIVE_HEADER_SIZE or header[-2:] != b"`\n" or not name:
                raise ValueError(f"invalid ar member header: {artifact}")
            size_field = header[48:58].rstrip(b" ")
            if not size_field.isdigit():
                raise ValueError(f"invalid ar member size: {artifact}")
            size = int(size_field)
            if name.startswith(b"#1/"):
                # BSD archives include the extended name in the member size.
                name_size = name[3:]
                if not name_size.isdigit() or not 0 < int(name_size) <= size:
                    raise ValueError(f"invalid ar extended name length: {artifact}")

            remaining = size
            while remaining:
                count = min(remaining, 1024 * 1024)
                if len(read_block(count)) != count:
                    raise ValueError(f"truncated ar member data: {artifact}")
                remaining -= count
            if size % 2 and read_block(1) != b"\n":
                raise ValueError(f"invalid ar member padding: {artifact}")
    if destination is not None:
        os.fchmod(destination.fileno(), info.st_mode & 0o777)
    return digest.hexdigest()


def snapshot_bridge_inputs(root, snapshot, configuration):
    bridge = root / BRIDGE_DIR
    if bridge.resolve() != bridge:
        raise ValueError(f"bridge directory must not be a symbolic link: {bridge}")

    def copy_regular_file(source, destination):
        if not stat.S_ISREG(os.lstat(source).st_mode):
            raise ValueError(f"bridge input must be a regular file: {source}")
        shutil.copy(source, destination)

    shutil.copytree(bridge, snapshot / BRIDGE_DIR, symlinks=True, copy_function=copy_regular_file)
    relocator = root / HOTPATCH_RELOC_HEADER
    if relocator.exists() or relocator.is_symlink():
        if relocator.resolve() != relocator:
            raise ValueError(f"symbolic link among bridge inputs: {relocator}")
        destination = snapshot / HOTPATCH_RELOC_HEADER
        destination.parent.mkdir(parents=True)
        copy_regular_file(relocator, destination)
    # The fingerprint helper rejects any symlinks copied into the snapshot.
    key = bridge_cache_key(snapshot, **configuration)
    for directory, _, files in os.walk(snapshot, topdown=False, onerror=raise_walk_error):
        for name in [*files, "."]:
            path = Path(directory, name)
            path.chmod(stat.S_IMODE(path.stat().st_mode) & ~0o222)
    return key


def publish_entry(cache, entry, root, snapshot, key, configuration, command):
    with tempfile.TemporaryDirectory(dir=cache, prefix=f".{key}.") as directory:
        staging = Path(directory)
        artifact = staging / ARTIFACT
        subprocess.run(
            [arg.replace("{output}", str(artifact)) for arg in command],
            cwd=snapshot, stdout=sys.stderr, check=True,
        )
        digest = artifact_digest(artifact)
        if bridge_cache_key(root, **configuration) != key:
            raise ValueError("bridge inputs changed during compilation")

        metadata = {"schema": ENTRY_SCHEMA, "key": key, "sha256": digest}
        with (staging / METADATA).open("x", encoding="utf-8") as stream:
            json.dump(metadata, stream, sort_keys=True)
        staging.rename(entry)


def install_entry(entry, output, root, key, configuration):
    metadata_path = entry / METADATA
    try:
        if not stat.S_ISREG(metadata_path.lstat().st_mode):
            raise ValueError("expected a regular metadata file")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        if (
            not isinstance(metadata, dict)
            or metadata.keys() != {"schema", "key", "sha256"}
            or metadata["schema"] != ENTRY_SCHEMA
            or metadata["key"] != key
        ):
            raise ValueError("unexpected metadata fields, schema or cache key")
    except (OSError, ValueError) as error:
        raise ValueError(f"invalid bridge cache metadata at {metadata_path}: {error}") from error

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".llvm-bridge-") as directory:
        staging = Path(directory) / ARTIFACT
        with staging.open("wb") as destination:
            digest = artifact_digest(entry / ARTIFACT, destination)
            if digest != metadata["sha256"]:
                raise ValueError(f"bridge cache SHA-256 mismatch: {entry / ARTIFACT}")
        locks = output.parent / OUTPUT_LOCKS
        locks.mkdir(exist_ok=True)
        if locks.is_symlink():
            raise ValueError(f"output lock directory must not be a symbolic link: {locks}")
        # Keep the lock inode stable across artifact replacements and cache keys.
        with (locks / output.name).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if bridge_cache_key(root, **configuration) != key:
                raise ValueError("bridge inputs changed before installation")
            staging.replace(output)


def build_or_restore(root, cache, output, *, target, toolchain, build_options, command):
    if not isinstance(build_options, dict):
        raise ValueError("build options must be a JSON object")
    if (
        not isinstance(command, list) or not command
        or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
        or not command[0] or not any("{output}" in arg for arg in command[1:])
    ):
        raise ValueError("command must be a JSON argv array with an {output} argument")

    root = root.resolve()
    cache = cache.resolve()
    resolved_output = output.parent.resolve() / output.name
    if OUTPUT_LOCKS in map(str.casefold, (*output.parts, *resolved_output.parts)):
        raise ValueError(f"output path uses the reserved {OUTPUT_LOCKS} name: {output}")
    output = resolved_output
    bridge = root / BRIDGE_DIR
    if cache.is_relative_to(bridge) or output.is_relative_to(bridge):
        raise ValueError("cache and output must be outside the bridge inputs")
    if output.is_relative_to(cache):
        raise ValueError("output must be outside the cache directory")

    configuration = {
        "target": target,
        "toolchain": toolchain,
        "build_options": {"options": build_options, "command": command},
    }
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache, prefix=".bridge-inputs-") as directory:
        snapshot = Path(directory)
        key = snapshot_bridge_inputs(root, snapshot, configuration)
        entry = cache / key
        # Keep the lock file so waiters always lock the same inode.
        with (cache / f"{key}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if bridge_cache_key(root, **configuration) != key:
                raise ValueError("bridge inputs changed while acquiring cache lock")
            try:
                mode = entry.lstat().st_mode
            except FileNotFoundError:
                publish_entry(cache, entry, root, snapshot, key, configuration, command)
            else:
                if not stat.S_ISDIR(mode):
                    raise ValueError(f"expected a bridge cache entry directory: {entry}")
            install_entry(entry, output, root, key, configuration)
    return key


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository source root")
    parser.add_argument("--cache-dir", type=Path, required=True, help="bridge cache directory")
    parser.add_argument("--output", type=Path, required=True, help="destination artifact path")
    parser.add_argument("--target", required=True, help="resolved target triple")
    parser.add_argument("--toolchain", required=True, help="toolchain identities as a JSON object")
    parser.add_argument("--build-options", required=True, help="effective build options as a JSON object")
    parser.add_argument("--command", required=True, help="compiler argv as a JSON array with {output}")
    args = parser.parse_args(argv)

    try:
        key = build_or_restore(
            args.root, args.cache_dir, args.output, target=args.target,
            toolchain=json.loads(args.toolchain), build_options=json.loads(args.build_options),
            command=json.loads(args.command),
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
