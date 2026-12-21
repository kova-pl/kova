#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

usage() {
    echo 'Usage: publish_dist.sh [--check|--check-legacy|--nightly-manifests] <owner/repo> <stable|preview|nightly> <version> <source-commit> <artifact-dir>'
}

if [[ ${1-} == -h || ${1-} == --help ]]; then
    usage
    cat <<'EOF'

The artifact directory contains one Kova SDK archive for each of the four
supported hosts and a merged SHA256SUMS.txt. The publisher validates the
archive set, checksum parity, and single-track relocatable SDK layout
(bin/kova, optional bin/kova-obsd, lib/*, required core/obs/*, std/*,
include/*) before writing manifest.json.

SHA256SUMS.txt has one sorted record per archive:
  <lowercase SHA-256><two ASCII spaces><archive basename><LF>

Stable versions are vX.Y.Z. Preview versions are vX.Y.Z-preview.N. Nightly
versions are vX.Y.Z-nightly.YYYYMMDD or vX.Y.Z-nightly.YYYYMMDDHHMM, with UTC
years 1900 through 2099. The release/vX.Y.Z tag spelling is normalized to
the semantic vX.Y.Z version and keeps release/vX.Y.Z as the manifest tag.
Nightly manifests accept the semantic version tag, the
dated nightly-YYYYMMDD or nightly-YYYYMMDDHHMM tag, or the rolling nightly
tag. Set RELEASE_TAG (or KOVA_RELEASE_TAG/KEEL_RELEASE_TAG) to override the
exact Git tag explicitly.

The four archive names and canonical Kova target identifiers are:
  kova-v<version>-linux-aarch64.tar.gz    linux-aarch64
  kova-v<version>-linux-x86_64.tar.gz     linux-x86_64
  kova-v<version>-macos-arm64.tar.gz      macos-arm64
  kova-v<version>-windows-x86_64.zip      windows-x86_64

manifest.json is UTF-8 JSON with schema_version 1 and these required fields:
  version         semantic release version, including the v prefix
  release_tag     exact Git tag, either vX.Y.Z or release/vX.Y.Z
  source_commit   full lowercase Git commit ID
  published_at    UTC timestamp in YYYY-MM-DDTHH:MM:SSZ form
  channel         "stable", "preview", or "nightly"
  repository      distribution repository in owner/name form
  artifacts       object keyed by the four canonical target identifiers

Each artifact contains filename, target, sha256, size and url. The format
follows the setup-kova manifest contract: schema_version 1, a concrete
version, and archive names of kova-v<version>-<target>.<extension>. Unknown
top-level fields are ignored by setup-kova.

Pass --check to validate locally and write manifest.json beside the assets.
--check-legacy additionally accepts the historical packager version grammar
with -rc.N or build metadata. Plain publication
exits 1 after the same local preflight; release.yml uploads the Kova assets.
Set MANIFEST_DIST_DIR to write the verified manifest outside the artifact
directory. --nightly-manifests writes one manifest for the semantic, dated,
and rolling nightly tags under NIGHTLY_MANIFEST_DIR; NIGHTLY_DATE_STAMP
accepts YYYYMMDDHHMM or YYYYMMDD. Invalid arguments exit 2. Invalid artifacts
or metadata exit 1.
EOF
    exit 0
fi

check_only=0
legacy_version=0
nightly_manifests=0
case "${1-}" in
    --check) check_only=1; shift ;;
    --check-legacy) check_only=1; legacy_version=1; shift ;;
    --nightly-manifests) check_only=1; nightly_manifests=1; shift ;;
esac

if [[ $# -ne 5 ]]; then
    usage >&2
    exit 2
fi

repository=$1
channel=$2
version=$3
version_argument=$3
version=${version#release/}
version=v${version#v}
source_commit=$4
[[ -d "$5" ]] || { echo "error: artifact directory does not exist: $5" >&2; exit 1; }
artifact_dir=$(cd -- "$5" && pwd -P)

if command -v python3 >/dev/null 2>&1; then
    python=(python3)
elif command -v python >/dev/null 2>&1; then
    python=(python)
else
    echo 'error: Python 3 is required' >&2
    exit 1
fi

component='(0|[1-9][0-9]*)'
stable_pattern="v$component\\.$component\\.$component"
preview_pattern="$stable_pattern-preview\\.[1-9][0-9]*"
nightly_stamp_pattern='[0-9]{8}([0-9]{4})?'
nightly_pattern="v[0-9]+\\.[0-9]+\\.[0-9]+-nightly\\.$nightly_stamp_pattern"
legacy_pattern='v[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?'
case "$channel" in
    stable) version_pattern=$stable_pattern ;;
    preview) version_pattern=$preview_pattern ;;
    nightly) version_pattern=$nightly_pattern ;;
    *) usage >&2; exit 2 ;;
esac
if (( legacy_version )); then
    case "$channel" in
        stable)
            if [[ ! "$version" =~ ^$legacy_pattern$ ]]; then
                echo "error: invalid legacy release version: $version" >&2
                exit 2
            fi
            ;;
        *)
            usage >&2
            exit 2
            ;;
    esac
elif [[ ! "$version" =~ ^$version_pattern$ ]]; then
    echo "error: invalid release version: $version" >&2
    exit 2
fi
if (( nightly_manifests )) && [[ "$channel" != nightly ]]; then
    usage >&2
    exit 2
fi
if [[ "$channel" == nightly ]]; then
    version_stamp=${version##*-nightly.}
    if ! "${python[@]}" - "$version_stamp" <<'PY'
import datetime
import sys

stamp = sys.argv[1]
formats = {8: "%Y%m%d", 12: "%Y%m%d%H%M"}
if not 1900 <= int(stamp[:4]) <= 2099:
    sys.exit("nightly version date stamp year must be between 1900 and 2099")
try:
    datetime.datetime.strptime(stamp, formats[len(stamp)])
except ValueError:
    sys.exit("nightly version date stamp is not a valid UTC calendar date and time")
PY
    then
        exit 2
    fi
fi

if [[ ! "$source_commit" =~ ^[0-9a-f]{40}$ ]]; then
    echo "error: source commit must be a full lowercase Git SHA" >&2
    exit 2
fi
if [[ ! "$repository" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    echo "error: distribution repository must be owner/name" >&2
    exit 2
fi

release_tag=${KOVA_RELEASE_TAG:-${RELEASE_TAG:-}}
if [[ -z "$release_tag" ]]; then
    if [[ "$version_argument" == release/* ]]; then
        release_tag=release/$version
    else
        release_tag=$version
    fi
fi
if [[ "$channel" == nightly ]]; then
    nightly_stamp=${version##*-nightly.}
    case "$release_tag" in
        nightly) ;;
        nightly-dev-*)
            dev_base=${version%%-nightly.*}
            dev_tag="nightly-dev-${dev_base#v}"
            if [[ "$release_tag" != "$dev_tag" && "$release_tag" != "$dev_tag-$nightly_stamp" ]]; then
                echo "error: nightly dev tag $release_tag does not match version $version" >&2
                exit 1
            fi
            ;;
        nightly-[0-9]*)
            tagged_stamp=${release_tag#nightly-}
            if [[ ! "$tagged_stamp" =~ ^$nightly_stamp_pattern$ ||
                  "$tagged_stamp" != "$nightly_stamp" ]]; then
                echo "error: dated nightly tag $release_tag does not match version $version" >&2
                exit 1
            fi
            ;;
        *)
            tag_version=${release_tag#release/}
            tag_version=v${tag_version#v}
            if [[ "$tag_version" != "$version" ||
                  ( "$release_tag" != "$version" && "$release_tag" != "release/$version" ) ]]; then
                echo "error: release tag $release_tag does not identify version $version" >&2
                exit 1
            fi
            ;;
    esac
else
    tag_version=${release_tag#release/}
    tag_version=v${tag_version#v}
    if [[ "$tag_version" != "$version" ]]; then
        echo "error: release tag $release_tag does not identify version $version" >&2
        exit 1
    fi
    if [[ "$release_tag" != "$version" && "$release_tag" != "release/$version" ]]; then
        echo "error: release tag must be $version or release/$version" >&2
        exit 1
    fi
fi

checksums="$artifact_dir/SHA256SUMS.txt"
[[ -f "$checksums" && ! -L "$checksums" ]] ||
    { echo "error: checksum manifest not found: $checksums" >&2; exit 1; }

manifest_tmp=$(mktemp "$artifact_dir/.manifest.XXXXXXXX")
trap 'rm -f -- "$manifest_tmp"' EXIT

"${python[@]}" - "$channel" "$version" "$release_tag" "$source_commit" "$repository" \
    "$artifact_dir" "$checksums" "$manifest_tmp" <<'PY'
import hashlib
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import zipfile
import zlib


def report_error(kind, error, traceback):
    if issubclass(kind, (OSError, ValueError, OverflowError, EOFError,
                         tarfile.TarError, zipfile.BadZipFile, zlib.error)):
        sys.exit(f"error: {error}")
    sys.__excepthook__(kind, error, traceback)


sys.excepthook = report_error

channel, version, release_tag, source_commit, repository, artifact_text, \
    checksums_text, manifest_text = sys.argv[1:]
artifact_dir = Path(artifact_text)
checksums = Path(checksums_text)
manifest = Path(manifest_text)
version_number = version[1:] if version.startswith("v") else version

targets = {
    "linux-aarch64": ("tar.gz", "aarch64-unknown-linux-musl"),
    "linux-x86_64": ("tar.gz", "x86_64-unknown-linux-musl"),
    "macos-arm64": ("tar.gz", "aarch64-apple-darwin"),
    "windows-x86_64": ("zip", "x86_64-pc-windows-msvc"),
}
expected = {
    f"kova-v{version_number}-{target}.{extension}": target
    for target, (extension, _) in targets.items()
}
optional_debug = {
    f"kova-v{version_number}-{target}-debug.{extension}": target
    for target, (extension, _) in targets.items()
}


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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

allowed_records = set(expected) | set(optional_debug)
missing = sorted(set(expected) - set(records))
extra = sorted(set(records) - allowed_records)
if missing or extra:
    raise ValueError(f"checksum asset set mismatch: missing={missing} extra={extra}")
if list(records) != sorted(records):
    raise ValueError("checksum records must be sorted by archive basename")

archives = sorted(
    path.name for path in artifact_dir.iterdir()
    if path.is_file() and path.name.endswith((".tar.gz", ".zip"))
)
if archives != sorted(records):
    raise ValueError(f"artifact asset set mismatch: expected={sorted(records)} found={archives}")


def normalized_member(name):
    while name.startswith("./"):
        name = name[2:]
    if name == "":
        return None
    if "\\" in name or name.startswith("/"):
        raise ValueError(f"invalid archive path: {name!r}")
    parts = PurePosixPath(name.rstrip("/")).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"invalid archive path: {name!r}")
    return parts


def is_apple_double(target, parts):
    return target == "macos-arm64" and parts[-1].startswith("._")


def verify_tar_stream(path, encoding, errors):
    try:
        with gzip.open(path, "rb") as stream:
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
                    raise ValueError(
                        "non-zero data follows tar end-of-archive marker"
                    )
    except (OSError, EOFError, tarfile.TarError, zlib.error) as error:
        raise ValueError(f"could not validate compressed tar stream: {error}") from error


def validate_archive(path, target, extension):
    root = path.name[: -len(f".{extension}")]
    suffix = ".exe" if extension == "zip" else ""
    compiler = f"{root}/bin/kova{suffix}"
    companion = f"{root}/bin/kova-obsd{suffix}"
    native_libraries = ("libkeel_rt.a", "libkeel_crypto_rt.a")
    shared_core_modules = (
        "core/obs/event_ring.kova",
        "core/obs/events.kova",
        "core/obs/incident_sink.kova",
        "core/obs/ledger.kova",
        "core/obs/log_anchor.kova",
        "core/obs/log_export.kova",
    )

    files = {}
    directories = set()
    duplicate_check = set()
    if extension == "zip":
        package = zipfile.ZipFile(path)
        entries = None
    else:
        package = tarfile.open(path, "r:gz")
        verify_tar_stream(path, package.encoding, package.errors)
        entries = package.getmembers()

    with package:
        if entries is None:
            for item in package.infolist():
                parts = normalized_member(item.filename)
                if parts is None:
                    continue
                name = "/".join(parts)
                if name in duplicate_check:
                    raise ValueError(f"duplicate archive member: {item.filename!r}")
                duplicate_check.add(name)
                if is_apple_double(target, parts):
                    continue
                mode = item.external_attr >> 16
                if item.is_dir():
                    directories.add(name)
                    continue
                if mode and (mode & 0o170000) not in (0, 0o100000):
                    raise ValueError(f"unsupported archive member type: {item.filename!r}")
                if item.filename.endswith("/"):
                    raise ValueError(f"archive member path is not a file: {item.filename!r}")
                files[name] = ("zip", item)
            try:
                bad_member = package.testzip()
            except (OSError, EOFError, RuntimeError, NotImplementedError,
                    zipfile.BadZipFile, zlib.error) as error:
                raise ValueError(f"could not read ZIP payload: {error}") from error
            if bad_member is not None:
                raise ValueError(f"ZIP member failed data or CRC check: {bad_member!r}")
        else:
            for item in entries:
                parts = normalized_member(item.name)
                if parts is None:
                    continue
                name = "/".join(parts)
                if name in duplicate_check:
                    raise ValueError(f"duplicate archive member: {item.name!r}")
                duplicate_check.add(name)
                if is_apple_double(target, parts):
                    continue
                if item.isdir():
                    directories.add(name)
                    continue
                if not item.isfile():
                    raise ValueError(f"unsupported archive member type: {item.name!r}")
                files[name] = ("tar", item)

        for name in directories:
            if PurePosixPath(name).parts[0] != root:
                raise ValueError(f"archive directory is outside {root}/: {name!r}")

        for name in files:
            parts = PurePosixPath(name).parts
            if parts[0] != root:
                raise ValueError(f"archive member is outside {root}/: {name!r}")
            leaf_lower = parts[-1].lower()
            if ("llvm_bridge" in leaf_lower or "bootstrap" in parts[1:]
                    or leaf_lower.endswith((".dylib", ".so", ".dll", ".pdb", ".bc"))
                    or ".so." in leaf_lower):
                raise ValueError(f"archive contains forbidden non-whitelist member: {name!r}")
            if len(parts) >= 2 and parts[1] == "bin":
                if len(parts) != 3 or parts[2] not in (f"kova{suffix}", f"kova-obsd{suffix}"):
                    raise ValueError(f"archive contains legacy or disallowed binary in bin/: {name!r}")
            elif len(parts) == 2 and parts[1] in {"README.md", "LICENSE", "LICENSE-APACHE", "LICENSE-MIT"}:
                pass
            elif len(parts) == 4 and parts[1:3] == ("share", "licenses") and parts[3] in {
                "AWS-LC.txt", "OpenSSL-LICENSE.txt", "OpenSSL.txt"
            }:
                pass
            elif len(parts) >= 3 and parts[1] in {"core", "std", "include", "x"}:
                pass
            elif len(parts) >= 3 and parts[1] == "runtime" and parts[-1].endswith((".kova", ".def", ".mjs")):
                pass
            elif len(parts) >= 3 and parts[1] == "index" and parts[-1].endswith((".json", ".index", ".txt", ".kova")):
                pass
            elif len(parts) == 3 and parts[1] == "lib" and (
                parts[2] in {*native_libraries, "libkeel_rt_compact.a", "libkeel_rt_obs_stub.a"}
            ):
                pass
            elif len(parts) == 4 and parts[1] == "lib" and parts[2] in {"wasm32", "wasm64"} and (
                re.fullmatch(rf"lib(?:keel|kova)_rt_[a-z0-9_]+_{parts[2]}(?:_[a-z0-9_]+)?\.a", parts[3])
                or (parts[2] == "wasm32" and parts[3] in {"libkeel_rt_wasip2.a", "libkova_rt_wasip2.a"})
            ):
                pass
            elif len(parts) >= 5 and parts[1:3] == ("lib", "sysroot") and parts[-1].endswith((".a", ".o", ".lib", ".tbd")):
                pass
            else:
                raise ValueError(f"archive contains forbidden non-whitelist member: {name!r}")
            for index in range(1, len(parts) - 1):
                ancestor = "/".join(parts[: index + 1])
                if ancestor in files:
                    raise ValueError(f"archive member {name!r} has a regular file ancestor")

        required = {
            compiler,
            *(f"{root}/lib/{library}" for library in native_libraries),
            *(f"{root}/{module}" for module in shared_core_modules),
            f"{root}/README.md",
            f"{root}/LICENSE",
        }
        missing = sorted(required - files.keys())
        if missing:
            raise ValueError(f"archive is missing required files: {missing}")
        if extension != "zip":
            if not files[compiler][1].mode & 0o111:
                raise ValueError(f"archive compiler lacks execute bits: {compiler}")
            if companion in files and not files[companion][1].mode & 0o111:
                raise ValueError(f"archive companion binary lacks execute bits: {companion}")
        for directory in ("core/obs", "std", "include"):
            prefix = f"{root}/{directory}/"
            if not any(name.startswith(prefix) for name in files):
                raise ValueError(f"archive is missing {root}/{directory}/")


def validate_debug_archive(path, target, extension):
    root = path.name[: -len(f".{extension}")]
    files = set()
    if extension == "zip":
        with zipfile.ZipFile(path) as package:
            for item in package.infolist():
                parts = normalized_member(item.filename)
                if parts is None or is_apple_double(target, parts):
                    continue
                if parts[0] != root:
                    raise ValueError(f"debug archive member is outside {root}/: {item.filename!r}")
                if not item.is_dir():
                    files.add("/".join(parts))
            bad_member = package.testzip()
            if bad_member is not None:
                raise ValueError(f"ZIP member failed data or CRC check: {bad_member!r}")
    else:
        with tarfile.open(path, "r:gz") as package:
            verify_tar_stream(path, package.encoding, package.errors)
            for item in package.getmembers():
                parts = normalized_member(item.name)
                if parts is None or is_apple_double(target, parts):
                    continue
                if parts[0] != root:
                    raise ValueError(f"debug archive member is outside {root}/: {item.name!r}")
                if item.isdir():
                    continue
                if not item.isfile():
                    raise ValueError(f"unsupported debug archive member type: {item.name!r}")
                files.add("/".join(parts))
    if not any(name.startswith(f"{root}/bin/") for name in files):
        raise ValueError(f"debug archive is missing {root}/bin/ debug payload")


for name, target in expected.items():
    path = artifact_dir / name
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing regular archive: {name}")
    if sha256(path) != records[name]:
        raise ValueError(f"SHA-256 mismatch for {name}")
    extension, _ = targets[target]
    max_mib = 80 if extension == "zip" else 65
    if path.stat().st_size > max_mib * 1024 * 1024:
        raise ValueError(f"archive exceeds {max_mib} MiB: {name}")
    validate_archive(path, target, extension)

for name, target in optional_debug.items():
    if name not in records:
        continue
    path = artifact_dir / name
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing regular debug archive: {name}")
    if sha256(path) != records[name]:
        raise ValueError(f"SHA-256 mismatch for {name}")
    extension, _ = targets[target]
    validate_debug_archive(path, target, extension)

source_root = os.environ.get("KOVA_SOURCE_ROOT")
if source_root:
    try:
        actual = subprocess.run(
            ["git", "-C", source_root, "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f"could not resolve source commit from {source_root}: {error}") from error
    if actual != source_commit:
        raise ValueError(f"source commit mismatch: manifest={source_commit} checkout={actual}")

epoch = os.environ.get("SOURCE_DATE_EPOCH")
if epoch is None:
    published_at = datetime.now(timezone.utc).replace(microsecond=0)
else:
    if not re.fullmatch(r"[0-9]+", epoch):
        raise ValueError("SOURCE_DATE_EPOCH must be a non-negative integer")
    published_at = datetime.fromtimestamp(int(epoch), timezone.utc)

document = {
    "schema_version": 1,
    "channel": channel,
    "version": version,
    "release_tag": release_tag,
    "source_commit": source_commit,
    "published_at": published_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "repository": repository,
    "artifacts": {
        target: {
            "filename": name,
            "target": target,
            "sha256": records[name],
            "size": (artifact_dir / name).stat().st_size,
            "url": f"https://github.com/{repository}/releases/download/{release_tag}/{name}",
        }
        for name, target in sorted(expected.items(), key=lambda item: item[1])
    },
}

with manifest.open("w", encoding="utf-8", newline="\n") as stream:
    json.dump(document, stream, ensure_ascii=False, indent=2, sort_keys=True)
    stream.write("\n")
PY

if (( nightly_manifests )); then
    date_stamp=${NIGHTLY_DATE_STAMP:-${version##*-nightly.}}
    [[ "$date_stamp" =~ ^$nightly_stamp_pattern$ ]] ||
        { echo "error: NIGHTLY_DATE_STAMP must be YYYYMMDD or YYYYMMDDHHMM" >&2; exit 2; }
    [[ "$version" == *"-nightly.$date_stamp" ]] ||
        { echo "error: nightly version and date stamp disagree" >&2; exit 2; }
    nightly_dir=${NIGHTLY_MANIFEST_DIR:-}
    [[ -d "$nightly_dir" ]] ||
        { echo "error: nightly manifest destination does not exist: $nightly_dir" >&2; exit 1; }
    rolling_tag=${NIGHTLY_ROLLING_TAG:-nightly}
    dated_tag=${NIGHTLY_DATED_TAG:-nightly-$date_stamp}
    for tag in "$version" "$dated_tag" "$rolling_tag"; do
        destination="$nightly_dir/$tag"
        mkdir -p -- "$destination"
        ln -- "$artifact_dir/SHA256SUMS.txt" \
            "$artifact_dir/kova-v${version#v}-"*.tar.gz \
            "$artifact_dir/kova-v${version#v}-"*.zip "$destination/"
        RELEASE_TAG="$tag" NIGHTLY_MANIFEST_DIR= MANIFEST_DIST_DIR="$destination" \
            "${BASH_SOURCE[0]}" --check "$repository" nightly "$version" \
            "$source_commit" "$destination"
        rm -f -- "$destination/SHA256SUMS.txt" \
            "$destination/kova-v${version#v}-"*.tar.gz \
            "$destination/kova-v${version#v}-"*.zip
    done
    exit 0
fi

if (( ! check_only )); then
    echo 'error: public distribution publishing is not implemented; release.yml uploads the verified bundle' >&2
    exit 1
fi

if [[ -n "${MANIFEST_DIST_DIR:-}" ]]; then
    [[ -d "$MANIFEST_DIST_DIR" ]] ||
        { echo "error: manifest destination does not exist: $MANIFEST_DIST_DIR" >&2; exit 1; }
    mv -- "$manifest_tmp" "$MANIFEST_DIST_DIR/manifest.json"
else
    mv -- "$manifest_tmp" "$artifact_dir/manifest.json"
fi
trap - EXIT
printf 'Verified local release bundle: %s\n' \
    "${MANIFEST_DIST_DIR:-$artifact_dir}/manifest.json"
