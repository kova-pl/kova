#!/usr/bin/env bash
set -euo pipefail

# Existing release interface, shared with scripts/install.sh and release.yml:
#   [build_dir] [version], with an optional leading v (default 0.2.0).
#   keel-v<version>-<os>-<arch>.tar.gz contains one top-level directory
#   of the same name, with bin/keelc, lib/libkeel_rt.a and std/ beneath it.
#   Darwin/arm64 maps to macos-arm64; Linux/amd64 maps to linux-x86_64.
#   SHA256SUMS.txt uses sha256sum/shasum text records: digest, two spaces,
#   archive basename, newline. This script retains its existing behavior of
#   listing all matching tarballs already in KEEL_DIST_DIR; release.yml expects
#   the current platform record first, so release jobs must use a clean dist.
#   With a valid build directory, a bad version exits 2; missing inputs, smoke
#   failures and checksum errors fail the command. Output starts after smoke;
#   a later checksum failure can leave the archive in the distribution directory.
# The rolling-preview version/tag and distribution endpoint are not specified
# by these interfaces; do not infer them from the stable-release convention.

# macos-arm64-release uses the Homebrew LLVM_DIR and LLD_DIR cache defaults in
# CMakePresets.json. CMakeLists.txt finds LLVM, requires LLVM 23+, then finds LLD.
# A clean local ARM64 configure found LLVM 23.1.6 and LLD at those defaults.
# The original failure remains undiagnosed until its first CMake error and the
# LLVM_DIR and LLD_DIR entries from that run's CMakeCache.txt are available.
# For a follow-up fix, check the preset defaults in CMakePresets.json and the
# discovery hints and version check in CMakeLists.txt against the failing cache.
# The local Homebrew LLDConfig.cmake also requests an exact LLVM version match.

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
os=$(uname -s)
arch=$(uname -m)
case "$os" in
    Darwin) os=macos ;;
    Linux) os=linux ;;
    MINGW*|MSYS*|CYGWIN*) os=windows ;;
esac
case "$arch" in
    aarch64) arch=arm64 ;;
    amd64) arch=x86_64 ;;
esac
case "$os-$arch" in
    linux-x86_64) preset=linux-x64-release ;;
    windows-x86_64) preset=windows-x64-release ;;
    *) preset="$os-$arch-release" ;;
