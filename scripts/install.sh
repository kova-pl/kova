#!/bin/sh
# Install the published Kova SDK for macOS arm64 or Linux x86_64/aarch64.
set -eu

repo=${KOVA_REPO:-kova-pl/kova}
version=${KOVA_VERSION:-v0.4.3}
prefix=${KOVA_PREFIX:-"$HOME/.local"}
asset_dir=${KOVA_ASSET_DIR:-}

usage() {
    cat <<EOF
Usage: $0 [--version <vX.Y.Z|vX.Y.Z-preview.N|vX.Y.Z-nightly.YYYYMMDD[HHMM]|nightly|nightly-YYYYMMDD[HHMM]|rolling>]
        [--prefix <dir>] [--asset-dir <dir>]
KOVA_VERSION, KOVA_REPO, KOVA_PREFIX and KOVA_ASSET_DIR set defaults.
Set KOVA_REPO to the public distribution repository (owner/repo).
For local rolling installs, supply preview/index.json and a directory per release tag.
For an exact tag, the asset directory may also contain the release files directly.
Nightly dates use UTC and years 1900 through 2099. All nightly tags select an exact
release by tag. The manifest supplies the semantic version used in the archive name.
Reading the preview index or a release manifest requires Python 3.
EOF
}

fail() {
    echo "error: $*" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --version)
            [ "$#" -ge 2 ] || { usage >&2; exit 2; }
            version=$2
            shift 2
            ;;
        --prefix)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { usage >&2; exit 2; }
            prefix=$2
            shift 2
            ;;
        --asset-dir)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { usage >&2; exit 2; }
            asset_dir=$2
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            usage >&2
            exit 2
            ;;
    esac
done

component='(0|[1-9][0-9]*)'
tag_pattern="v$component\.$component\.$component"
preview_pattern="$tag_pattern-preview\.[1-9][0-9]*"
nightly_date='(19|20)[0-9]{2}(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])'
nightly_time='([01][0-9]|2[0-3])[0-5][0-9]'
nightly_stamp="(($nightly_date$nightly_time)|$nightly_date)"
nightly_pattern="$tag_pattern-nightly\.$nightly_stamp"
validate_nightly_stamp() {
    python3 - "$1" <<'PY'
from datetime import datetime
import re
import sys

stamp = sys.argv[1]
stamp_format = {8: "%Y%m%d", 12: "%Y%m%d%H%M"}.get(len(stamp))
if stamp_format is None or not re.fullmatch(r"[0-9]+", stamp):
    sys.exit("invalid version: nightly date stamp must use YYYYMMDDHHMM or YYYYMMDD")
try:
    datetime.strptime(stamp, stamp_format)
except ValueError:
    sys.exit("invalid version: nightly date stamp is not a valid UTC calendar date and time")
PY
}
case "$version" in
    rolling|nightly) ;;
    nightly-*) version_pattern="nightly-$nightly_stamp" ;;
    *)
        version=v${version#v}
        version_pattern="($tag_pattern|$preview_pattern|$nightly_pattern)"
        ;;
esac
if [ "$version" != rolling ] && [ "$version" != nightly ]; then
    case "$version" in
        *[!A-Za-z0-9.-]*) echo "error: invalid version '$version'" >&2; exit 2 ;;
    esac
    if ! printf '%s\n' "$version" | LC_ALL=C grep -Eq "^$version_pattern\$"; then
        echo "error: invalid version '$version'" >&2
        exit 2
    fi
    case "$version" in
        nightly-*|*-nightly.*)
            command -v python3 >/dev/null 2>&1 || fail "Python 3 is required to validate a nightly version"
            stamp=${version#nightly-}
            validate_nightly_stamp "${stamp##*-nightly.}" || exit 2
            ;;
    esac
fi
if [ -z "$asset_dir" ]; then
    case "$repo" in
        *[!A-Za-z0-9_./-]*|*/.|*/..)
            fail "invalid repository '$repo' (expected owner/repo)" ;;
    esac
    printf '%s\n' "$repo" | LC_ALL=C grep -Eq '^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$' ||
        fail "invalid repository '$repo' (expected owner/repo)"
fi

os=$(uname -s)
arch=$(uname -m)
case "$os:$arch" in
    Darwin:arm64|Darwin:aarch64) platform=macos-arm64 ;;
    Linux:x86_64|Linux:amd64) platform=linux-x86_64 ;;
    Linux:arm64|Linux:aarch64) platform=linux-aarch64 ;;
    *) fail "unsupported platform '$os $arch' (use install.ps1 on Windows x64)" ;;
