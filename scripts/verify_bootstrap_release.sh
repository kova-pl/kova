#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: verify_bootstrap_release.sh --check-package <archive> <SHA256SUMS.txt>

Check one local public release archive against its exact basename in the
checksum list, then check its layout, compiler alias and archive payload.
Supports the public macOS/Linux tar.gz and Windows zip formats. Requires
Python 3. Pass a checksum list from a trusted source. This check is
platform-independent and does not extract or execute the compiler.

The package check returns 0 on success, 1 for invalid or missing artifacts,
and 2 for invalid arguments. Success prints the verified basename. A bootstrap
fixed-point check also needs a matching source checkout: extract the verified
package, run the extracted keelc --version, then configure a fresh release
build with -DKEEL_BOOTSTRAP_FROM_SEED=OFF
-DKEELC_BOOTSTRAP=<absolute-extracted-keelc>, and use verify_bootstrap.sh
(verify_bootstrap.ps1 on Windows) on that build. CMake supplies the build's
backend linker response file for --self-link.
EOF
}

if [[ $# -eq 1 && ( "$1" == -h || "$1" == --help ) ]]; then
    usage
    exit 0
fi
if [[ $# -ne 3 || "$1" != --check-package ]]; then
    usage >&2
    exit 2
fi

if command -v python3 >/dev/null 2>&1; then
    python=(python3)
elif command -v python >/dev/null 2>&1; then
    python=(python)
else
    echo 'error: Python 3 is required' >&2
    exit 1
fi

"${python[@]}" - "$2" "$3" <<'PY'
import gzip
import hashlib
from pathlib import Path
import re
import stat
import sys
import tarfile
import zipfile
import zlib

archive, checksums = map(Path, sys.argv[1:])


def sha256(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def verify_tar_headers(archive, encoding, errors):
    try:
        with gzip.open(archive, "rb") as stream:
            zero_blocks = 0
            while zero_blocks < 2:
                header = stream.read(512)
                if len(header) != 512:
                    raise ValueError("truncated tar header")
                if header == b"\0" * 512:
                    zero_blocks += 1
                    continue
                if zero_blocks:
                    raise ValueError("tar member follows end-of-archive marker")
                try:
                    member = tarfile.TarInfo.frombuf(header, encoding, errors)
                except tarfile.TarError as error:
                    raise ValueError(f"invalid tar header: {error}") from error
                remaining = (member.size + 511) // 512 * 512
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError(
                            f"truncated tar member data: {member.name!r}"
                        )
                    remaining -= len(chunk)
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                if chunk.strip(b"\0"):
                    raise ValueError("non-zero data follows tar end-of-archive marker")
    except (OSError, EOFError, tarfile.TarError, zlib.error) as error:
        raise ValueError(f"could not validate tar structure: {error}") from error


def verify_package():
    match = re.fullmatch(
        r"(keel-v[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.+-]+)?"
        r"-(macos-arm64|linux-x86_64|windows-x86_64))\.(tar\.gz|zip)",
        archive.name,
    )
    if not match:
        raise ValueError(f"invalid archive name: {archive.name}")
    root, platform, extension = match.groups()
    windows = platform == "windows-x86_64"
    if extension != ("zip" if windows else "tar.gz"):
        raise ValueError(f"invalid archive format for {platform}: {extension}")

    records = {}
    with checksums.open(encoding="ascii", newline="") as stream:
        for number, line in enumerate(stream, 1):
            record = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._+-]+)\n", line)
            if not record:
                raise ValueError(f"invalid checksum record on line {number}")
            digest, name = record.groups()
            if name in records:
                raise ValueError(f"duplicate checksum for {name}")
            records[name] = digest
    if archive.name not in records:
        raise ValueError(f"missing checksum for {archive.name}")

    with archive.open("rb") as stream:
        digest = sha256(stream)
    if digest != records[archive.name]:
        raise ValueError(f"SHA-256 mismatch for {archive.name}")

    package = zipfile.ZipFile(archive) if windows else tarfile.open(archive, "r:gz")
    with package:
        if windows:
            entries = (
                (item.filename, item.is_dir(), stat.S_IFMT(item.external_attr >> 16)
                 in (0, stat.S_IFREG, stat.S_IFDIR), 0)
                for item in package.infolist()
            )
            open_member = package.open
        else:
            verify_tar_headers(archive, package.encoding, package.errors)
            entries = (
                (item.name, item.isdir(), item.isdir() or item.isfile(), item.mode)
                for item in package
            )
            open_member = package.extractfile

        binaries = verify_layout(entries, root, platform)
        if windows:
            try:
                bad_member = package.testzip()
            except Exception as error:
                # ZIP codecs use different exception types for decoding failures.
                raise ValueError(f"could not read ZIP payload: {error}") from error
            if bad_member is not None:
                raise ValueError(f"ZIP member failed data or CRC check: {bad_member!r}")

        digests = []
        for name in binaries:
            with open_member(name) as stream:
                digests.append(sha256(stream))
        if digests[0] != digests[1]:
            raise ValueError("compiler binaries must be byte-identical")


def verify_layout(entries, root, platform):
    files = {}
    seen = set()
    for name, directory, supported, mode in entries:
        archive_path = name.rstrip("/")
        if not supported or archive_path in seen:
            raise ValueError(f"invalid or duplicate archive member: {name!r}")
        seen.add(archive_path)
        # macOS tar can emit an AppleDouble sidecar for the root directory.
        if platform == "macos-arm64" and name == f"._{root}" and not directory:
            continue
        parts = archive_path.split("/")
        if parts[0] != root or any(part in ("", ".", "..") for part in parts) or "\\" in name:
            raise ValueError(f"invalid archive path: {name!r}")
        path = "/".join(parts[1:])
        if not path and not directory:
            raise ValueError(f"archive root must be a directory: {name!r}")
        if not directory:
            files[path] = (name, mode)

    for name in seen:
        path = name.partition("/")[2]
        while "/" in path:
            path = path.rpartition("/")[0]
            if path in files:
                raise ValueError(f"archive member {name!r} has a regular file ancestor: {path!r}")

    windows = platform == "windows-x86_64"
    suffix = ".exe" if windows else ""
    binaries = (f"bin/keelc{suffix}", f"bin/keelc-stage1{suffix}")
    for path in (*binaries, "lib/libkeel_rt.a", "lib/libkeel_crypto_rt.a", "README.md"):
        if path not in files:
            raise ValueError(f"missing archive member: {path}")
    if not windows and any(files[path][1] & 0o111 == 0 for path in binaries):
        raise ValueError("compiler binaries must be executable")
    for directory in ("std", "include"):
        if not any(path.startswith(f"{directory}/") for path in files):
            raise ValueError(f"missing archive payload: {directory}/")
    return tuple(files[path][0] for path in binaries)


try:
    verify_package()
except (OSError, ValueError, EOFError, tarfile.TarError, zipfile.BadZipFile, zlib.error) as error:
    sys.exit(f"error: {error}")
print(f"Verified {archive.name}")
PY
