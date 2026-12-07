#!/usr/bin/env bash
# Install the SDK and build programs on Linux containers without a host toolchain.
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
: "${KOVA_VERSION:?Set KOVA_VERSION to the version to verify}"
mounts=(
    --mount "type=bind,src=$root/scripts/install.sh,dst=/install-kova.sh,readonly"
    --mount "type=bind,src=$work,dst=/out"
)
asset_dir=
if [[ -n ${1:-} ]]; then
    assets=$(cd -- "$1" && pwd)
    mounts+=(--mount "type=bind,src=$assets,dst=/assets,readonly")
    asset_dir=/assets
fi

for image in debian:12-slim alpine:3.20; do
    docker run --rm "${mounts[@]}" -e "KOVA_ASSET_DIR=$asset_dir" \
        -e "KOVA_VERSION=$KOVA_VERSION" -e "KOVA_REPO=${KOVA_REPO:-kova-pl/kova}" \
        "$image" sh -euc '
        if command -v apt-get >/dev/null; then
            apt-get update -qq
            apt-get install -y --no-install-recommends ca-certificates curl git python3 tar
        else
            apk add --no-cache ca-certificates curl git python3 tar
            test ! -e /lib64/ld-linux-x86-64.so.2
            test ! -e /lib/ld-linux-aarch64.so.1
            /out/baremetal_app
        fi
        for tool in gcc clang cc ld; do
            if command -v "$tool" >/dev/null; then
                echo "Unexpected build tool in the test container: $tool" >&2
                exit 1
            fi
        done
        test ! -e /usr/include/stdio.h
        sh /install-kova.sh --prefix /tmp/kova-sdk
        export PATH="/tmp/kova-sdk/bin:$PATH"
        kova --version
        kova-obsd --version
        cd "$(mktemp -d)"
        kova init baremetal_app
        kova build baremetal_app --release
        kova run baremetal_app --release
        kova test baremetal_app
        if command -v apt-get >/dev/null; then
            kova build baremetal_app --libc=musl --release -o /out/baremetal_app
            /out/baremetal_app
        fi
    '
done
