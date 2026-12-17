#!/usr/bin/env bash
set -euo pipefail

# Release interface used by release.yml and setup-kova:
#   [build_dir] [version] [target], with an optional leading v or release/
#   (default 0.4.3). The target defaults to KOVA_TARGET, then the native host.
#   kova-v<version>-<target>.tar.gz|zip contains one top-level directory with
#   bin/kova, optional bin/kova-obsd, runtime archives and bundled sources/includes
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
if [[ -f "$build/libkova_rt_core.a" ]]; then
    python3 "$root/scripts/package_sdk_runtime.py" "$build" "$package/lib/libkeel_rt.a" "$build/libkova_rt_core.a"
fi
for runtime in "$build"/libkeel_rt_{compact,obs_stub}.a "$build"/libkeel_rt_*_wasm*.a \
        "$build"/libkeel_rt_wasip2.a "$build"/libkova_rt_*_wasm*.a "$build"/libkova_rt_wasip2.a; do
    [[ -f "$runtime" ]] || continue
    destination="$package/lib"
    case "${runtime##*/}" in
        *_wasm32*.a|*_wasip2.a) destination="$destination/wasm32" ;;
        *_wasm64*.a) destination="$destination/wasm64" ;;
    esac
    if [[ ! -d "$destination" ]]; then
        mkdir -p "$destination"
    fi
    install -m 644 "$runtime" "$destination/${runtime##*/}"
done
if [[ -d "$build/sysroot" ]]; then
    cp -R "$build/sysroot" "$package/lib/sysroot"
elif [[ "${KOVA_SKIP_SYSROOT_STUBS:-0}" != "1" ]] && { [[ "$target" == macos-arm64 ]] || [[ -n "${KOVA_MUSL_SYSROOT:-}" ]] || [[ -d "/usr/lib/${arch}-linux-musl" ]]; }; then
    python3 "$root/scripts/build_sysroot_stubs.py" --output-dir "$package/lib/sysroot" --target "$target"
