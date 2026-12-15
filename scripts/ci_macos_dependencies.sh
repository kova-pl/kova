#!/usr/bin/env bash
set -euo pipefail

# Homebrew's OpenSSL 3 may be installed without being on PATH.
openssl_bin=
for candidate in /opt/homebrew/opt/openssl@3/bin /usr/local/opt/openssl@3/bin; do
  if [[ -d "$candidate" ]]; then
    openssl_bin=$candidate
    break
  fi
done
if [[ -z "$openssl_bin" ]] && command -v brew >/dev/null &&
    prefix=$(brew --prefix openssl@3 2>/dev/null) && [[ -n "$prefix" && -d "$prefix/bin" ]]; then
  openssl_bin="$prefix/bin"
fi

missing=()
[[ -n "$openssl_bin" ]] || missing+=(openssl@3)
for tool in "$@"; do
  command -v "$tool" >/dev/null || missing+=("$tool")
done

if (( ${#missing[@]} )); then
  if [[ "${RUNNER_ENVIRONMENT:-}" != github-hosted ]]; then
    echo "::error::Missing preinstalled macOS dependencies on ${RUNNER_ENVIRONMENT:-unknown} runner: ${missing[*]}. Ask the host admin to install them." >&2
    exit 1
  fi
  brew install openssl@3 "$@"
  openssl_bin="$(brew --prefix openssl@3)/bin"
fi

printf '%s\n' "$openssl_bin" >> "$GITHUB_PATH"
