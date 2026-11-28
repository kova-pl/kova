#!/bin/sh
# Install the published Kovar compiler for macOS arm64 or Linux x86_64.
set -eu

repo=${KOVAR_REPO:-jihuayu/kovar}
version=${KOVAR_VERSION:-v0.3.0}
prefix=${KOVAR_HOME:-${KOVAR_PREFIX:-"$HOME/.kovar"}}

usage() {
    echo "usage: $0 [--version <vX.Y.Z>] [--prefix <dir>]" >&2
    echo "env: KOVAR_VERSION, KOVAR_REPO, KOVAR_HOME, KOVAR_PREFIX" >&2
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --version)
            [ "$#" -ge 2 ] || { usage; exit 2; }
            version=$2
            shift 2
            ;;
        --prefix)
            [ "$#" -ge 2 ] || { usage; exit 2; }
            prefix=$2
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            usage
            exit 2
            ;;
    esac
done

while [ "$prefix" != "/" ] && [ "${prefix%/}" != "$prefix" ]; do
    prefix=${prefix%/}
done
[ -n "$prefix" ] || {
    echo "error: install prefix must not be empty" >&2
    exit 2
}
[ "$prefix" != "/" ] || {
    echo "error: refusing to install into /" >&2
    exit 2
}

case "$version" in
    v*) version_number=${version#v} ;;
    *) version_number=$version; version="v$version" ;;
esac
case "$version_number" in
    *[!0-9A-Za-z.+-]*) echo "error: invalid version '$version'" >&2; exit 2 ;;
esac
if ! printf '%s\n' "$version_number" | LC_ALL=C grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?$'; then
    echo "error: invalid version '$version'" >&2
    exit 2
fi

os=$(uname -s)
arch=$(uname -m)
case "$os" in
    Darwin)
        [ "$arch" = arm64 ] || {
            echo "error: macOS release packages support arm64 only (found $arch)" >&2
            exit 1
        }
        platform=macos-arm64
        ;;
    Linux)
        [ "$arch" = x86_64 ] || [ "$arch" = amd64 ] || {
            echo "error: Linux release packages support x86_64 only (found $arch)" >&2
            exit 1
        }
        platform=linux-x86_64
        ;;
    *)
        echo "error: unsupported operating system '$os'" >&2
        exit 1
        ;;
esac

name="kovar-v$version_number-$platform"
archive="$name.tar.gz"
base="https://github.com/$repo/releases/download/$version"
tmp=$(mktemp -d "${TMPDIR:-/tmp}/kovar-install.XXXXXX")
stage=
backup=
journal=
merge_active=0
merge_no_clobber=0
cleanup() {
    status=$?
    set +e
    trap - EXIT INT TERM
    if [ "$merge_active" = 1 ]; then
        if ! rollback_merge; then
            echo "error: failed to roll back the partial installation" >&2
            [ -z "$backup" ] || echo "  backup retained at $backup" >&2
            [ "$status" -ne 0 ] || status=1
            backup=
        fi
    fi
    rm -rf "$tmp"
    [ -z "$stage" ] || rm -rf "$stage"
    [ -z "$backup" ] || rm -rf "$backup"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

fetch() {
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "$1" -o "$2"
    elif command -v wget >/dev/null 2>&1; then
        wget -q "$1" -O "$2"
    else
        echo "error: curl or wget is required" >&2
        exit 1
    fi
}

echo "Downloading $base/$archive"
fetch "$base/$archive" "$tmp/$archive"
checksums=SHA256SUMS.txt
if ! fetch "$base/$checksums" "$tmp/checksums" 2>/dev/null; then
    checksums=SHA256SUMS
    fetch "$base/$checksums" "$tmp/checksums"
fi

expected=$(LC_ALL=C awk -v name="$archive" '$2 == name { print tolower($1); exit }' "$tmp/checksums")
if ! printf '%s\n' "$expected" | LC_ALL=C grep -Eq '^[0-9a-f]{64}$'; then
    echo "error: no valid SHA-256 for $archive in $checksums" >&2
    exit 1
fi
if command -v sha256sum >/dev/null 2>&1; then
    actual=$(sha256sum "$tmp/$archive" | awk '{print $1}')
else
    actual=$(shasum -a 256 "$tmp/$archive" | awk '{print $1}')
fi
[ "$actual" = "$expected" ] || {
    echo "error: SHA-256 mismatch for $archive" >&2
    echo "  expected: $expected" >&2
    echo "  actual:   $actual" >&2
    exit 1
}

tar -xzf "$tmp/$archive" -C "$tmp"
[ -x "$tmp/$name/bin/kovar" ] || {
    echo "error: archive does not contain bin/kovar" >&2
    exit 1
}
[ -f "$tmp/$name/lib/libkovar_rt.a" ] || {
    echo "error: archive does not contain lib/libkovar_rt.a" >&2
    exit 1
}
[ -d "$tmp/$name/std" ] || {
    echo "error: archive does not contain std/" >&2
    exit 1
}

mkdir -p "$prefix"
stage=$(mktemp -d "$prefix/.kovar-install.XXXXXX")
backup=$(mktemp -d "$prefix/.kovar-rollback.XXXXXX")
journal="$backup/journal"
: > "$journal"
install -d "$stage/bin" "$stage/lib"
install -m 755 "$tmp/$name/bin/kovar" "$stage/bin/kovar"
for companion in kovar-ui kovar-obsd kovar-seed-boot; do
    [ -f "$tmp/$name/bin/$companion" ] || continue
    install -m 755 "$tmp/$name/bin/$companion" "$stage/bin/$companion"
done
for library in "$tmp/$name"/lib/*; do
    [ -e "$library" ] || continue
    cp -R "$library" "$stage/lib/"
done
for seed in stage1_seed.ll stage1_seed.kir; do
    [ -f "$tmp/$name/bootstrap/$seed" ] || continue
    install -d "$stage/bootstrap"
    install -m 644 "$tmp/$name/bootstrap/$seed" "$stage/bootstrap/$seed"
    break
done
for packages in std x; do
    [ -d "$tmp/$name/$packages" ] || continue
    cp -R "$tmp/$name/$packages" "$stage/$packages"
done
[ ! -d "$tmp/$name/include" ] || cp -R "$tmp/$name/include" "$stage/"

# Earlier installers also marked shared prefixes. Merge the payload even when
# a marker exists, and leave every directory and unlisted path in place.
record_operation() {
    printf '%s\t%s\n' "$1" "$2" >> "$journal"
}

rollback_merge() {
    while IFS="$(printf '\t')" read -r operation relative; do
        [ "$operation" = new ] || continue
        [ -z "$relative" ] || rm -rf "$prefix/$relative" || return 1
    done < "$journal"
    while IFS="$(printf '\t')" read -r operation relative; do
        [ "$operation" = replace ] || continue
        [ -n "$relative" ] || continue
        saved="$backup/files/$relative"
        if [ -e "$saved" ] || [ -L "$saved" ]; then
            target="$prefix/$relative"
            case "$relative" in
                */*) mkdir -p "$prefix/${relative%/*}" || return 1 ;;
            esac
            rm -rf "$target" || return 1
            mv "$saved" "$target" || return 1
        fi
    done < "$journal"
}

