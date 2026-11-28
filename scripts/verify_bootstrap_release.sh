#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<EOF
Usage: $0 --archive <path-or-url> [--sha256 <expected>] [--sha256sums <file>]

An archive can be checked against a pinned digest, a SHA256SUMS or
SHA256SUMS.txt beside it, or an embedded manifest covering the extracted files.
For HTTP(S) URLs the verifier fetches a sibling checksum file by default.
An unpacked directory requires a manifest covering its files. --sha256sums
selects a local manifest and --sha256 pins the bytes of a packed archive.
EOF
}

fail() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

source_path=
expected=
manifest=
while [[ $# -gt 0 ]]; do
    case "$1" in
        --archive|--sha256|--sha256sums)
            [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || fail "$1 requires a value"
            case "$1" in
                --archive) source_path=$2 ;;
                --sha256) expected=$2 ;;
                --sha256sums) manifest=$2 ;;
            esac
            shift 2
            ;;
        -h|--help) usage; exit 0 ;;
        *) fail "unknown option $1" ;;
    esac
done
[[ -n "$source_path" ]] || { usage >&2; exit 2; }
digest_pattern='^[[:xdigit:]]{64}$'
record_pattern='^([[:xdigit:]]{64})[[:blank:]][ *](.+)$'
[[ -z "$expected" || "$expected" =~ $digest_pattern ]] || fail 'invalid SHA-256 digest'
if [[ -n "$manifest" ]]; then
    [[ -f "$manifest" ]] || fail "checksum manifest not found: $manifest"
    [[ "$manifest" = /* ]] || manifest="$PWD/$manifest"
fi
if command -v sha256sum >/dev/null 2>&1; then
    sha256=(sha256sum)
elif command -v shasum >/dev/null 2>&1; then
    sha256=(shasum -a 256)
else
    fail 'sha256sum or shasum is required'
fi

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
work=$(mktemp -d "${TMPDIR:-/tmp}/keel-bootstrap-release.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
work=$(cd -- "$work" && pwd -P)
unpacked="$work/unpacked"

find_manifest() {
    local name
    for name in SHA256SUMS SHA256SUMS.txt; do
        if [[ -f "$1/$name" ]]; then
            printf '%s\n' "$1/$name"
            return
        fi
    done
}

fetch() {
    curl --fail --silent --show-error --location --retry 3 \
        --proto '=http,https' --proto-redir '=http,https' --output "$2" -- "$1"
}

verify_digest() {
    local actual want
    actual=$("${sha256[@]}" < "$1") || fail "could not hash $1"
    want=$(printf '%s' "$2" | tr 'A-F' 'a-f')
    [[ "${actual%% *}" == "$want" ]] || fail "SHA-256 mismatch for $1"
}

verify_archive_manifest() {
    local line filename digest= found=
    while IFS= read -r line || [[ -n "$line" ]]; do
        line=${line%$'\r'}
        [[ "$line" =~ $record_pattern ]] || fail "invalid checksum record in $manifest"
        filename=${BASH_REMATCH[2]}
        if [[ "${filename#./}" == "$name" ]]; then
            [[ -z "$found" ]] || fail "duplicate checksum for $name in $manifest"
            digest=${BASH_REMATCH[1]}
            found=1
        fi
    done < "$manifest"
    [[ -n "$found" ]] || fail "$name is missing from $manifest"
    verify_digest "$archive" "$digest"
}

verify_package_manifest() (
    local line filename digest
    cd -- "$package"
    [[ -z $(find . ! -type d ! -type f -print -quit) ]] ||
        fail 'a file manifest requires regular files and directories'
    : > "$work/verified"
    while IFS= read -r line || [[ -n "$line" ]]; do
        line=${line%$'\r'}
        [[ "$line" =~ $record_pattern ]] || fail "invalid checksum record in $1"
        digest=${BASH_REMATCH[1]}
        filename=${BASH_REMATCH[2]#./}
        case "/$filename/" in
            //*|*/../*|*/./*|*//*) fail "invalid manifest path: $filename" ;;
        esac
        [[ -f "$filename" ]] || fail "manifest file not found: $filename"
        verify_digest "$filename" "$digest"
        printf './%s\n' "$filename" >> "$work/verified"
    done < "$1"
    find . -type f ! -path ./SHA256SUMS ! -path ./SHA256SUMS.txt -print |
        LC_ALL=C sort > "$work/payload"
    LC_ALL=C sort "$work/verified" | cmp -s - "$work/payload" ||
        fail "manifest must cover each package file once: $1"
)

archive=
if [[ -d "$source_path" ]]; then
    [[ -z "$expected" ]] || fail '--sha256 requires a packed archive'
    source_path=$(cd -- "$source_path" && pwd -P)
    cp -RP -- "$source_path" "$unpacked"
else
    archive="$work/archive"
    mkdir -- "$unpacked"
    case "$source_path" in
        http://*|https://*)
            url_path=${source_path%%[?#]*}
            name=${url_path##*/}
            [[ -n "$name" && "$name" != . && "$name" != .. ]] || fail 'URL requires an archive filename'
            fetch "$source_path" "$archive"
            if [[ -z "$expected" && -z "$manifest" ]]; then
                manifest="$work/downloaded-sums"
                fetch "${url_path%/*}/SHA256SUMS.txt" "$manifest" ||
                    fetch "${url_path%/*}/SHA256SUMS" "$manifest"
            fi
            ;;
        *)
            [[ -f "$source_path" ]] || fail "archive not found: $source_path"
            name=${source_path##*/}
            cp -- "$source_path" "$archive"
            if [[ -z "$expected" && -z "$manifest" ]]; then
                manifest=$(find_manifest "$(dirname -- "$source_path")")
            fi
            ;;
    esac
    if [[ -n "$expected" ]]; then
        verify_digest "$archive" "$expected"
    fi
    if [[ -n "$manifest" ]]; then
        verify_archive_manifest
    fi
    case "$name" in
        *.zip|*.ZIP) unzip -q "$archive" -d "$unpacked" </dev/null ;;
        *) tar -xf "$archive" -C "$unpacked" --no-same-owner --no-same-permissions ;;
    esac
