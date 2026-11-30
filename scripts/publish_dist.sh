#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

usage() {
    echo 'Usage: publish_dist.sh [--check|--check-legacy] <owner/repo> <stable|preview> <version> <source-commit> <artifact-dir>'
}

if [[ ${1-} == -h || ${1-} == --help ]]; then
    usage
    cat <<'EOF'

The artifact directory contains the three package archives for exactly one
version and a merged SHA256SUMS.txt. The publisher verifies each archive
with verify_bootstrap_release.sh --check-package before making a release
public. The merged list has one line per archive, sorted by basename, with
a lowercase 64-digit SHA-256, two ASCII spaces, the basename and LF.

Stable tags are vX.Y.Z. Preview tags are vX.Y.Z-preview.N, where N is a
positive decimal build number unique and increasing across previews in the
distribution repository. Version components and N have no leading zeros.
The source commit is the 40-character lowercase hexadecimal Git commit ID
from the source repo. Set KEEL_SOURCE_ROOT to make the local preflight also
require that checkout's HEAD to equal the supplied source commit.
The release tag and manifest version use the same exact string, including v.

Public assets live at GitHub Releases for the specified distribution repo.
For tag <version>, the names are keel-<version>-<platform>.<extension>:
  linux-x86_64     tar.gz
  macos-arm64      tar.gz
  windows-x86_64   zip
SHA256SUMS.txt and manifest.json are assets on that same tag.

manifest.json is a UTF-8 JSON object with these required fields:
  schema_version  integer 1
  channel         string "stable" or "preview"
  version         exact release tag
  source_commit   full lowercase Git SHA of the packaged source
  published_at    UTC timestamp in YYYY-MM-DDTHH:MM:SSZ form
  artifacts       object keyed by the three platform identifiers above
Each artifact value has the string fields filename (asset basename) and
sha256 (digest equal to its SHA256SUMS.txt record). Asset URLs are derived
from the distribution repo, tag and basename. Consumers of either JSON
file reject unsupported schema versions and ignore unknown fields in v1.

Any existing stable tag or release is a conflict, even for identical bytes.
Preview releases are also immutable once public. An identical preview
may be retried to repair its index entry, but different assets for the
same version are a conflict. Upload and verify all assets before exposing
the release. Mark previews as GitHub prereleases. A failed publication
must not replace any existing assets.

preview/index.json on the distribution repo's default branch is UTF-8 JSON:
  {"schema_version":1,"latest":null,"versions":[]}
Only public, complete previews may appear in versions. Store each exact tag
once in descending numeric build-number order. Set latest to the first tag,
or null when empty. After a preview is public, update the index atomically,
preserving previously indexed tags. A failed index update leaves the previous
index intact and the exact tag usable. Stable releases never update the index.
A consumer using the index for discovery must resolve latest to an exact tag
before fetching assets. A missing, empty or malformed index fails discovery.
Exact tag requests work independently and never fall back to another version.

The current POSIX installer already accepts an exact tag via --version or
KEEL_VERSION and the distribution repo via KEEL_REPO. It keeps its existing
default repo and pinned version. On macOS arm64 and Linux x86_64, it
downloads the named archive and SHA256SUMS.txt, verifies the selected
digest before extraction, then installs keelc, lib/ and std/ into the
selected prefix. Missing assets or a bad digest fail before installation.
This path does not require manifest.json or the preview index.
The existing source-repository release workflow remains a legacy path.
The immutability and index rules apply to the public distribution repo.

Pass --check before the positional arguments for local-only verification.
It validates the exact asset set, merged checksums and source commit, then
atomically writes manifest.json beside the assets and exits 0 without network
access. Pass --check-legacy for the legacy source-repository workflow, which
also accepts the packager version grammar with -rc.N or build metadata; the
distribution channels retain their stricter tag forms. A plain publish request
performs the same local preflight but exits 1 because remote distribution
publishing is not implemented in this round.
Invalid arguments exit 2. Invalid artifacts, conflicts and publication or
index update failures exit 1.
EOF
    exit 0
fi

check_only=0
legacy_version=0
case "${1-}" in
    --check) check_only=1; shift ;;
    --check-legacy) check_only=1; legacy_version=1; shift ;;
esac

if [[ $# -ne 5 ]]; then
    usage >&2
    exit 2
fi

component='(0|[1-9][0-9]*)'
version_pattern="v$component\\.$component\\.$component"
case "$2" in
    stable) ;;
    preview) version_pattern+='-preview\.[1-9][0-9]*' ;;
    *) usage >&2; exit 2 ;;