merge_entry() {
    if [ -d "$1" ] && [ ! -L "$1" ]; then
        if [ -L "$2" ]; then
            echo "error: refusing to merge into symlink '$2'" >&2
            return 1
        fi
        if [ -e "$2" ] && [ ! -d "$2" ]; then
            echo "error: refusing to merge into non-directory '$2'" >&2
            return 1
        fi
        if [ ! -d "$2" ]; then
            relative=${2#"$prefix"/}
            record_operation new "$relative"
            mkdir "$2" || return 1
        fi
        for child in "$1"/* "$1"/.[!.]* "$1"/..?*; do
            [ -e "$child" ] || [ -L "$child" ] || continue
            merge_entry "$child" "$2/${child##*/}"
        done
    elif [ -d "$2" ]; then
        echo "error: refusing to replace directory '$2'" >&2
        return 1
    else
        if [ "$merge_no_clobber" = 1 ] && { [ -e "$2" ] || [ -L "$2" ]; }; then
            return 0
        fi
        relative=${2#"$prefix"/}
        if [ -e "$2" ] || [ -L "$2" ]; then
            record_operation replace "$relative"
            case "$relative" in
                */*) mkdir -p "$backup/files/${relative%/*}" ;;
                *) mkdir -p "$backup/files" ;;
            esac
            mv "$2" "$backup/files/$relative" || return 1
        else
            record_operation new "$relative"
        fi
        mv -f "$1" "$2" || return 1
    fi
}

merge_active=1
for entry in lib std x bootstrap include bin; do
    [ -d "$stage/$entry" ] || continue
    merge_entry "$stage/$entry" "$prefix/$entry"
done
# A shared prefix may already have its own top-level README.
if [ -f "$tmp/$name/README.md" ] && [ ! -e "$prefix/README.md" ] && [ ! -L "$prefix/README.md" ]; then
    cp "$tmp/$name/README.md" "$stage/README.md"
    merge_no_clobber=1
    merge_entry "$stage/README.md" "$prefix/README.md"
    merge_no_clobber=0
fi
printf 'version=%s\nplatform=%s\n' "$version_number" "$platform" > "$stage/.kovar-install"
merge_entry "$stage/.kovar-install" "$prefix/.kovar-install"
merge_active=0

for packages in std x; do
    [ -d "$prefix/$packages" ] || continue
    echo "Installed $packages/ into $prefix"
done

echo "Installed kovar $version_number into $prefix/bin/kovar"
echo "Installed lib/ and support files into $prefix"
case ":$PATH:" in
    *":$prefix/bin:"*) ;;
    *) echo "Add the compiler to PATH:"; echo "  export PATH=\"$prefix/bin:\$PATH\"" ;;
esac
