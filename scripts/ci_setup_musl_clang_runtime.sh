#!/usr/bin/env bash
set -euo pipefail

arch=$1
"$CC" --version
# Upstream Clang uses a per-target resource directory for compiler-rt.
builtins=$("$CC" --target="$arch-unknown-linux-musl" --rtlib=compiler-rt -print-libgcc-file-name)
runtime_dir=$(dirname "$builtins")
sdk_runtime="$KOVA_MUSL_SYSROOT/lib/linux"
mkdir -p "$runtime_dir"
cp "$sdk_runtime/libclang_rt.builtins-$arch.a" "$builtins"
cp "$sdk_runtime/clang_rt.crtbegin-$arch.o" "$runtime_dir/clang_rt.crtbegin.o"
cp "$sdk_runtime/clang_rt.crtend-$arch.o" "$runtime_dir/clang_rt.crtend.o"
