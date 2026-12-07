#!/usr/bin/env bash
set -euo pipefail

# Release interface used by release.yml and setup-kova:
#   [build_dir] [version] [target], with an optional leading v or release/
#   (default 0.2.0). The target defaults to KOVA_TARGET, KEEL_TARGET, then the
#   native host. kova-v<version>-<target>.tar.gz|zip contains one top-level
#   directory with bin/kova, its bin/keelc compatibility alias, runtime
#   archives and bundled std/include trees. The archive root contains
#   kova/kova.exe and the libraries it needs. Set KEEL_STD_DIR to the versioned
#   tree's std/ when building through this entry point. A keel-v* archive
#   with the legacy directory name is also produced for scripts/install.*.
#   Targets are macos-arm64, linux-x86_64, linux-aarch64 and windows-x86_64;
#   linux-arm64 is accepted as a transition alias.
#   SHA256SUMS.txt uses sha256sum/shasum text records: digest, two spaces,
#   archive basename, newline, sorted by basename. KOVA_DIST_DIR takes
#   precedence over the historical KOVAR_DIST_DIR and KEEL_DIST_DIR names.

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
target=${3:-${KOVA_TARGET:-${KEEL_TARGET:-$host_target}}}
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
version=${2:-0.2.0}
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

# KOV-836 renames the driver to kova. Keep packaging usable on both sides of
# that cut-over, while publishing the final bin/kova entry point.
compiler=
for candidate in kova keelc kovar; do
    if [[ -f "$build/$candidate$suffix" ]]; then
        compiler="$build/$candidate$suffix"
        break
    fi
done
[[ -n "$compiler" ]] ||
    { echo "No kova, keelc or kovar compiler found in $build" >&2; exit 1; }
install -m 755 "$compiler" "$package/bin/kova$suffix"
for companion in kova-obsd keel-obsd kovar-obsd; do
    if [[ -f "$build/$companion$suffix" ]]; then
        install -m 755 "$build/$companion$suffix" "$package/bin/$companion$suffix"
    fi
done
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
cp -R "$root/std" "$root/x" "$root/include" "$package/"
for asset in README.md LICENSE LICENSE-APACHE LICENSE-MIT; do
    [[ -f "$root/$asset" ]] && cp "$root/$asset" "$package/"
done

# A shared LLVM/LLD build must carry its non-system Mach-O dependencies.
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
        # Remove build-machine paths so both copies load the bundled libraries.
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
    if [[ -f "$package/bin/keel-obsd" ]]; then
        bundle_macho "$package/bin/keel-obsd" "$package/bin/keel-obsd" '@loader_path/../lib'
    fi
    if [[ -f "$package/bin/kovar-obsd" ]]; then
        bundle_macho "$package/bin/kovar-obsd" "$package/bin/kovar-obsd" '@loader_path/../lib'
    fi
fi
install -m 755 "$package/bin/kova$suffix" "$package/bin/keelc$suffix"
install -m 755 "$package/bin/kova$suffix" "$package/bin/kova-stage1$suffix"
install -m 755 "$package/bin/kova$suffix" "$package/bin/keelc-stage1$suffix"

# Keep the root compiler byte-identical and put its libraries where the
# driver and dynamic loader can resolve them after extracting the bundle.
root_executable="kova$suffix"
install -m 755 "$package/bin/kova$suffix" "$work/$root_executable"
libraries=()
for library in "$package"/lib/*; do
    cp -p -- "$library" "$work/"
    libraries+=("${library##*/}")
done

archive="$name.$extension"
if [[ "$extension" == zip ]]; then
    (cd "$work" && zip -q -r "$archive" "$name" "$root_executable" "${libraries[@]}")
else
    # macOS bsdtar writes AppleDouble ._ members for files carrying extended
    # attributes. Keep those metadata sidecars out of the public archive.
    COPYFILE_DISABLE=1 tar -czf "$work/$archive" -C "$work" "$name" "$root_executable" "${libraries[@]}"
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
    test -f "$work/unpacked/$root_executable"
    cmp "$work/unpacked/$root_executable" "$compiler"
    "$compiler" --version | grep -E '^(kova|keelc|kovar) [0-9]+\.[0-9]+\.[0-9]+ \(stage1 self-hosted\)$'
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
    cp -R smoke root-smoke
    KEEL_STD_DIR="$work/unpacked/$name/std" "$work/unpacked/$root_executable" build root-smoke -O0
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
# Snapshot paths are relative to the parent directory of the entry file.
source_dir = Path("smoke/src")
if not any((source_dir / file["path"]).resolve() == expected for file in snapshot["files"]):
    sys.exit(f"Package smoke expected bundled {expected} in the semantic snapshot.")
