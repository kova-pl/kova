#!/usr/bin/env bash
set -euo pipefail

# Release interface used by release.yml and setup-kova:
#   [build_dir] [version] [target], with an optional leading v or release/
#   (default 0.4.3). The target defaults to KOVA_TARGET, then the native host.
#   kova-v<version>-<target>.tar.gz|zip contains one top-level directory with
#   bin/kova, optional bin/kova-obsd, runtime archives and bundled std/include
#   trees. Targets are macos-arm64, linux-x86_64, linux-aarch64 and
#   windows-x86_64; linux-arm64 is normalized to linux-aarch64.
#   SHA256SUMS.txt uses sha256sum/shasum text records: digest, two spaces,
#   archive basename, newline, sorted by basename. KOVA_DIST_DIR sets the
#   destination directory (default <repo>/dist).

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
os=$(uname -s)
arch=$(uname -m)
case "$os" in
    Darwin) os=macos ;;
    Linux) os=linux ;;
    MINGW*|MSYS*|CYGWIN*) os=windows ;;
esac
case "$arch" in
    aarch64|arm64) arch=aarch64 ;;
    amd64) arch=x86_64 ;;
esac
case "$os-$arch" in
    macos-aarch64) host_target=macos-arm64 ;;
    linux-aarch64) host_target=linux-aarch64 ;;
    linux-x86_64) host_target=linux-x86_64 ;;
    windows-x86_64) host_target=windows-x86_64 ;;
    *) host_target=$os-$arch ;;
esac
target=${3:-${KOVA_TARGET:-$host_target}}
case "$target" in
    linux-x64) target=linux-x86_64 ;;
    linux-arm64) target=linux-aarch64 ;;
    macos-aarch64) target=macos-arm64 ;;
    windows-x64) target=windows-x86_64 ;;
esac
case "$target" in
    macos-arm64|linux-aarch64|linux-x86_64|windows-x86_64) ;;
    *) echo "Unsupported release target: $target" >&2; exit 2 ;;
esac
[[ "$target" == "$host_target" ]] ||
    { echo "Release target $target does not match native host $host_target" >&2; exit 2; }
case "$target" in
    linux-*) preset=linux-x64-release ;;
    macos-arm64) preset=macos-arm64-release ;;
    windows-x86_64) preset=windows-x64-release ;;
esac
build=$(cd -- "${1:-$root/build/$preset}" && pwd)
version=${2:-0.4.3}
version=${version#release/}
version=${version#v}
if [[ $# -gt 3 || ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?$ ]]; then
    echo "Usage: $0 [build_dir] [version] [target]" >&2
    exit 2
fi

target_extension() {
    case "$1" in
        windows-x86_64) echo zip ;;
        *) echo tar.gz ;;
    esac
}

target_suffix() {
    case "$1" in
        windows-x86_64) echo .exe ;;
        *) echo ;;
    esac
}