esac
build=$(cd -- "${1:-$root/build/$preset}" && pwd)
version=${2:-0.2.0}
version=${version#v}
if [[ $# -gt 2 || ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?$ ]]; then
    echo "Usage: $0 [build_dir] [version]" >&2
    exit 2
fi

name="keel-v$version-$os-$arch"
work=$(mktemp -d "$build/keel-package.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
package="$work/$name"
mkdir -p "$package/bin" "$package/lib"
suffix=
[[ "$os" != windows ]] || suffix=.exe
install -m 755 "$build/keelc$suffix" "$package/bin/keelc$suffix"
if [[ -f "$build/keel-obsd$suffix" ]]; then
    install -m 755 "$build/keel-obsd$suffix" "$package/bin/keel-obsd$suffix"
fi
for runtime_name in keel_rt keel_crypto_rt; do
    runtime="$build/lib$runtime_name.a"
    if [[ "$os" == windows && ! -f "$runtime" ]]; then runtime="$build/$runtime_name.lib"; fi
    install -m 644 "$runtime" "$package/lib/lib$runtime_name.a"
done
# Include all WASM packs, including the standalone and PIC math archives.
for archive in "$build"/libkeel_rt_{compact,obs_stub}.a "$build"/libkeel_rt_*_wasm*.a "$build"/libkeel_rt_wasip2.a; do
    if [[ -f "$archive" ]]; then
        install -m 644 "$archive" "$package/lib/${archive##*/}"
    fi
done
cp -R "$root/std" "$root/include" "$root/README.md" "$package/"

# A shared LLVM/LLD build must carry its non-system Mach-O dependencies.
bundle_macho() {
    local original=$1 target=$2 relative=$3
    local dep candidate leaf bundled id
    id=$(otool -D "$original" | sed -n '2p')
    while IFS= read -r dep; do
        [[ "$dep" != "$id" ]] || continue
        case "$dep" in
            /usr/lib/*|/System/Library/*) continue ;;
            @rpath/*)
                candidate="$(dirname -- "$original")/${dep#@rpath/}"
                if [[ ! -f "$candidate" ]]; then
                    while IFS= read -r rpath; do
                        rpath=${rpath/@loader_path/$(dirname -- "$original")}
                        rpath=${rpath/@executable_path/$build}
                        candidate="$rpath/${dep#@rpath/}"
                        [[ ! -f "$candidate" ]] || break
                    done < <(otool -l "$original" | awk '/cmd LC_RPATH/ { getline; getline; print $2 }')
                fi
                ;;
            @loader_path/*) candidate="$(dirname -- "$original")/${dep#@loader_path/}" ;;
            @executable_path/*) candidate="$build/${dep#@executable_path/}" ;;
            *) candidate=$dep ;;
        esac
        if [[ ! -f "$candidate" ]]; then
            echo "Cannot bundle $dep required by $original" >&2
            return 1
        fi
        leaf=${dep##*/}
        bundled="$package/lib/$leaf"
        if [[ ! -f "$bundled" ]]; then
            cp -L "$candidate" "$bundled"
            chmod u+w "$bundled"
            install_name_tool -id "@loader_path/$leaf" "$bundled"
            bundle_macho "$candidate" "$bundled" '@loader_path'
        fi
        install_name_tool -change "$dep" "$relative/$leaf" "$target"
    done < <(otool -L "$original" | sed -n '2,$s/^[[:space:]]*\(.*\) (compatibility version.*$/\1/p')
    codesign --force --sign - "$target" 2>/dev/null
}

if [[ "$os" == macos ]]; then
    bundle_macho "$package/bin/keelc" "$package/bin/keelc" '@loader_path/../lib'
    if [[ -f "$package/bin/keel-obsd" ]]; then
        bundle_macho "$package/bin/keel-obsd" "$package/bin/keel-obsd" '@loader_path/../lib'
    fi
fi
install -m 755 "$package/bin/keelc$suffix" "$package/bin/keelc-stage1$suffix"

archive="$name.tar.gz"
tar -czf "$work/$archive" -C "$work" "$name"
mkdir "$work/unpacked" "$work/clean"
tar -xzf "$work/$archive" -C "$work/unpacked"
(
    cd "$work/clean"
    export TMPDIR="$work/clean"
    compiler="$work/unpacked/$name/bin/keelc$suffix"
    "$compiler" --version | grep -E '^keelc [0-9]+\.[0-9]+\.[0-9]+ \(stage1 self-hosted\)$'
    "$compiler" init smoke
    "$compiler" fetch smoke --offline
    cat > smoke/src/main.keel <<'KEEL'
package smoke
import std.sync

pub fn main() -> i64 {
    let channel = Channel.create(1)
    channel.destroy()
    return 0
}
KEEL
    "$compiler" build smoke
    "$compiler" run smoke
    "$compiler" test smoke
    "$compiler" check smoke --emit-sema-json | python3 -c '
import json, sys
snapshot = json.load(sys.stdin)
assert snapshot["schema_version"] == 1 and not snapshot["diagnostics"]
for path in ("/std/sync/sync.keel",):
    assert any("/unpacked/" in file["path"] and file["path"].endswith(path)
               for file in snapshot["files"]), f"expected bundled {path}"
'
    node "$root/editors/vscode/test_lsp_stdio.mjs" "$compiler"
)

dist=${KEEL_DIST_DIR:-"$root/dist"}
mkdir -p "$dist"
mv -- "$work/$archive" "$dist/$archive"
(
    cd "$dist"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum keel-v*.tar.gz
    else
        shasum -a 256 keel-v*.tar.gz
    fi
) > "$work/SHA256SUMS.txt"
mv -- "$work/SHA256SUMS.txt" "$dist/SHA256SUMS.txt"
printf '%s\n' "$dist/$archive" "$dist/SHA256SUMS.txt"
