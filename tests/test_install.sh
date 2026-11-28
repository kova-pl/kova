#!/bin/sh
set -eu

root=$(cd "$(dirname "$0")/.." && pwd)
installer=${1:-"$root/install.sh"}
work=$(mktemp -d "${TMPDIR:-/tmp}/kovar-installer-test.XXXXXX")
trap 'rm -rf "$work"' EXIT

export HOME="$work/home"
export FIXTURE_RELEASES="$work/releases"
mkdir -p "$HOME" "$FIXTURE_RELEASES" "$work/bin"
cat > "$work/bin/curl" <<'SH'
#!/bin/sh
set -eu
[ "$1" = -fsSL ] && [ "$3" = -o ]
cp "$FIXTURE_RELEASES/${2#*/releases/download/}" "$4"
SH
cat > "$work/bin/uname" <<'SH'
#!/bin/sh
case "$1" in
    -s) echo Linux ;;
    -m) echo x86_64 ;;
    *) exit 1 ;;
esac
SH
chmod +x "$work/bin/curl" "$work/bin/uname"
export PATH="$work/bin:$PATH"

for version in 0.3.0 0.3.1 0.3.2; do
    name="kovar-v$version-linux-x86_64"
    package="$work/$name"
    release="$FIXTURE_RELEASES/v$version"
    mkdir -p "$package/bin" "$package/lib" "$package/std/sync" "$package/bootstrap" "$package/include/keel" "$release"
    printf '#!/bin/sh\necho %s\n' "$version" > "$package/bin/kovar"
    chmod +x "$package/bin/kovar"
    for file in lib/libkovar_rt.a std/sync/sync.kova bootstrap/stage1_seed.kir include/keel/rt.h README.md; do
        printf '%s\n' "$version" > "$package/$file"
    done
    tar -czf "$release/$name.tar.gz" -C "$work" "$name"
    (
        cd "$release"
        if command -v sha256sum >/dev/null 2>&1; then
            sha256sum "$name.tar.gz"
        else
            shasum -a 256 "$name.tar.gz"
        fi
    ) > "$release/SHA256SUMS.txt"
done

assert_contents() {
    if [ ! -f "$1" ] || [ "$(cat "$1")" != "$2" ]; then
        printf 'expected %s to contain %s\n' "$1" "$2" >&2
        exit 1
    fi
}

for scenario in unmarked legacy-marker; do
    prefix="$HOME/$scenario prefix"
    mkdir -p "$prefix/bin" "$prefix/lib" "$prefix/std/sync" "$prefix/bootstrap" "$prefix/include/keel"
    for file in .user-config bin/other lib/libother.a std/sync/local.kova bootstrap/local.kir include/keel/local.h; do
        printf '%s\n' "$file" > "$prefix/$file"
    done
    if [ "$scenario" = legacy-marker ]; then
        printf 'version=0.2.9\nplatform=linux-x86_64\n' > "$prefix/.kovar-install"
    fi

    for version in 0.3.0 0.3.1 0.3.2; do
        sh "$installer" --prefix "$prefix" --version "$version" > /dev/null
        for file in .user-config bin/other lib/libother.a std/sync/local.kova bootstrap/local.kir include/keel/local.h; do
            assert_contents "$prefix/$file" "$file"
        done
        test "$("$prefix/bin/kovar")" = "$version"
        for file in lib/libkovar_rt.a std/sync/sync.kova bootstrap/stage1_seed.kir include/keel/rt.h; do
            assert_contents "$prefix/$file" "$version"
        done
        grep -Fxq "version=$version" "$prefix/.kovar-install"
        if [ "$version" = 0.3.0 ]; then
            assert_contents "$prefix/README.md" "$version"
            printf 'local README\n' > "$prefix/README.md"
        else
            assert_contents "$prefix/README.md" 'local README'
        fi
    done
done

echo 'Installer fixtures passed for unmarked and legacy-marked custom prefixes'
