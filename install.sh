#!/bin/sh
# Install the published Kovar compiler for macOS arm64 or Linux x86_64.
set -eu

repo=${KOVAR_REPO:-jihuayu/kovar}
version=${KOVAR_VERSION:-v0.3.0}
prefix=${KOVAR_PREFIX:-"$HOME/.local"}

usage() {
    echo "usage: $0 [--version <vX.Y.Z>] [--prefix <dir>]" >&2
    echo "env: KOVAR_VERSION, KOVAR_REPO, KOVAR_PREFIX" >&2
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
trap 'rm -rf "$tmp"' EXIT INT TERM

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

install -d "$prefix/bin" "$prefix/lib" "$prefix/std"
install -m 755 "$tmp/$name/bin/kovar" "$prefix/bin/kovar"
for companion in kovar-ui kovar-obsd kovar-seed-boot; do
    [ -f "$tmp/$name/bin/$companion" ] || continue
    install -m 755 "$tmp/$name/bin/$companion" "$prefix/bin/$companion"
done
for library in "$tmp/$name"/lib/*; do
    [ -e "$library" ] || continue
    cp -R "$library" "$prefix/lib/"
done
for seed in stage1_seed.ll stage1_seed.kir; do
    [ -f "$tmp/$name/bootstrap/$seed" ] || continue
    install -d "$prefix/bootstrap"
    install -m 644 "$tmp/$name/bootstrap/$seed" "$prefix/bootstrap/$seed"
    break
done
for packages in std x; do
    [ -d "$tmp/$name/$packages" ] || continue
    rm -rf "$prefix/$packages"
    cp -R "$tmp/$name/$packages" "$prefix/$packages"
    echo "Installed $packages/ into $prefix"
done

echo "Installed kovar $version_number into $prefix/bin/kovar"
echo "Installed lib/ into $prefix"
case ":$PATH:" in
    *":$prefix/bin:"*) ;;
    *) echo "Add the compiler to PATH:"; echo "  export PATH=\"$prefix/bin:\$PATH\"" ;;
esac
