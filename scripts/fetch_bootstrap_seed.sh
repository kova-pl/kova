#!/bin/sh
# Fetch and verify the remote bootstrap assets described by SEED_MANIFEST.txt.
# The tracked seed files remain the local fallback until release hosting is
# confirmed by the bootstrap policy.
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
manifest=${1:-"$script_dir/../bootstrap/SEED_MANIFEST.txt"}
destination=${2:-${KOVA_SEED_DIR:-"$script_dir/../bootstrap"}}

field() {
    key=$1
    awk -F= -v wanted="$key" '$1 == wanted { print substr($0, index($0, "=") + 1); found=1 } END { if (!found) exit 1 }' "$manifest"
}

download_asset() {
    name=$1
    expected_bytes=$2
    expected_hash=$3
    tag=$4
    template=$5
    output="$destination/$name"
    if [ -n "${KOVA_SEED_BASE_URL:-}" ]; then
        url="${KOVA_SEED_BASE_URL%/}/$name"
    else
        url=${template#*'{tag}'}
        prefix=${template%%'{tag}'*}
        suffix=${template#*'{tag}'}
        suffix=${suffix%'{filename}'*}
        tail=${template#*'{filename}'}
        url="$prefix$tag$suffix$name$tail"
    fi
    mkdir -p "$destination"
    temporary="$output.tmp.$$"
    trap 'rm -f "$temporary"' EXIT HUP INT TERM
    curl --fail --location --silent --show-error --retry 3 "$url" -o "$temporary"
    actual_bytes=$(wc -c < "$temporary" | tr -d '[:space:]')
    actual_hash=$(shasum -a 256 "$temporary" | awk '{print $1}')
    if [ "$actual_bytes" != "$expected_bytes" ] || [ "$actual_hash" != "$expected_hash" ]; then
        echo "bootstrap seed verification failed for $name" >&2
        exit 1
    fi
    mv -f "$temporary" "$output"
    trap - EXIT HUP INT TERM
    printf '%s\n' "$output"
}

tag=$(field seed_tag)
template=$(field seed_url_template)
bitcode=$(field bitcode_file)
bitcode_bytes=$(field bitcode_bytes)
bitcode_sha256=$(field bitcode_sha256)
cbpir=$(field cbpir_file)
cbpir_bytes=$(field cbpir_bytes)
cbpir_sha256=$(field cbpir_sha256)

printf '%s\n' "$bitcode_sha256" | grep -Eq '^[0-9a-f]{64}$' || {
    echo "invalid bootstrap seed SHA-256 metadata" >&2
    exit 1
}
printf '%s\n' "$cbpir_sha256" | grep -Eq '^[0-9a-f]{64}$' || {
    echo "invalid bootstrap seed SHA-256 metadata" >&2
    exit 1
}
download_asset "$bitcode" "$bitcode_bytes" "$bitcode_sha256" "$tag" "$template"
download_asset "$cbpir" "$cbpir_bytes" "$cbpir_sha256" "$tag" "$template"