esac

tmp=$(mktemp -d "${TMPDIR:-/tmp}/kova-install.XXXXXX")
transaction=
lock=
committed=false

entry_exists() {
    [ -e "$1" ] || [ -L "$1" ]
}

has_exec_mode() {
    [ -x "$1" ] && return 0
    if command -v find >/dev/null 2>&1; then
        [ -n "$(find "$1" -prune -perm -100 2>/dev/null)" ] && return 0
    fi
    return 1
}

rollback_entry() (
    staged=$1 destination=$2 journal=$3
    if [ -d "$journal/children" ]; then
        status=0
        for child in "$journal/children"/* "$journal/children"/.[!.]* "$journal/children"/..?*; do
            [ -d "$child" ] || continue
            name=${child##*/}
            rollback_entry "$staged/$name" "$destination/$name" "$child" || status=1
        done
        if [ -f "$journal/created" ]; then
            # Leave the directory in place if another tool added entries to it.
            rmdir -- "$destination" 2>/dev/null || :
        fi
        exit "$status"
    fi

    # A missing staged entry means its rename to the prefix succeeded.
    if ! entry_exists "$staged"; then
        mv -- "$destination" "${staged%/*}/" || exit 1
    fi
    backup="$journal/backup/${destination##*/}"
    if entry_exists "$backup"; then
        ! entry_exists "$destination" && mv -- "$backup" "${destination%/*}/" || exit 1
    fi
)

cleanup() {
    status=$?
    trap - EXIT
    trap '' HUP INT TERM
    recovered=true
    if [ "$committed" = false ] && [ -n "$transaction" ]; then
        for journal in "$transaction/journal"/*; do
            [ -d "$journal" ] || continue
            directory=${journal##*/}
            rollback_entry "$transaction/new/$directory" "$prefix/$directory" "$journal" || recovered=false
        done
    fi
    if [ "$recovered" = false ]; then
        echo "error: installation rollback incomplete; recovery files are in $transaction" >&2
        status=1
    else
        if [ -n "$lock" ] && ! rmdir -- "$lock"; then
            echo "warning: could not release installation lock $lock" >&2
        fi
        if [ -n "$transaction" ] && ! rm -rf -- "$transaction"; then
            echo "warning: could not remove installation staging or backups at $transaction" >&2
        fi
    fi
    if ! rm -rf -- "$tmp"; then
        echo "warning: could not remove downloaded assets at $tmp" >&2
    fi
    exit "$status"
}

trap cleanup EXIT
trap 'exit 1' HUP INT TERM

fetch() {
    if command -v curl >/dev/null 2>&1; then
        curl -q -fsSL -H "Accept: $3" -o "$2" -- "$1"
    elif command -v wget >/dev/null 2>&1; then
        wget -q --header="Accept: $3" -O "$2" -- "$1"
    else
        fail "curl or wget is required"
    fi
}

