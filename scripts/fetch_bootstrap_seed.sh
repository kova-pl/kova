#!/bin/sh
# Fetch and verify the remote bootstrap assets described by SEED_MANIFEST.txt.
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
manifest=${1:-"$script_dir/../bootstrap/SEED_MANIFEST.txt"}
destination=${2:-${KOVA_BOOTSTRAP_SEED_DIR:-${KOVA_SEED_DIR:-"$script_dir/../bootstrap"}}}

field() {
    key=$1
    awk -F= -v wanted="$key" '$1 == wanted { print substr($0, index($0, "=") + 1); found=1 } END { if (!found) exit 1 }' "$manifest"
}

sha256_file() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

verify_asset() {
    file=$1
    expected_bytes=$2
    expected_hash=$3
    actual_bytes=$(wc -c < "$file" | tr -d '[:space:]')
    actual_hash=$(sha256_file "$file")
    [ "$actual_bytes" = "$expected_bytes" ] && [ "$actual_hash" = "$expected_hash" ]
}

download_asset() {
    name=$1
    expected_bytes=$2
    expected_hash=$3
    tag=$4
    template=$5
    output="$destination/$name"
    if [ -f "$output" ]; then
        if verify_asset "$output" "$expected_bytes" "$expected_hash"; then
            printf '%s\n' "$output"
            return 0
        fi
        echo "bootstrap seed verification failed for existing $output" >&2
        exit 1
    fi
    if [ -n "${KOVA_SEED_BASE_URL:-}" ]; then
        url="${KOVA_SEED_BASE_URL%/}/$name"
    else
        prefix=${template%%'{tag}'*}
        suffix=${template#*'{tag}'}
        suffix=${suffix%'{filename}'*}
        tail=${template#*'{filename}'}
        url="$prefix$tag$suffix$name$tail"
    fi
    mkdir -p "$destination"
    temporary="$output.tmp.$$"
    trap 'rm -f "$temporary"' EXIT HUP INT TERM
    token=${GH_TOKEN:-${GITHUB_TOKEN:-}}
    case "$url" in
        https://github.com/*|https://api.github.com/*)
            if [ -n "$token" ]; then
                escaped_token=$(printf '%s' "$token" | sed 's/\\/\\\\/g; s/"/\\"/g')
                printf 'header = "Authorization: Bearer %s"\n' "$escaped_token" | \
                    curl --fail --location --silent --show-error --retry 3 --retry-delay 2 \
                        --config - "$url" -o "$temporary"
            else
                curl --fail --location --silent --show-error --retry 3 --retry-delay 2 \
                    "$url" -o "$temporary"
            fi
            ;;
        *)
            curl --fail --location --silent --show-error --retry 3 --retry-delay 2 \
                "$url" -o "$temporary"
            ;;
    esac
    if ! verify_asset "$temporary" "$expected_bytes" "$expected_hash"; then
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