esac
if (( legacy_version )); then
    [[ "$2" == stable ]] || { usage >&2; exit 2; }
    version_pattern='v[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?'
fi
if [[ ! "$1" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$ ||
      ! "$3" =~ ^$version_pattern$ || ! "$4" =~ ^[a-f0-9]{40}$ ]]; then
    echo 'error: invalid distribution repository, channel version or source commit' >&2
    exit 2
fi

if [[ ! -d "$5" ]]; then
    echo "error: artifact directory does not exist: $5" >&2
    exit 1
fi

artifact_dir=$(cd -- "$5" && pwd -P)
checksums="$artifact_dir/SHA256SUMS.txt"
[[ -f "$checksums" && ! -L "$checksums" ]] ||
    { echo "error: checksum manifest not found: $checksums" >&2; exit 1; }

if command -v python3 >/dev/null 2>&1; then
    python=(python3)
elif command -v python >/dev/null 2>&1; then
    python=(python)
else
    echo 'error: Python 3 is required' >&2
    exit 1
fi

manifest_tmp=$(mktemp "$artifact_dir/.manifest.XXXXXXXX")
trap 'rm -f -- "$manifest_tmp"' EXIT

"${python[@]}" - "$2" "$3" "$4" "$artifact_dir" "$checksums" "$manifest_tmp" <<'PY'
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def report_error(kind, error, traceback):
    if issubclass(kind, (OSError, ValueError, OverflowError)):
        sys.exit(f"error: {error}")
    sys.__excepthook__(kind, error, traceback)


sys.excepthook = report_error

channel, version, source_commit, artifact_text, checksums_text, manifest_text = sys.argv[1:]
artifact_dir = Path(artifact_text)
checksums = Path(checksums_text)
manifest = Path(manifest_text)

platforms = {
    "linux-x86_64": "tar.gz",
    "macos-arm64": "tar.gz",
    "windows-x86_64": "zip",
}
expected = {
    f"keel-{version}-{platform}.{extension}": platform
    for platform, extension in platforms.items()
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

if set(records) != set(expected):
    missing = sorted(set(expected) - set(records))
    extra = sorted(set(records) - set(expected))
    raise ValueError(f"checksum asset set mismatch: missing={missing} extra={extra}")
if list(records) != sorted(records):
    raise ValueError("checksum records must be sorted by archive basename")

archives = sorted(
    path.name for path in artifact_dir.iterdir()
    if path.is_file() and re.fullmatch(r"keel-.+\.(?:tar\.gz|zip)", path.name)
)
if archives != sorted(expected):
    raise ValueError(f"artifact asset set mismatch: expected={sorted(expected)} found={archives}")

for name, platform in expected.items():
    path = artifact_dir / name
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing regular archive: {name}")
    if sha256(path) != records[name]:
        raise ValueError(f"SHA-256 mismatch for {name}")
    if not name.endswith(f"-{platform}.{platforms[platform]}"):
        raise ValueError(f"archive does not match platform {platform}: {name}")

source_root = os.environ.get("KEEL_SOURCE_ROOT")
if source_root:
    try:
        actual = subprocess.run(
            ["git", "-C", source_root, "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f"could not resolve source commit from {source_root}: {error}") from error
    if actual != source_commit:
        raise ValueError(
            f"source commit mismatch: manifest={source_commit} checkout={actual}"
        )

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
    "source_commit": source_commit,
    "published_at": published_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "artifacts": {
        platform: {"filename": name, "sha256": records[name]}
        for name, platform in sorted(expected.items(), key=lambda item: item[1])
    },
}

with manifest.open("w", encoding="utf-8", newline="\n") as stream:
    json.dump(document, stream, ensure_ascii=False, indent=2, sort_keys=True)
    stream.write("\n")
PY

for platform in linux-x86_64 macos-arm64 windows-x86_64; do
    case "$platform" in
        linux-x86_64|macos-arm64) extension=tar.gz ;;
        windows-x86_64) extension=zip ;;
    esac
    "$(dirname -- "${BASH_SOURCE[0]}")/verify_bootstrap_release.sh" \
        --check-package "$artifact_dir/keel-$3-$platform.$extension" "$checksums"
done

if (( ! check_only )); then
    echo 'error: public distribution publishing is not implemented' >&2
    exit 1
fi

"${python[@]}" - "$manifest_tmp" "$artifact_dir/manifest.json" <<'PY'
import os
import sys


temporary, destination = sys.argv[1:]
try:
    os.replace(temporary, destination)
except OSError as error:
    sys.exit(f"error: could not install manifest: {error}")
PY
trap - EXIT
printf 'Verified local release bundle: %s\n' "$artifact_dir/manifest.json"
