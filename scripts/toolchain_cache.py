#!/usr/bin/env python3
"""Verify and atomically publish CMake's content-addressed toolchain artifacts."""

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def receipt(artifact, key):
    if not artifact.is_file() or artifact.stat().st_size == 0:
        raise ValueError(f"missing or empty toolchain artifact: {artifact}")
    return {"key": key, "artifact": artifact.name, "sha256": sha256(artifact)}


def check(artifact):
    metadata = artifact.parent / "metadata.json"
    if json.loads(metadata.read_text(encoding="utf-8")) != receipt(artifact, artifact.parent.name):
        raise ValueError(f"toolchain cache receipt mismatch: {metadata}")


def check_inputs(manifest, key):
    expected_key, *inputs = manifest.read_text(encoding="utf-8").splitlines()
    if expected_key != key:
        raise ValueError(f"toolchain cache key changed during build: {manifest}")
    for entry in inputs:
        expected, filename = entry.split("\t", 1)
        if sha256(Path(filename)) != expected:
            raise ValueError(f"toolchain cache input changed during build: {filename}")


def publish(artifact, source, manifest):
    entry = artifact.parent
    entry.parent.mkdir(parents=True, exist_ok=True)
    check_inputs(manifest, entry.name)
    if entry.exists():
        check(artifact)
        return
    with tempfile.TemporaryDirectory(
        dir=entry.parent, prefix=f".{entry.name}.{os.getpid()}.", ignore_cleanup_errors=(os.name == "nt")
    ) as staging:
        staging = Path(staging)
        staged = staging / artifact.name
        shutil.copy2(source, staged)
        metadata = receipt(staged, entry.name)
        (staging / "metadata.json").write_text(json.dumps(metadata) + "\n", encoding="utf-8")
        check_inputs(manifest, entry.name)
        try:
            staging.rename(entry)
        except OSError as error:
            # A concurrent publisher installed a complete directory first.
            if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            check(artifact)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("check").add_argument("artifact", type=Path)
    publisher = commands.add_parser("publish")
    for argument in ("artifact", "source", "manifest"):
        publisher.add_argument(argument, type=Path)
    args = parser.parse_args()
    try:
        if args.action == "check":
            check(args.artifact)
        else:
            publish(args.artifact, args.source, args.manifest)
    except (OSError, ValueError) as error:
        parser.exit(1, f"toolchain cache: {error}\n")


if __name__ == "__main__":
    main()
