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
    if [ "$version" = 0.3.2 ]; then
        mkdir -p "$package/include/plugins" "$package/x"
        printf '%s\n' "$version" > "$package/include/plugins/plugin.h"
        printf '%s\n' "$version" > "$package/x/new.kova"
    fi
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

rollback_prefix="$HOME/rollback prefix"
rollback_external="$work/rollback-external"
mkdir -p "$rollback_external"
printf 'external plugin\n' > "$rollback_external/plugin.h"
sh "$installer" --prefix "$rollback_prefix" --version 0.3.1 > /dev/null
printf 'user file\n' > "$rollback_prefix/keep.txt"
ln -s "$rollback_external" "$rollback_prefix/include/plugins"

if sh "$installer" --prefix "$rollback_prefix" --version 0.3.2 > "$work/rollback.log" 2>&1; then
    echo 'expected the conflicting merge to fail' >&2
    exit 1
fi
grep -Fq "refusing to merge into symlink '$rollback_prefix/include/plugins'" "$work/rollback.log" || {
    echo 'expected the installer to report the conflicting symlink' >&2
    cat "$work/rollback.log" >&2
    exit 1
}

for file in lib/libkovar_rt.a std/sync/sync.kova bootstrap/stage1_seed.kir include/keel/rt.h README.md; do
    assert_contents "$rollback_prefix/$file" 0.3.1
done
assert_contents "$rollback_prefix/keep.txt" 'user file'
grep -Fxq 'version=0.3.1' "$rollback_prefix/.kovar-install"
test "$("$rollback_prefix/bin/kovar")" = 0.3.1
test -L "$rollback_prefix/include/plugins"
assert_contents "$rollback_external/plugin.h" 'external plugin'
if [ -e "$rollback_prefix/x" ] || [ -L "$rollback_prefix/x" ]; then
    echo 'failed installation left the new x/ directory behind' >&2
    exit 1
fi
for leftover in "$rollback_prefix"/.kovar-install.* "$rollback_prefix"/.kovar-rollback.*; do
    if [ -e "$leftover" ] || [ -L "$leftover" ]; then
        echo "failed installation left temporary path $leftover behind" >&2
        exit 1
    fi
done

echo 'Installer fixtures passed for custom prefixes and failed-merge rollback'
