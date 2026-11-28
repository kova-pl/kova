#!/usr/bin/env bash
set -euo pipefail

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
version=${2:-0.3.0}
version=${version#v}
if [[ $# -gt 2 || ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?$ ]]; then
    echo "Usage: $0 [build_dir] [version]" >&2
    exit 2
fi

name="kovar-v$version-$os-$arch"
work=$(mktemp -d "$build/kovar-package.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
package="$work/$name"
mkdir -p "$package/bin" "$package/lib"
suffix=
[[ "$os" != windows ]] || suffix=.exe
for executable in kovar keelc keel-llvm-compile-worker; do
    install -m 755 "$build/$executable$suffix" "$package/bin/$executable$suffix"
done
for companion in kovar-ui kovar-obsd keel-obsd kovar-seed-boot; do
    if [[ -f "$build/$companion$suffix" ]]; then
        install -m 755 "$build/$companion$suffix" "$package/bin/$companion$suffix"
    fi
done
for runtime_name in kovar_rt kovar_crypto_rt kovar_rt_compact kovar_rt_obs_stub; do
    runtime="$build/lib$runtime_name.a"
    if [[ "$os" == windows && ! -f "$runtime" ]]; then runtime="$build/$runtime_name.lib"; fi
    if [[ "$runtime_name" == kovar_rt || "$runtime_name" == kovar_crypto_rt || -f "$runtime" ]]; then
        install -m 644 "$runtime" "$package/lib/lib$runtime_name.a"
    fi
done
# The compiler companion still looks up the legacy archive and shared names.
for runtime_name in keel_rt keel_crypto_rt keel_rt_compact keel_rt_obs_stub; do
    runtime="$build/lib$runtime_name.a"
    if [[ "$os" == windows && ! -f "$runtime" ]]; then runtime="$build/$runtime_name.lib"; fi
    install -m 644 "$runtime" "$package/lib/lib$runtime_name.a"
done
for runtime in "$build"/libkeel_rt_shared.* "$build"/keel_rt_shared.dll "$build"/keel_rt_shared.lib; do
    if [[ -f "$runtime" ]]; then install -m 755 "$runtime" "$package/lib/${runtime##*/}"; fi
done
# Include all WASM packs, including the standalone and PIC math archives.
for archive in "$build"/lib{kovar,keel}_rt_*_wasm*.a "$build"/lib{kovar,keel}_rt_wasip2.a; do
    if [[ -f "$archive" ]]; then
        install -m 644 "$archive" "$package/lib/${archive##*/}"
    fi
done
cp -R "$root/std" "$root/include" "$root/README.md" "$package/"
for seed in stage1_seed.ll stage1_seed.kir; do
    if [[ -f "$root/bootstrap/$seed" ]]; then
        mkdir -p "$package/bootstrap"
        install -m 644 "$root/bootstrap/$seed" "$package/bootstrap/$seed"
        break
    fi
done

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
    for executable in "$package/bin/"*; do
        bundle_macho "$executable" "$executable" '@loader_path/../lib'
    done
fi
install -m 755 "$package/bin/kovar$suffix" "$package/bin/kovar-stage1$suffix"

archive="$name.tar.gz"
tar -czf "$work/$archive" -C "$work" "$name"
mkdir "$work/unpacked" "$work/clean"
tar -xzf "$work/$archive" -C "$work/unpacked"
(
    cd "$work/clean"
    export TMPDIR="$work/clean"
    compiler="$work/unpacked/$name/bin/kovar$suffix"
    "$compiler" --version | grep -E '^kovar [0-9]+\.[0-9]+\.[0-9]+$'
    "$compiler" init smoke
    "$compiler" fetch smoke --offline
    cat > smoke/src/main.kova <<'KOVAR'
package smoke
import std.sync

pub fn main() -> i64 {
    let channel = Channel.create(1)
    channel.destroy()
    return 0
}
KOVAR
    "$compiler" build smoke
    "$compiler" run smoke
    "$compiler" test smoke
    "$compiler" check smoke --emit-sema-json | python3 -c '
import json, sys
snapshot = json.load(sys.stdin)
assert snapshot["schema_version"] == 1 and not snapshot["diagnostics"]
assert any("/unpacked/" in file["path"] and
           file["path"].endswith(("/std/sync/sync.keel", "/std/sync/sync.kova"))
           for file in snapshot["files"]), "expected bundled std.sync"
'
    node "$root/editors/vscode/test_lsp_stdio.mjs" "$compiler"
)

dist=${KOVAR_DIST_DIR:-"$root/dist"}
mkdir -p "$dist"
mv -- "$work/$archive" "$dist/$archive"
(
    cd "$dist"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum kovar-v*.tar.gz
    else
        shasum -a 256 kovar-v*.tar.gz
    fi
) > "$work/SHA256SUMS.txt"
mv -- "$work/SHA256SUMS.txt" "$dist/SHA256SUMS.txt"
printf '%s\n' "$dist/$archive" "$dist/SHA256SUMS.txt"