read_release_json() {
    command -v python3 >/dev/null 2>&1 || fail "Python 3 is required to read release metadata"
    python3 - "$1" "$2" "$preview_pattern" "$nightly_pattern" "$platform" <<'PY'
from datetime import datetime
import json
import re
import sys

path, release_tag, preview_pattern, nightly_pattern, platform = sys.argv[1:]

try:
    with open(path, encoding="utf-8") as stream:
        data = json.load(stream)
    schema = data.get("schema_version") if isinstance(data, dict) else None
    if type(schema) is not int or schema != 1:
        raise ValueError("unsupported schema_version")

    if release_tag == "rolling":
        latest, versions = data["latest"], data["versions"]
        if not isinstance(versions, list) or not versions or latest != versions[0]:
            raise ValueError("latest must be the first tag in a nonempty versions array")
        if not all(isinstance(tag, str) and re.fullmatch(preview_pattern, tag) for tag in versions):
            raise ValueError("invalid preview tag in versions")
        numbers = [int(tag.rsplit(".", 1)[1]) for tag in versions]
        if any(first <= second for first, second in zip(numbers, numbers[1:])):
            raise ValueError("preview build numbers must decrease")
        print(latest)
    else:
        version = release_tag
        if release_tag == "nightly" or release_tag.startswith("nightly-"):
            channel = "nightly"
            version = data["version"]
            if not isinstance(version, str) or not re.fullmatch(nightly_pattern, version):
                raise ValueError(f"invalid nightly version for {release_tag}")
            stamp = version.rsplit("-nightly.", 1)[-1]
            stamp_format = {8: "%Y%m%d", 12: "%Y%m%d%H%M"}[len(stamp)]
            try:
                datetime.strptime(stamp, stamp_format)
            except ValueError:
                raise ValueError("nightly date stamp is not a valid UTC calendar date and time")
            if release_tag.startswith("nightly-") and release_tag != f"nightly-{stamp}":
                raise ValueError(f"expected nightly version matching {release_tag}")
        elif re.fullmatch(preview_pattern, version):
            channel = "preview"
        elif re.fullmatch(nightly_pattern, version):
            channel = "nightly"
        else:
            channel = "stable"
        if data["version"] != version or data["channel"] != channel:
            raise ValueError(f"expected {channel} release {version}")
        if not re.fullmatch(r"[0-9a-f]{40}", data["source_commit"]):
            raise ValueError("invalid source_commit")
        if not re.fullmatch(r"[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z", data["published_at"]):
            raise ValueError("invalid published_at")
        artifact = data["artifacts"][platform]
        archive = f"kova-{version}-{platform}.tar.gz"
        if artifact["filename"] != archive or not re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"]):
            raise ValueError(f"invalid artifact entry for {platform}")
        print(version, artifact["sha256"])
except (OSError, ValueError, KeyError, TypeError) as error:
    sys.exit(f"error: {path}: {error}")
PY
}

rolling=false
if [ "$version" = rolling ]; then
    rolling=true
    index="$tmp/index.json"
    if [ -n "$asset_dir" ]; then
        index="$asset_dir/preview/index.json"
    else
        fetch "https://api.github.com/repos/$repo/contents/preview/index.json" "$index" application/vnd.github.raw+json
    fi
    version=$(read_release_json "$index" rolling)
fi

release_tag=$version
base="https://github.com/$repo/releases/download/$release_tag"
if [ -n "$asset_dir" ] && { [ "$rolling" = true ] || [ -d "$asset_dir/$release_tag" ]; }; then
    asset_dir="$asset_dir/$release_tag"
fi

get_asset() {
    if [ -n "$asset_dir" ]; then
        cp -- "$asset_dir/$1" "$tmp/$1"
    else
        fetch "$base/$1" "$tmp/$1" application/octet-stream
    fi
}

