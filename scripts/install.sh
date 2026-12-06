#!/bin/sh
# Install the published compiler for macOS arm64 or Linux x86_64/arm64.
set -eu

repo=${KOVA_REPO:-${KEEL_REPO:-jihuayu/keel}}
version=${KOVA_VERSION:-${KEEL_VERSION:-v0.2.0}}
prefix=${KOVA_PREFIX:-${KEEL_PREFIX:-"$HOME/.local"}}
asset_dir=${KOVA_ASSET_DIR:-${KEEL_ASSET_DIR:-}}

usage() {
    cat <<EOF
Usage: $0 [--version <vX.Y.Z|vX.Y.Z-preview.N|rolling>] [--prefix <dir>] [--asset-dir <dir>]
KOVA_VERSION, KOVA_REPO, KOVA_PREFIX and KOVA_ASSET_DIR set defaults.
The corresponding KEEL_* variables are fallbacks.
Set KOVA_REPO to the public distribution repository (owner/repo).
For local rolling installs, supply preview/index.json and a directory per release tag.
For an exact tag, the asset directory may also contain the release files directly.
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
if [ "$version" != rolling ]; then
    version=v${version#v}
    case "$version" in
        *[!A-Za-z0-9.-]*) echo "error: invalid version '$version'" >&2; exit 2 ;;
    esac
    if ! printf '%s\n' "$version" | LC_ALL=C grep -Eq "^($tag_pattern|$preview_pattern)\$"; then
        echo "error: invalid version '$version'" >&2
        exit 2
    fi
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
    Linux:arm64|Linux:aarch64) platform=linux-arm64 ;;
    *) fail "unsupported platform '$os $arch' (use install.ps1 on Windows x64)" ;;
esac

tmp=$(mktemp -d "${TMPDIR:-/tmp}/keel-install.XXXXXX")
transaction=
attempted=
committed=false

entry_exists() {
    [ -e "$1" ] || [ -L "$1" ]
}

rollback_install() {
    rollback_status=0
    for directory in $attempted; do
        destination="$prefix/$directory"
        backup="$transaction/old/$directory"
        staged="$transaction/new/$directory"
        # A missing staged entry means its rename to the prefix succeeded.
        if ! entry_exists "$staged" && ! mv -- "$destination" "$staged"; then
            rollback_status=1
            continue
        fi
        if entry_exists "$backup" && ! mv -- "$backup" "$destination"; then
            rollback_status=1
        fi
    done
    return "$rollback_status"
}

cleanup() {
    status=$?
    trap - EXIT
    trap '' HUP INT TERM
    if [ -n "$transaction" ]; then
        if [ "$committed" = true ] || rollback_install; then
            rm -rf -- "$transaction" || status=1
        else
            echo "error: installation rollback incomplete; recovery files are in $transaction" >&2
            status=1
        fi
    fi
    rm -rf -- "$tmp" || status=1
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
    python3 - "$1" "$version" "$preview_pattern" "$platform" "${archive:-}" <<'PY'
import json
import re
import sys

path, version, preview_pattern, platform, archive = sys.argv[1:]

try:
    with open(path, encoding="utf-8") as stream:
        data = json.load(stream)
    schema = data.get("schema_version") if isinstance(data, dict) else None
    if type(schema) is not int or schema != 1:
        raise ValueError("unsupported schema_version")

    if version == "rolling":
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
        channel = "preview" if re.fullmatch(preview_pattern, version) else "stable"
        if data["version"] != version or data["channel"] != channel:
            raise ValueError(f"expected {channel} release {version}")
        if not re.fullmatch(r"[0-9a-f]{40}", data["source_commit"]):
            raise ValueError("invalid source_commit")
        if not re.fullmatch(r"[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z", data["published_at"]):
            raise ValueError("invalid published_at")
        artifact = data["artifacts"][platform]
        if artifact["filename"] != archive or not re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"]):
            raise ValueError(f"invalid artifact entry for {platform}")
        print(artifact["sha256"])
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
    version=$(read_release_json "$index")
fi

name="keel-$version-$platform"
archive="$name.tar.gz"
base="https://github.com/$repo/releases/download/$version"
if [ -n "$asset_dir" ] && { [ "$rolling" = true ] || [ -d "$asset_dir/$version" ]; }; then
    asset_dir="$asset_dir/$version"
fi

get_asset() {
    if [ -n "$asset_dir" ]; then
        cp -- "$asset_dir/$1" "$tmp/$1"
    else
        fetch "$base/$1" "$tmp/$1" application/octet-stream
    fi
}

manifest_digest=
# Local assets and current remote releases must provide a manifest. Only the
# source repository's pre-manifest stable tags may use checksum-only installs.
repo_key=$(printf '%s' "$repo" | LC_ALL=C tr '[:upper:]' '[:lower:]')
manifest_required=true
if [ -z "$asset_dir" ] && [ "$rolling" = false ] && [ "$repo_key" = jihuayu/keel ]; then
    case "$version" in
        v0.1.0|v0.2.0) manifest_required=false ;;
    esac
