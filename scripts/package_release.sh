#!/usr/bin/env bash
set -euo pipefail

# Existing release interface, shared with scripts/install.sh and release.yml:
#   [build_dir] [version], with an optional leading v (default 0.2.0).
#   keel-v<version>-<os>-<arch>.tar.gz contains one top-level directory
#   of the same name, with bin/keelc, lib/libkeel_rt.a and std/ beneath it.
#   Darwin/arm64 maps to macos-arm64; Linux/amd64 maps to linux-x86_64.
#   SHA256SUMS.txt uses sha256sum/shasum text records: digest, two spaces,
#   archive basename, newline. The current archive comes first, followed by
#   other release tarballs already in KEEL_DIST_DIR.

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

dist=${KEEL_DIST_DIR:-"$root/dist"}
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
            for existing in keel-v*.tar.gz; do
                if [[ "$existing" != "$archive" ]]; then
                    "${checksum[@]}" "$existing"
                fi
            done
        )
    } > "$work/SHA256SUMS.txt"
    mv -- "$work/$archive" "$dist/$archive"
    mv -- "$work/SHA256SUMS.txt" "$dist/SHA256SUMS.txt"
}

# Keep the lock file in place so all publishers lock the same file.
lock_file="$dist/.keel-package.lock"
if [[ "$os" == windows ]]; then
    # Use the same Win32 sharing lock from Git Bash, MSYS and Cygwin.
    # PowerShell keeps the file open until the Bash publisher exits.
    {
        printf 'set -euo pipefail\n'
        declare -f publish_release
        printf 'publish_release %q %q %q\n' "$work" "$archive" "$dist"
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
        publish_release "$work" "$archive" "$dist"
    ) 9>> "$lock_file"
fi
printf '%s\n' "$dist/$archive" "$dist/SHA256SUMS.txt"