get_asset manifest.json
manifest_release=$(read_release_json "$tmp/manifest.json" "$release_tag")
version=${manifest_release%% *}
manifest_digest=${manifest_release#* }
name="kova-$version-$platform"
archive="$name.tar.gz"

get_asset SHA256SUMS.txt
expected=$(LC_ALL=C awk -v name="$archive" '
    { sub(/\r$/, "") }
    length($1) != 64 || $1 !~ /^[a-f0-9]+$/ || $2 !~ /^[A-Za-z0-9._+-]+$/ ||
        $0 != $1 "  " $2 || seen[$2]++ { exit 1 }
    $2 == name { digest = $1 }
    END { if (digest == "") exit 1; print digest }
' "$tmp/SHA256SUMS.txt") || fail "invalid SHA256SUMS.txt or missing checksum for $archive"
[ "$expected" = "$manifest_digest" ] ||
    fail "manifest.json and SHA256SUMS.txt disagree for $archive"

echo "Reading $archive for $version"
get_asset "$archive"
if command -v sha256sum >/dev/null 2>&1; then
    actual=$(sha256sum < "$tmp/$archive")
else
    actual=$(shasum -a 256 < "$tmp/$archive")
fi
actual=${actual%% *}
[ "$actual" = "$expected" ] || fail "SHA-256 mismatch for $archive (expected $expected, got $actual)"

mkdir "$tmp/unpacked"
tar -xzf "$tmp/$archive" -C "$tmp/unpacked"
package="$tmp/unpacked/$name"
[ -f "$package/bin/kova" ] && [ ! -L "$package/bin/kova" ] && has_exec_mode "$package/bin/kova" ||
    fail "archive does not contain executable bin/kova"
for legacy in "$package"/bin/keel-obsd*; do
    if entry_exists "$legacy"; then
        fail "archive contains legacy compatibility binary ${legacy##*/}"
    fi
done
if entry_exists "$package/bin/kova-obsd"; then
    [ -f "$package/bin/kova-obsd" ] && [ ! -L "$package/bin/kova-obsd" ] && has_exec_mode "$package/bin/kova-obsd" ||
        fail "archive contains invalid bin/kova-obsd"
fi
[ -f "$package/lib/libkova_rt.a" ] && [ ! -L "$package/lib/libkova_rt.a" ] ||
    fail "archive does not contain lib/libkova_rt.a"
[ -d "$package/std" ] || fail "archive does not contain std/"
for required in \
    runtime/obs/event_ring.kova \
    runtime/obs/events.kova \
    runtime/obs/incident_sink.kova \
    runtime/obs/ledger.kova \
    runtime/obs/log_anchor.kova \
    runtime/obs/log_export.kova
do
    [ -f "$package/$required" ] && [ ! -L "$package/$required" ] ||
        fail "archive does not contain $required"
done

real_directory() {
    [ -d "$1" ] && [ ! -L "$1" ]
}

check_shared_entry() {
    if entry_exists "$2"; then
        if real_directory "$1"; then
            real_directory "$2" || fail "expected a directory at $2"
        elif real_directory "$2"; then
            fail "expected a file at $2 (found a directory)"
        fi
    fi
}

check_shared_tree() (
    check_shared_entry "$1" "$2" || exit 1
    # An absent directory has no existing descendants to check.
    if real_directory "$1" && real_directory "$2"; then
        for child in "$1"/* "$1"/.[!.]* "$1"/..?*; do
            entry_exists "$child" || continue
            check_shared_tree "$child" "$2/${child##*/}" || exit 1
        done
    fi
)

swap_entry() (
    staged=$1 destination=$2 journal=$3
    if entry_exists "$destination"; then
        mkdir -- "$journal/backup" || exit 1
        mv -- "$destination" "$journal/backup/" || exit 1
    fi
    mv -- "$staged" "${destination%/*}/"
)

install_shared_tree() (
    staged=$1 destination=$2 journal=$3
    check_shared_entry "$staged" "$destination" || exit 1
    mkdir -- "$journal" || exit 1
    if real_directory "$staged"; then
        mkdir -- "$journal/children" || exit 1
        if ! entry_exists "$destination"; then
            mkdir -- "$destination" || exit 1
            touch -- "$journal/created" || exit 1
        fi
        for child in "$staged"/* "$staged"/.[!.]* "$staged"/..?*; do
            entry_exists "$child" || continue
            name=${child##*/}
            install_shared_tree "$child" "$destination/$name" "$journal/children/$name" || exit 1
        done
    else
        swap_entry "$staged" "$destination" "$journal"
    fi
)

mkdir -p -- "$prefix"
lock_path="$prefix/.kova-install.lock"
# Let mkdir report its result even if the whole process group is signaled.
lock_interrupted=false
trap 'lock_interrupted=true' HUP INT TERM
(trap '' HUP INT TERM; exec mkdir -- "$lock_path") ||
    fail "cannot start installation; check $lock_path"
lock=$lock_path
trap 'exit 1' HUP INT TERM
[ "$lock_interrupted" = false ] || exit 1
transaction=$(mktemp -d "$prefix/.kova-install.XXXXXX")
mkdir -- "$transaction/new" "$transaction/journal"

for directory in bin lib include runtime std x index; do
    source="$package/$directory"
    [ -d "$source" ] || continue
    [ ! -L "$source" ] || fail "archive contains a symlink in place of $directory/"
    staged="$transaction/new/$directory"
    cp -RP -- "$source" "$staged"
    case "$directory" in
        bin|lib|include|runtime)
            check_shared_tree "$staged" "$prefix/$directory"
            ;;
    esac
done

for directory in bin lib include runtime std x index; do
    staged="$transaction/new/$directory"
    [ -d "$staged" ] || continue
    destination="$prefix/$directory"
    journal="$transaction/journal/$directory"
    case "$directory" in
        bin|lib|include|runtime) install_shared_tree "$staged" "$destination" "$journal" ;;
        *) mkdir -- "$journal"; swap_entry "$staged" "$destination" "$journal" ;;
    esac
done
committed=true

echo "Installed kova ${version#v} into $prefix/bin/kova"
echo "Installed lib/ into $prefix"
case ":$PATH:" in
    *":$prefix/bin:"*) ;;
    *) echo "Add the compiler to PATH:"; echo "  export PATH=\"$prefix/bin:\$PATH\"" ;;
esac