extension=$(target_extension "$target")
suffix=$(target_suffix "$target")
name="kova-v$version-$target"
work=$(mktemp -d "$build/kova-package.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
package="$work/$name"
mkdir -p "$package/bin" "$package/lib"

compiler="$build/kova$suffix"
[[ -f "$compiler" ]] ||
    { echo "No kova compiler found in $build" >&2; exit 1; }
install -m 755 "$compiler" "$package/bin/kova$suffix"
if [[ -f "$build/kova-obsd$suffix" ]]; then
    install -m 755 "$build/kova-obsd$suffix" "$package/bin/kova-obsd$suffix"
fi

for runtime_name in keel_rt keel_crypto_rt; do
    runtime="$build/lib$runtime_name.a"
    if [[ "$target" == windows-x86_64 && ! -f "$runtime" ]]; then runtime="$build/$runtime_name.lib"; fi
    install -m 644 "$runtime" "$package/lib/lib$runtime_name.a"
done
# Include all WASM packs, including the standalone and PIC math archives.
for runtime_glob in "$build"/libkeel_rt_{compact,obs_stub}.a "$build"/libkeel_rt_*_wasm*.a \
        "$build"/libkeel_rt_wasip2.a "$build"/libkova_rt_*_wasm*.a "$build"/libkova_rt_wasip2.a; do
    if [[ -f "$runtime_glob" ]]; then
        install -m 644 "$runtime_glob" "$package/lib/${runtime_glob##*/}"
    fi
done
if [[ -d "$build/sysroot" ]]; then
    cp -R "$build/sysroot" "$package/lib/sysroot"
elif [[ "${KOVA_SKIP_SYSROOT_STUBS:-0}" != "1" ]] && { [[ "$target" == macos-arm64 ]] || [[ -n "${KOVA_MUSL_SYSROOT:-}" ]] || [[ -d "/usr/lib/${arch}-linux-musl" ]]; }; then
    python3 "$root/scripts/build_sysroot_stubs.py" --output-dir "$package/lib/sysroot" --target "$target"
fi
cp -R "$root/std" "$root/x" "$root/include" "$package/"
for asset in README.md LICENSE LICENSE-APACHE LICENSE-MIT; do
    [[ -f "$root/$asset" ]] && cp "$root/$asset" "$package/"
done

# A shared LLVM/LLD build must carry its non-system Mach-O dependencies until S5 purges bundle_macho.
bundle_macho() {
    local original=$1 target=$2 relative=$3
    local dep candidate leaf bundled id rpath
    local has_dependencies=false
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
        has_dependencies=true
        bundled="$package/lib/$leaf"
        if [[ ! -f "$bundled" ]]; then
            cp -L "$candidate" "$bundled"
            chmod u+w "$bundled"
            install_name_tool -id "@loader_path/$leaf" "$bundled"
            bundle_macho "$candidate" "$bundled" '@loader_path'
        fi
        install_name_tool -change "$dep" "$relative/$leaf" "$target"
    done < <(otool -L "$original" | sed -n '2,$s/^[[:space:]]*\(.*\) (compatibility version.*$/\1/p')
    if [[ "$relative" == '@rpath' && "$has_dependencies" == true ]]; then
        while IFS= read -r rpath; do
            install_name_tool -delete_rpath "$rpath" "$target"
        done < <(otool -l "$target" | awk '/cmd LC_RPATH/ { getline; getline; sub(/^ *path /, ""); sub(/ \(offset.*$/, ""); print }')
        install_name_tool -add_rpath '@loader_path' -add_rpath '@loader_path/../lib' "$target"
    fi
    codesign --force --sign - "$target" 2>/dev/null
}

if [[ "$os" == macos ]]; then
    bundle_macho "$package/bin/kova$suffix" "$package/bin/kova$suffix" '@rpath'
    if [[ -f "$package/bin/kova-obsd" ]]; then
        bundle_macho "$package/bin/kova-obsd" "$package/bin/kova-obsd" '@loader_path/../lib'
    fi
fi

archive="$name.$extension"
if [[ "$extension" == zip ]]; then
    (cd "$work" && zip -q -r "$archive" "$name")
else
    # macOS bsdtar writes AppleDouble ._ members for files carrying extended
    # attributes. Keep those metadata sidecars out of the public archive.
    COPYFILE_DISABLE=1 tar -czf "$work/$archive" -C "$work" "$name"
fi
mkdir "$work/unpacked" "$work/clean"
if [[ "$extension" == zip ]]; then
    unzip -q "$work/$archive" -d "$work/unpacked"
else
    tar -xzf "$work/$archive" -C "$work/unpacked"
fi
(
    cd "$work/clean"
    export TMPDIR="$work/clean"
    compiler="$work/unpacked/$name/bin/kova$suffix"
    test ! -e "$work/unpacked/$name/bin/keelc$suffix"
    test ! -e "$work/unpacked/$name/bin/keel-obsd$suffix"
    "$compiler" --version | grep -E '^kova [0-9]+\.[0-9]+\.[0-9]+ \(stage1 self-hosted\)$'
    if [[ -f "$work/unpacked/$name/bin/kova-obsd$suffix" ]]; then
        "$work/unpacked/$name/bin/kova-obsd$suffix" --version | grep -E '^kova-obsd [0-9]+\.[0-9]+\.[0-9]+'
    fi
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
    for mode in -O0 --release; do
        "$compiler" build smoke "$mode"
        "$compiler" run smoke "$mode"
    done
    "$compiler" test smoke
    "$compiler" check smoke --emit-sema-json | python3 -c '
from pathlib import Path
import json, sys

snapshot = json.load(sys.stdin)
if snapshot["schema_version"] != 1 or snapshot["diagnostics"]:
    sys.exit("Package smoke semantic check failed.")
expected = Path(sys.argv[1]).resolve()
source_dir = Path("smoke/src")
if not any((source_dir / file["path"]).resolve() == expected for file in snapshot["files"]):
    sys.exit(f"Package smoke expected bundled {expected} in the semantic snapshot.")
' "$work/unpacked/$name/std/sync/sync.keel"
    node "$root/editors/vscode/test_lsp_stdio.mjs" "$compiler"
)

dist=${KOVA_DIST_DIR:-"$root/dist"}
mkdir -p "$dist"
publish_release() {
    local work=$1 archive=$2 dist=$3
    local destination existing
    local -a checksum
    if command -v sha256sum >/dev/null 2>&1; then
        checksum=(sha256sum)
    else
        checksum=(shasum -a 256)
    fi
    for destination in "$dist/$archive" "$dist/SHA256SUMS.txt"; do
        if [[ -d "$destination" ]]; then
            printf 'Cannot publish release file to a directory: %s\n' "$destination" >&2
            exit 1
        fi
    done
    {
        (cd "$work" && "${checksum[@]}" "$archive")
        (
            cd "$dist"
            shopt -s nullglob
            for existing in kova-v*.{tar.gz,zip}; do
                [[ -f "$existing" && "$existing" != "$archive" ]] || continue
                "${checksum[@]}" "$existing"
            done
        )
    } | LC_ALL=C sort -k2,2 > "$work/SHA256SUMS.txt"
    mv -- "$work/$archive" "$dist/$archive"
    mv -- "$work/SHA256SUMS.txt" "$dist/SHA256SUMS.txt"
    if command -v sha256sum >/dev/null 2>&1; then
        (cd "$dist" && sha256sum --check --strict SHA256SUMS.txt >/dev/null)
    else
        (cd "$dist" && shasum -a 256 --check --strict SHA256SUMS.txt >/dev/null)
    fi
}

lock_file="$dist/.kova-package.lock"
if [[ "$os" == windows ]]; then
    {
        printf 'set -euo pipefail\n'
        declare -f publish_release
        printf 'publish_release %q %q %q\n' "$work" "$archive" "$dist"
    } > "$work/publish.sh"
    lock_path=$(cygpath -aw "$lock_file")
    bash_path=$(cygpath -aw "${BASH%.exe}.exe")
    publish_path=$(cygpath -am "$work/publish.sh")
    KOVA_PACKAGE_LOCK_PATH="$lock_path" KOVA_PACKAGE_BASH_PATH="$bash_path" \
        KOVA_PACKAGE_PUBLISH_PATH="$publish_path" \
        powershell.exe -NoProfile -NonInteractive -Command '
            $ErrorActionPreference = [System.Management.Automation.ActionPreference]::Stop
            $lock = $null
            while ($null -eq $lock) {
                try {
                    $lock = [IO.File]::Open(
                        $env:KOVA_PACKAGE_LOCK_PATH,
                        [IO.FileMode]::OpenOrCreate,
                        [IO.FileAccess]::ReadWrite,
                        [IO.FileShare]::None)
                } catch [IO.IOException] {
                    if (($_.Exception.GetBaseException().HResult -band 0xffff) -ne 32) { throw }
                    Start-Sleep -Milliseconds 100
                }
            }
            try {
                & $env:KOVA_PACKAGE_BASH_PATH $env:KOVA_PACKAGE_PUBLISH_PATH
                exit $LASTEXITCODE
            } finally {
                $lock.Dispose()
            }
        '
else
    (
        python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'
        publish_release "$work" "$archive" "$dist"
    ) 9>> "$lock_file"
fi
printf '%s\n' "$dist/$archive" "$dist/SHA256SUMS.txt"
