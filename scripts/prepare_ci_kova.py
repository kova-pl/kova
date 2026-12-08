#!/usr/bin/env python3
"""Locate the complete SDK after setup-kova verifies the release archive."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


SEMVER_CORE = r"(?:0|[1-9][0-9]*)"
PRERELEASE_ID = rf"(?:{SEMVER_CORE}|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
RELEASE_VERSION = re.compile(
    rf"{SEMVER_CORE}\.{SEMVER_CORE}\.{SEMVER_CORE}(?:-{PRERELEASE_ID}(?:\.{PRERELEASE_ID})*)?"
)


def main() -> None:
    setup_kova = Path(os.environ["SETUP_KOVA_PATH"])
    prefix = setup_kova.parent.parent if setup_kova.parent.name == "bin" else setup_kova.parent
    if not (prefix / "std").is_dir() or not (prefix / "lib/libkeel_rt.a").is_file():
        version = os.environ["SETUP_KOVA_VERSION"]
        target = os.environ["SETUP_KOVA_TARGET"]
        digest = os.environ["SETUP_KOVA_DIGEST"]
        if (
            not RELEASE_VERSION.fullmatch(version)
            or target not in {"linux-x86_64", "linux-aarch64", "macos-arm64", "windows-x86_64"}
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise SystemExit("Unexpected setup-kova release metadata")
        extension = "zip" if target == "windows-x86_64" else "tar.gz"
        cache = Path(os.environ.get("KOVA_CACHE_DIR") or os.environ["RUNNER_TOOL_CACHE"])
        archive = cache / ".kova-cache/archives" / f"kova-v1-{target}-{version}-{digest}.{extension}"
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise SystemExit("Cached Kova release archive digest mismatch")

        destination = Path(tempfile.mkdtemp(prefix="kova-sdk-", dir=os.environ["RUNNER_TEMP"]))
        prefix = destination / f"kova-v{version}-{target}"
        if extension == "zip":
            shutil.unpack_archive(archive, destination)
        else:
            shutil.unpack_archive(archive, destination, filter="data")

    kova = prefix / "bin" / ("kova" + setup_kova.suffix)
    if not kova.is_file() or not (prefix / "std").is_dir() or not (prefix / "lib/libkeel_rt.a").is_file():
        raise SystemExit(f"Incomplete Kova SDK at {prefix}")
    subprocess.run([kova, "--version"], check=True)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"kova={kova.as_posix()}", file=output)


if __name__ == "__main__":
    main()