fi
if [ "$manifest_required" = true ]; then
    get_asset manifest.json
    manifest_digest=$(read_release_json "$tmp/manifest.json")
fi

get_asset SHA256SUMS.txt
expected=$(LC_ALL=C awk -v name="$archive" '
    { sub(/\r$/, "") }
    length($1) != 64 || $1 !~ /^[a-f0-9]+$/ || $2 !~ /^[A-Za-z0-9._+-]+$/ ||
        $0 != $1 "  " $2 || seen[$2]++ { exit 1 }
    $2 == name { digest = $1 }
    END { if (digest == "") exit 1; print digest }
' "$tmp/SHA256SUMS.txt") || fail "invalid SHA256SUMS.txt or missing checksum for $archive"
[ -z "$manifest_digest" ] || [ "$expected" = "$manifest_digest" ] ||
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
[ -f "$package/bin/keelc" ] && [ ! -L "$package/bin/keelc" ] && [ -x "$package/bin/keelc" ] ||
    fail "archive does not contain executable bin/keelc"
[ -f "$package/lib/libkeel_rt.a" ] && [ ! -L "$package/lib/libkeel_rt.a" ] ||
    fail "archive does not contain lib/libkeel_rt.a"
[ -d "$package/std" ] || fail "archive does not contain std/"

# Merge shared trees without following symlinks already present in the prefix.
merge_directory() (
    for source in "$1"/* "$1"/.[!.]* "$1"/..?*; do
        entry_exists "$source" || continue
        destination=$2/${source##*/}
        if [ -d "$source" ] && [ ! -L "$source" ] &&
           [ -d "$destination" ] && [ ! -L "$destination" ]; then
            merge_directory "$source" "$destination" || exit 1
        else
            rm -rf -- "$destination" && cp -RP -- "$source" "$destination" || exit 1
        fi
    done
)

mkdir -p -- "$prefix"
lock="$prefix/.keel-install.lock"
mkdir -- "$lock" || fail "cannot start installation; check $lock"
transaction=$lock
mkdir -- "$transaction/new" "$transaction/old"

for directory in bin lib include std x; do
    source="$package/$directory"
    [ -d "$source" ] || continue
    [ ! -L "$source" ] || fail "archive contains a symlink in place of $directory/"
    destination="$prefix/$directory"
    staged="$transaction/new/$directory"
    case "$directory" in
        bin|lib|include)
            if entry_exists "$destination"; then
                [ -d "$destination" ] && [ ! -L "$destination" ] ||
                    fail "expected a directory at $destination"
                cp -RP -- "$destination" "$staged"
                merge_directory "$source" "$staged"
                continue
            fi
            ;;
    esac
    cp -RP -- "$source" "$staged"
done

for directory in bin lib include std x; do
    staged="$transaction/new/$directory"
    [ -d "$staged" ] || continue
    destination="$prefix/$directory"
    attempted="$directory $attempted"
    if entry_exists "$destination"; then
        mv -- "$destination" "$transaction/old/$directory"
    fi
    mv -- "$staged" "$destination"
done
committed=true

echo "Installed keelc ${version#v} into $prefix/bin/keelc"
echo "Installed lib/ into $prefix"
case ":$PATH:" in
    *":$prefix/bin:"*) ;;
    *) echo "Add the compiler to PATH:"; echo "  export PATH=\"$prefix/bin:\$PATH\"" ;;
esac
