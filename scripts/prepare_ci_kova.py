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


def _find_rt_lib(prefix: Path) -> Path | None:
    for name in ("libkova_rt.a", "libkeel_rt.a"):
        candidate = prefix / "lib" / name
        if candidate.is_file():
            return candidate
    return None


def main() -> None:
    setup_kova = Path(os.environ["SETUP_KOVA_PATH"])
    prefix = setup_kova.parent.parent if setup_kova.parent.name == "bin" else setup_kova.parent
    if not (prefix / "std").is_dir() or _find_rt_lib(prefix) is None:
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
    rt_lib = _find_rt_lib(prefix)
    if not kova.is_file() or not (prefix / "std").is_dir() or rt_lib is None:
        raise SystemExit(f"Incomplete Kova SDK at {prefix}")
    subprocess.run([kova, "--version"], check=True)
    # --version skips LLVM initialization, which can abort on newer macOS hosts.
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "probe.kova"
        source.write_text("package probe\n\npub fn main() -> i64 {\n    return 0\n}\n", encoding="utf-8")
        executable = Path(tmp) / ("probe" + kova.suffix)
        env = dict(os.environ, KEEL_STD_DIR=str(prefix / "std"), KOVA_STD_DIR=str(prefix / "std"),
                   KOVA_RT_LIB=str(rt_lib), KEEL_RT_LIB=str(rt_lib), KEEL_NO_CACHE="1",
                   KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0")
        try:
            subprocess.run([kova, "build", source, "-o", executable], env=env, check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            raise SystemExit(
                f"Prebuilt Stage-0 compiler cannot compile on this host OS ({error}). "
                "CI will fall back to seed bootstrap."
            ) from error
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"kova={kova.as_posix()}", file=output)


if __name__ == "__main__":
    main()