' "$work/unpacked/$name/std/sync/sync.keel"
    node "$root/editors/vscode/test_lsp_stdio.mjs" "$compiler"
)

legacy_name="keel-v$version-$target"
legacy_archive="$legacy_name.$extension"
mv -- "$package" "$work/$legacy_name"
if [[ "$extension" == zip ]]; then
    (cd "$work" && zip -q -r "$legacy_archive" "$legacy_name")
else
    COPYFILE_DISABLE=1 tar -czf "$work/$legacy_archive" -C "$work" "$legacy_name"
fi

dist=${KOVA_DIST_DIR:-${KOVAR_DIST_DIR:-${KEEL_DIST_DIR:-"$root/dist"}}}
mkdir -p "$dist"
publish_release() {
    local work=$1 archive=$2 legacy_archive=$3 dist=$4
    local destination existing
    local -a checksum
    if command -v sha256sum >/dev/null 2>&1; then
        checksum=(sha256sum)
    else
        checksum=(shasum -a 256)
    fi
    for destination in "$dist/$archive" "$dist/$legacy_archive" "$dist/SHA256SUMS.txt"; do
        if [[ -d "$destination" ]]; then
            printf 'Cannot publish release file to a directory: %s\n' "$destination" >&2
            exit 1
        fi
    done
    {
        (cd "$work" && "${checksum[@]}" "$archive" "$legacy_archive")
        (
            cd "$dist"
            shopt -s nullglob
            for existing in {kova,keel}-v*.{tar.gz,zip}; do
                [[ -f "$existing" && "$existing" != "$archive" && "$existing" != "$legacy_archive" ]] || continue
                "${checksum[@]}" "$existing"
            done
        )
    } | LC_ALL=C sort -k2,2 > "$work/SHA256SUMS.txt"
    mv -- "$work/$archive" "$dist/$archive"
    mv -- "$work/$legacy_archive" "$dist/$legacy_archive"
    mv -- "$work/SHA256SUMS.txt" "$dist/SHA256SUMS.txt"
    # Re-read every published archive instead of trusting the bytes we just
    # hashed in the staging directory.
    if command -v sha256sum >/dev/null 2>&1; then
        (cd "$dist" && sha256sum --check --strict SHA256SUMS.txt >/dev/null)
    else
        (cd "$dist" && shasum -a 256 --check --strict SHA256SUMS.txt >/dev/null)
    fi
}

# Keep the lock file in place so all publishers lock the same file.
lock_file="$dist/.kova-package.lock"
if [[ "$os" == windows ]]; then
    # Use the same Win32 sharing lock from Git Bash, MSYS and Cygwin.
    # PowerShell keeps the file open until the Bash publisher exits.
    {
        printf 'set -euo pipefail\n'
        declare -f publish_release
        printf 'publish_release %q %q %q %q\n' "$work" "$archive" "$legacy_archive" "$dist"
    } > "$work/publish.sh"
    lock_path=$(cygpath -aw "$lock_file")
    bash_path=$(cygpath -aw "${BASH%.exe}.exe")
    publish_path=$(cygpath -am "$work/publish.sh")
    KEEL_PACKAGE_LOCK_PATH="$lock_path" KEEL_PACKAGE_BASH_PATH="$bash_path" \
        KEEL_PACKAGE_PUBLISH_PATH="$publish_path" \
        powershell.exe -NoProfile -NonInteractive -Command '
            $ErrorActionPreference = [System.Management.Automation.ActionPreference]::Stop
            $lock = $null
            while ($null -eq $lock) {
                try {
                    $lock = [IO.File]::Open(
                        $env:KEEL_PACKAGE_LOCK_PATH,
                        [IO.FileMode]::OpenOrCreate,
                        [IO.FileAccess]::ReadWrite,
                        [IO.FileShare]::None)
                } catch [IO.IOException] {
                    # ERROR_SHARING_VIOLATION
                    if (($_.Exception.GetBaseException().HResult -band 0xffff) -ne 32) { throw }
                    Start-Sleep -Milliseconds 100
                }
            }
            try {
                & $env:KEEL_PACKAGE_BASH_PATH $env:KEEL_PACKAGE_PUBLISH_PATH
                exit $LASTEXITCODE
            } finally {
                $lock.Dispose()
            }
        '
else
    (
        # Bash holds the lock on fd 9 after the Python helper exits.
        python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'
        publish_release "$work" "$archive" "$legacy_archive" "$dist"
    ) 9>> "$lock_file"
fi
printf '%s\n' "$dist/$archive" "$dist/$legacy_archive" "$dist/SHA256SUMS.txt"