fi

package="$unpacked"
if [[ ! -d "$package/bin" ]]; then
    shopt -s nullglob
    packages=("$unpacked"/*/bin)
    [[ ${#packages[@]} -eq 1 ]] || fail 'expected one package containing bin/keelc'
    package=${packages[0]%/bin}
fi
[[ ! -L "$package" && ! -L "$package/bin" ]] || fail 'invalid package directory'

if [[ -z "$archive" ]]; then
    manifest=${manifest:-$(find_manifest "$package")}
    [[ -n "$manifest" ]] || fail 'missing SHA256SUMS for unpacked package'
    verify_package_manifest "$manifest"
else
    embedded=$(find_manifest "$package")
    [[ -n "$expected" || -n "$manifest" || -n "$embedded" ]] || fail 'missing SHA256SUMS for archive'
    if [[ -n "$embedded" ]]; then
        verify_package_manifest "$embedded"
    fi
fi

compiler="$package/bin/keelc"
[[ -f "$compiler" && -x "$compiler" && ! -L "$compiler" ]] || fail 'package is missing executable bin/keelc'
rsp="$package/bin/keel_backend_libs.rsp"
# Core release packages rely on the fresh CMake build to supply its own response file.
if [[ -e "$rsp" || -L "$rsp" ]]; then
    [[ -f "$rsp" && ! -L "$rsp" && -r "$rsp" ]] || fail "invalid response file: $rsp"
    absolute_path="(^|[[:space:]\"'=,@:]|-L|-F|-R)(/|[A-Za-z]:[/\\\\]|\\\\\\\\)"
    if LC_ALL=C grep -En -- "$absolute_path" "$rsp"; then
        fail "absolute path in $rsp"
    elif [[ $? -ne 1 ]]; then
        fail "could not audit $rsp"
    fi
fi

mkdir -- "$work/tmp"
export TMPDIR="$work/tmp"
(cd -- "$work" && "$compiler" --version) |
    grep -E '^keelc [0-9]+\.[0-9]+\.[0-9]+ \(stage1 self-hosted\)$' ||
    fail 'expected the packaged Stage-1 self-hosted compiler'
cmake -S "$root" -B "$work/build" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DKEEL_BOOTSTRAP_FROM_SEED=OFF -DKEEL_LEGACY_STAGE0=OFF -DKEELC_BOOTSTRAP="$compiler"
cmake --build "$work/build" --target keelc
bash "$root/scripts/verify_bootstrap.sh" "$work/build"
