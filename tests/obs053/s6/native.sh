#!/bin/sh
set -eu
b=${KOVA_GATE_BUILD_DIR:-/tmp/bld-053-obs-s6}
k=${KOVA_BIN:-$b/stage1-bin/kova}
export KOVA_SOURCE_ROOT="$PWD" KOVA_STD_DIR="$PWD/std" KOVA_RT_LIB="$b/libkova_rt.a"
export KOVA_BACKEND_RSP="$b/keel_backend_libs.rsp"
for mode in c99 address thread; do
    case "$mode" in
        c99) kflags='' cflags='' ;;
        address) kflags=--sanitize=address cflags=-fsanitize=address,undefined ;;
        thread) kflags=--sanitize=thread cflags=-fsanitize=thread ;;
    esac
    "$k" build runtime/obs/c_abi_exports.kova --emit-obj --export-only --release $kflags -o "$b/vm-$mode.o"
    "${CC:-clang}" -std=c99 -DKEEL_OBS_TEST_CAPTURE -O1 -g -fno-omit-frame-pointer -pthread $cflags -Iruntime/abi/include \
        runtime/native/rt_obs_stub.c tests/obs053/s6/native.c "$b/vm-$mode.o" -o "$b/native-$mode"
    "$b/native-$mode"
done