fi
cp -R "$root/core" "$root/std" "$root/x" "$package/"
# Keep the same runtime source surface as the CMake SDK install.
while IFS= read -r -d '' source; do
    relative=${source#"$root/"}
    mkdir -p "$package/${relative%/*}"
    cp "$source" "$package/$relative"
done < <(find "$root/runtime" -type f \( -name '*.kova' -o -name '*.def' -o -name '*.mjs' \) -print0)
cp -R "$build/index" "$package/index"
mkdir -p "$package/include"
cp -R "$root/runtime/abi/include/keel" "$package/include/"
for asset in README.md LICENSE LICENSE-APACHE LICENSE-MIT; do
    [[ -f "$root/$asset" ]] && cp "$root/$asset" "$package/"
done
for license in AWS-LC.txt OpenSSL-LICENSE.txt; do
    if [[ -f "$build/$license" ]]; then
        install -d "$package/share/licenses"
        install -m 644 "$build/$license" "$package/share/licenses/"
    fi
done

# Split Debuginfo sidecar + binary stripping + strict SDK archive whitelist [KOV-1032]
debug_name="${name}-debug"
debug_dir="$work/$debug_name/bin"
debug_archive=""
if [[ "${KOVA_SPLIT_DEBUGINFO:-1}" == "1" ]]; then
    mkdir -p "$debug_dir"
    for staged_bin in "$package/bin/kova$suffix" "$package/bin/kova-obsd$suffix"; do
        [[ -f "$staged_bin" ]] || continue
        bin_base="$(basename -- "$staged_bin")"
        magic_hex="$(python3 -c 'import sys; print(open(sys.argv[1], "rb").read(4).hex())' "$staged_bin")"
        if [[ "$os" == macos && ( "$magic_hex" == "cffaedfe" || "$magic_hex" == "feedfacf" ) ]]; then
            if otool -L "$staged_bin" | sed -n '2,$p' | awk '{print $1}' | grep -Ev '^(/usr/lib/|/System/Library/)'; then
                echo "Forbidden non-system Mach-O dylib dependency in $staged_bin" >&2
                exit 1
            fi
            if command -v dsymutil >/dev/null 2>&1; then
                dsymutil "$staged_bin" -o "$debug_dir/${bin_base}.dSYM" 2>/dev/null || cp "$staged_bin" "$debug_dir/${bin_base}.debug"
            fi
            command -v strip >/dev/null 2>&1 && strip -S -x "$staged_bin" 2>/dev/null || true
            command -v codesign >/dev/null 2>&1 && codesign --force --sign - "$staged_bin" 2>/dev/null || true
        elif [[ "$os" == linux && "$magic_hex" == "7f454c46" ]]; then
            objcopy_bin="$(command -v llvm-objcopy-23 || command -v llvm-objcopy-22 || command -v llvm-objcopy || command -v objcopy || true)"
            strip_bin="$(command -v llvm-strip-23 || command -v llvm-strip-22 || command -v llvm-strip || command -v strip || true)"
            if [[ -n "$objcopy_bin" ]]; then
                "$objcopy_bin" --only-keep-debug "$staged_bin" "$debug_dir/${bin_base}.debug" 2>/dev/null || cp "$staged_bin" "$debug_dir/${bin_base}.debug"
            fi
            if [[ -n "$strip_bin" ]]; then
                "$strip_bin" --strip-unneeded "$staged_bin" 2>/dev/null || true
            fi
            if [[ -n "$objcopy_bin" && -f "$debug_dir/${bin_base}.debug" ]]; then
                "$objcopy_bin" --remove-section=.gnu_debuglink "$staged_bin" 2>/dev/null || true
                (cd "$debug_dir" && "$objcopy_bin" --add-gnu-debuglink="${bin_base}.debug" "$staged_bin") 2>/dev/null || true
            fi
        fi
    done
    if [[ -n "$(ls -A "$debug_dir" 2>/dev/null || true)" ]]; then
        debug_archive="${debug_name}.${extension}"
        if [[ "$extension" == zip ]]; then
            (cd "$work" && zip -q -r "$debug_archive" "$debug_name")
        else
            COPYFILE_DISABLE=1 tar -czf "$work/$debug_archive" -C "$work" "$debug_name"
        fi
    fi
fi

forbidden_member="$(find "$package" \( -name '*.dylib' -o -name '*.so' -o -name '*.so.*' -o -name '*.dll' -o -name '*.pdb' -o -name '*llvm_bridge*' -o -name '*.bc' -o -path '*/bootstrap/*' \) -print -quit)"
if [[ -n "$forbidden_member" ]]; then
    echo "Forbidden non-whitelist artifact in SDK package: $forbidden_member" >&2
    exit 1
fi
archive="$name.$extension"
if [[ "$extension" == zip ]]; then
    (cd "$work" && zip -q -r "$archive" "$name")
else
    # macOS bsdtar writes AppleDouble ._ members for files carrying extended
    # attributes. Keep those metadata sidecars out of the public archive.
    COPYFILE_DISABLE=1 tar -czf "$work/$archive" -C "$work" "$name"
fi
python3 - "$work/$archive" "$package" "${KOVA_MAX_ARCHIVE_MIB:-65}" <<'PY'
from pathlib import Path
import math
import sys
archive_path, pkg_dir, max_mib = Path(sys.argv[1]), Path(sys.argv[2]), float(sys.argv[3])
if not math.isfinite(max_mib) or not 0 < max_mib <= 65:
    sys.exit("KOVA_MAX_ARCHIVE_MIB must be within (0, 65]")
archive_mib = archive_path.stat().st_size / (1024 * 1024)
files = sorted(((p.stat().st_size, p.relative_to(pkg_dir).as_posix()) for p in pkg_dir.rglob("*") if p.is_file()), reverse=True)
print(f"[SDK Size Report] {archive_path.name}: {archive_mib:.2f} MiB (ceiling {max_mib:.1f} MiB)")
for sz, rel in files[:10]:
    print(f"  {sz / (1024 * 1024):6.2f} MiB  {rel}")
if archive_mib > max_mib:
    sys.exit(f"Release archive {archive_path.name} ({archive_mib:.2f} MiB) exceeds hard budget {max_mib:.1f} MiB")
PY
mkdir "$work/unpacked" "$work/clean"
if [[ "$extension" == zip ]]; then
    unzip -q "$work/$archive" -d "$work/unpacked"
else
    tar -xzf "$work/$archive" -C "$work/unpacked"
fi
(
    cd "$work/clean"
    export TMPDIR="$work/clean"
    unset KOVA_STATIC_TOOLCHAIN_SYSROOT
    if [[ -d "$work/unpacked/$name/lib/sysroot" ]]; then
        export KOVA_FORCE_BUNDLED_SYSROOT=1
    fi
    compiler="$work/unpacked/$name/bin/kova$suffix"
    test ! -e "$work/unpacked/$name/bin/keel-obsd$suffix"
    version_line=$("$compiler" --version)
    if ! [[ "$version_line" =~ ^kova\ [0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?\ \(stage1\ self-hosted\)$ ]]; then
        printf 'Package smoke expected Stage-1 kova, got %s\n' "$version_line" >&2
        exit 1
    fi
    printf '%s\n' "$version_line"
    if [[ -f "$work/unpacked/$name/bin/kova-obsd$suffix" ]]; then
        "$work/unpacked/$name/bin/kova-obsd$suffix" --version | grep -E '^kova-obsd [0-9]+\.[0-9]+\.[0-9]+'
    fi
    "$compiler" init smoke
    "$compiler" fetch smoke --offline
    cat > smoke/src/main.kova <<'KEEL'
package smoke
import std.collections.resource.semantic
import std.mem
import std.iter.par
import std.sync

@io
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
source_dir = Path("smoke/src")
resolved = {(source_dir / file["path"]).resolve() for file in snapshot["files"]}
for bundled in sys.argv[1:]:
    expected = Path(bundled).resolve()
    if expected not in resolved:
        sys.exit(f"Package smoke expected bundled {expected} in the semantic snapshot.")
' "$work/unpacked/$name/std/sync/sync.kova" "$work/unpacked/$name/core/obs/ledger.kova" \
  "$work/unpacked/$name/runtime/atomic.kova"
    node "$root/editors/vscode/test_lsp_stdio.mjs" "$compiler"
)

dist=${KOVA_DIST_DIR:-"$root/dist"}
mkdir -p "$dist"
publish_release() {
    local work=$1 archive=$2 dist=$3 debug_archive=${4:-}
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
        if [[ -n "$debug_archive" && -f "$work/$debug_archive" ]]; then
            (cd "$work" && "${checksum[@]}" "$debug_archive")
        fi
        (
            cd "$dist"
            shopt -s nullglob
            for existing in kova-v*.{tar.gz,zip}; do
                [[ -f "$existing" && "$existing" != "$archive" && "$existing" != "$debug_archive" ]] || continue
                "${checksum[@]}" "$existing"
            done
        )
    } | LC_ALL=C sort -k2,2 > "$work/SHA256SUMS.txt"
    mv -- "$work/$archive" "$dist/$archive"
    if [[ -n "$debug_archive" && -f "$work/$debug_archive" ]]; then
        mv -- "$work/$debug_archive" "$dist/$debug_archive"
    fi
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
        printf 'publish_release %q %q %q %q\n' "$work" "$archive" "$dist" "$debug_archive"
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
        publish_release "$work" "$archive" "$dist" "$debug_archive"
    ) 9>> "$lock_file"
fi
printf '%s\n' "$dist/$archive" "$dist/SHA256SUMS.txt"
