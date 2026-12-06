#!/usr/bin/env python3
"""Locate the complete SDK after setup-kova verifies the release archive."""

import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


def main() -> None:
    kova = Path(os.environ["SETUP_KOVA_PATH"])
    prefix = kova.parent.parent
    if not (prefix / "std").is_dir() or not (prefix / "lib/libkeel_rt.a").is_file():
        # setup-kova currently installs only the root executable. Its verified
        # archive is already cached, including the relocatable package prefix.
        version = os.environ["SETUP_KOVA_VERSION"]
        target = os.environ["SETUP_KOVA_TARGET"]
        digest = os.environ["SETUP_KOVA_DIGEST"]
        if (
            not re.fullmatch(r"\d+\.\d+\.\d+", version)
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

    keelc = prefix / "bin" / ("keelc" + kova.suffix)
    if not (prefix / "std").is_dir() or not (prefix / "lib/libkeel_rt.a").is_file():
        raise SystemExit(f"Incomplete Kova SDK at {prefix}")
    subprocess.run([keelc, "--version"], check=True)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"keelc={keelc.as_posix()}", file=output)


if __name__ == "__main__":
    main()
