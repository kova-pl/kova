#!/bin/sh
# Build kova and g11_1b_stackless first. Pass their build directory and runtime sanitizer flags.
set -eu
b=$(cd "${1:?expected CMake build directory}" && pwd)
shift
cd "$(dirname "$0")/../../.."
case $(uname) in
  Darwin) set -- "$@" -Wl,-no_fixup_chains ;;
  Linux) set -- "$@" -ldl -lm ;;
esac
"${CC:-cc}" -std=gnu99 -g -Wall -Wextra -Werror -Wno-typedef-redefinition -pthread -Iruntime/abi/include -Iruntime/native \
  tests/obs053/s2/runtime.c "$b/metered_stackless.o" "$b/libkova_rt.a" "$b/libkova_rt_core.a" \
  "$b/libkova_rt.a" "$b/libkova_crypto_rt.a" "$@" -o "$b/obs_s2"
"$b/obs_s2"

# The wake export lives in the stackless runtime. Link the same build's
# archives explicitly so the Kova test also exercises the unmetered object.
KOVA_RT_LIB="$b/libkova_rt.a" "${KOVA_BIN:-$b/self-hosted-bin/kova}" test \
  tests/obs053/s2/wake.kova --opt=0 --link-lib="$b/libkova_rt.a" --link-lib="$b/libkova_rt_core.a"
