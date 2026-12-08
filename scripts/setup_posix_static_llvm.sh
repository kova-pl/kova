#!/usr/bin/env bash
# Build and verify a pruned static Host+WebAssembly LLVM 23 + LLD + libc++ + zlib + zstd SDK
# for Linux (musl static, zero GLIBC/GLIBCXX) and macOS arm64 (MACOSX_DEPLOYMENT_TARGET=13.0,
# zero external dylibs beyond /usr/lib/libSystem.B.dylib).
set -euo pipefail

LLVM_VERSION="${KOVA_LLVM_VERSION:-23.1.6}"
MUSL_VERSION="${KOVA_MUSL_VERSION:-1.2.5}"
ZLIB_VERSION="${KOVA_ZLIB_VERSION:-1.3.1}"
ZSTD_VERSION="${KOVA_ZSTD_VERSION:-1.5.6}"
OPENSSL_VERSION=3.5.10
OPENSSL_SHA256=809c73022dfbda5dc7c6c6908cb838d59cbbace61c02f4e6b5cbf0b3c456ca03
TARGET="${RELEASE_TARGET:-}"
SDK_DIR="${KOVA_LLVM_STATIC_SDK:-${RUNNER_TEMP:-/tmp}/keel-llvm-static-sdk}"
MUSL_DIR="${KOVA_MUSL_SYSROOT:-${RUNNER_TEMP:-/tmp}/keel-musl-sysroot}"
PRINT_PLAN=0
VERIFY_ONLY=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --target)
            TARGET="${2:?missing value for --target}"
            shift 2
            ;;
        --llvm-version)
            LLVM_VERSION="${2:?missing value for --llvm-version}"
            shift 2
            ;;
        --sdk-dir)
            SDK_DIR="${2:?missing value for --sdk-dir}"
            shift 2
            ;;
        --musl-dir)
            MUSL_DIR="${2:?missing value for --musl-dir}"
            shift 2
            ;;
        --print-plan)
            PRINT_PLAN=1
            shift
            ;;
        --verify-only)
            VERIFY_ONLY=1
            shift
            ;;
        *)
            echo "error: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

case "$TARGET" in
    linux-x86_64)
        OS_KIND="linux"
        ARCH="x86_64"
        LLVM_HOST_FAMILY="X86"
        MUSL_TRIPLE="x86_64-unknown-linux-musl"
        LLD_DRIVER_ARCHIVE="liblldELF.a"
        ;;
    linux-aarch64)
        OS_KIND="linux"
        ARCH="aarch64"
        LLVM_HOST_FAMILY="AArch64"
        MUSL_TRIPLE="aarch64-unknown-linux-musl"
        LLD_DRIVER_ARCHIVE="liblldELF.a"
        ;;
    macos-arm64)
        OS_KIND="macos"
        ARCH="arm64"
        LLVM_HOST_FAMILY="AArch64"
        MUSL_TRIPLE=""
        LLD_DRIVER_ARCHIVE="liblldMachO.a"
        ;;
    *)
        echo "error: unsupported POSIX static toolchain target '${TARGET}' (expected linux-x86_64, linux-aarch64, or macos-arm64)" >&2
        exit 2
        ;;
esac

LLVM_TARGETS="${LLVM_HOST_FAMILY};WebAssembly"
REQUIRED_ARCHIVES=(
    "lib/cmake/llvm/LLVMConfig.cmake"
    "lib/cmake/lld/LLDConfig.cmake"
    "lib/libLLVMCore.a"
    "lib/libLLVM${LLVM_HOST_FAMILY}CodeGen.a"
    "lib/libLLVMWebAssemblyCodeGen.a"
    "lib/${LLD_DRIVER_ARCHIVE}"
    "lib/liblldCommon.a"
    "lib/liblldWasm.a"
    "lib/libc++.a"
    "lib/libc++abi.a"
    "lib/libz.a"
    "lib/libzstd.a"
)
if [[ "$OS_KIND" == "linux" ]]; then
    REQUIRED_ARCHIVES+=("lib/libunwind.a" "lib/libssl.a" "lib/libcrypto.a" "share/licenses/OpenSSL.txt")
fi

if [[ "$PRINT_PLAN" -eq 1 ]]; then
    python3 - "$TARGET" "$OS_KIND" "$ARCH" "$LLVM_VERSION" "$LLVM_TARGETS" "$MUSL_TRIPLE" "$SDK_DIR" "$MUSL_DIR" "${REQUIRED_ARCHIVES[@]}" <<'PY'
import json
import sys

target, os_kind, arch, llvm_ver, llvm_targets, musl_triple, sdk_dir, musl_dir, *required = sys.argv[1:]
plan = {
    "target": target,
    "os": os_kind,
    "arch": arch,
    "llvm_version": llvm_ver,
    "llvm_targets_to_build": llvm_targets,
    "musl_triple": musl_triple or None,
    "macos_deployment_target": "13.0" if os_kind == "macos" else None,
    "sdk_dir": sdk_dir,
    "musl_sysroot": musl_dir if os_kind == "linux" else None,
    "static_flags": ["-static", "-Wl,-z,stack-size=8388608"] if os_kind == "linux" else ["-mmacosx-version-min=13.0"],
    "shared_libs_allowed": False,
    "required_artifacts": required,
}
print(json.dumps(plan, indent=2, sort_keys=True))
PY
    exit 0
fi

verify_sdk() {
    local item
    for item in "${REQUIRED_ARCHIVES[@]}"; do
        if [[ ! -f "$SDK_DIR/$item" ]]; then
            echo "error: static LLVM SDK at $SDK_DIR is missing $item" >&2
            return 1
        fi
    done
    local stray_shared
    stray_shared="$(find "$SDK_DIR/lib" \( -name '*.so' -o -name '*.so.*' -o -name '*.dylib' \) -print -quit 2>/dev/null || true)"
    if [[ -n "$stray_shared" ]]; then
        echo "error: static LLVM SDK contains forbidden shared library: $stray_shared" >&2
        return 1
    fi
    if [[ "$OS_KIND" == "linux" ]]; then
        local crt
        for artifact in lib/crt1.o lib/crti.o lib/crtn.o lib/libc.a lib/libcompiler_rt.a \
            lib/libz.a include/zlib.h include/zconf.h; do
            if [[ ! -f "$MUSL_DIR/$artifact" ]]; then
                echo "error: musl sysroot at $MUSL_DIR is missing $artifact" >&2
                return 1
            fi
        done
        local stray_musl_so
        stray_musl_so="$(find "$MUSL_DIR/lib" \( -name '*.so' -o -name '*.so.*' \) -print -quit 2>/dev/null || true)"
        if [[ -n "$stray_musl_so" ]]; then
            echo "error: musl sysroot contains forbidden shared library: $stray_musl_so" >&2
            return 1
        fi
    fi
}

export_github_env() {
    if [[ -n "${GITHUB_ENV:-}" ]]; then
        {
            printf 'LLVM_ROOT=%s\n' "$SDK_DIR"
            printf 'KOVA_STATIC_TOOLCHAIN=ON\n'
            if [[ "$OS_KIND" == "linux" ]]; then
                printf 'KOVA_MUSL_SYSROOT=%s\n' "$MUSL_DIR"
            else
                printf 'MACOSX_DEPLOYMENT_TARGET=13.0\n'
            fi
        } >> "$GITHUB_ENV"
    fi
    if [[ -n "${GITHUB_PATH:-}" && -d "$SDK_DIR/bin" ]]; then
        printf '%s/bin\n' "$SDK_DIR" >> "$GITHUB_PATH"
    fi
}

if [[ "$VERIFY_ONLY" -eq 1 ]]; then
    verify_sdk
    exit 0
fi

if [[ -f "$SDK_DIR/lib/cmake/llvm/LLVMConfig.cmake" ]] && verify_sdk 2>/dev/null; then
    echo "Restored verified static LLVM SDK from $SDK_DIR"
    export_github_env
    exit 0
fi

resolve_compiler() {
    local compiler
    compiler="$(command -v "$1" || command -v "$2")" || {
        echo "error: neither $1 nor $2 was found" >&2
        return 1
    }
    # Preserve the driver name (clang++ may be a symlink to clang).
    printf '%s/%s\n' "$(cd -- "$(dirname -- "$compiler")" && pwd)" "$(basename -- "$compiler")"
}

HOST_CC="$(resolve_compiler "${CC:-clang-23}" clang)"
HOST_CXX="$(resolve_compiler "${CXX:-clang++-23}" clang++)"

rm -rf -- "$SDK_DIR"
mkdir -p "$SDK_DIR/lib" "$SDK_DIR/include"
WORK="$(mktemp -d "${RUNNER_TEMP:-/tmp}/kova-static-llvm-build.XXXXXXXX")"
trap 'rm -rf -- "$WORK"' EXIT

JOBS="$(getconf _NPROCESSORS_ONLN 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 4)"
HOST_AR="$(command -v llvm-ar-23 || command -v llvm-ar || command -v ar)"
HOST_RANLIB="$(command -v llvm-ranlib-23 || command -v llvm-ranlib || command -v ranlib)"

fetch_tarball() {
    local url="$1" dest="$2"
    curl --fail --silent --show-error --location --retry 3 --connect-timeout 30 --max-time 900 --output "$dest" "$url"
}

if [[ "$OS_KIND" == "linux" ]]; then
    rm -rf -- "$MUSL_DIR"
    mkdir -p "$MUSL_DIR"
    echo "[1/4] Building static musl ${MUSL_VERSION} sysroot (${MUSL_TRIPLE})..."
    if fetch_tarball "https://musl.libc.org/releases/musl-${MUSL_VERSION}.tar.gz" "$WORK/musl.tar.gz"; then
        mkdir -p "$WORK/musl-src"
        tar -xzf "$WORK/musl.tar.gz" -C "$WORK/musl-src" --strip-components=1
    else
        git clone --depth 1 --branch "v${MUSL_VERSION}" https://github.com/ifduyue/musl.git "$WORK/musl-src"
    fi
    (
        cd "$WORK/musl-src"
        CC="$HOST_CC --target=${MUSL_TRIPLE}" AR="$HOST_AR" RANLIB="$HOST_RANLIB" \
            CFLAGS="-O2 -fPIC" \
            ./configure --target="${MUSL_TRIPLE}" --prefix="$MUSL_DIR" --disable-shared
        make -j"$JOBS"
        make install
    )
    for uapi in /usr/include/linux /usr/include/asm-generic; do
        [[ -d "$uapi" ]] && cp -rfL "$uapi" "$MUSL_DIR/include/"
    done
    if [[ -d "/usr/include/${ARCH}-linux-gnu/asm" ]]; then
        cp -rfL "/usr/include/${ARCH}-linux-gnu/asm" "$MUSL_DIR/include/"
    elif [[ -d "/usr/include/asm" ]]; then
        cp -rfL "/usr/include/asm" "$MUSL_DIR/include/"
    fi
    DEP_COMMON_LINK_FLAGS="-fuse-ld=lld --rtlib=compiler-rt --unwindlib=none"
    DEP_LINK_FLAGS="${DEP_COMMON_LINK_FLAGS} -static"
    DEP_CFLAGS="--target=${MUSL_TRIPLE} --sysroot=${MUSL_DIR} -O3 -fPIC"
    DEP_CXXFLAGS="--target=${MUSL_TRIPLE} --sysroot=${MUSL_DIR} -O3 -fPIC"

    echo "Building static OpenSSL ${OPENSSL_VERSION} for ${MUSL_TRIPLE}..."
    fetch_tarball "https://github.com/openssl/openssl/releases/download/openssl-${OPENSSL_VERSION}/openssl-${OPENSSL_VERSION}.tar.gz" "$WORK/openssl.tar.gz"
    printf '%s  %s\n' "$OPENSSL_SHA256" "$WORK/openssl.tar.gz" | sha256sum --check
    mkdir -p "$WORK/openssl-src" "$SDK_DIR/share/licenses"
    tar -xzf "$WORK/openssl.tar.gz" -C "$WORK/openssl-src" --strip-components=1
    openssl_target=linux-x86_64
    if [[ "$ARCH" == "aarch64" ]]; then openssl_target=linux-aarch64; fi
    # OpenSSL's Configure disables threads whenever LDFLAGS contains -static.
    # no-shared already selects static archives; keep the link-only flag out
    # of the library build so concurrent TLS handshakes remain thread-safe.
    (
        cd "$WORK/openssl-src"
        CC="$HOST_CC" AR="$HOST_AR" RANLIB="$HOST_RANLIB" \
            CFLAGS="$DEP_CFLAGS" LDFLAGS="$DEP_COMMON_LINK_FLAGS" \
            perl ./Configure "$openssl_target" --prefix="$SDK_DIR" --openssldir=/etc/ssl \
                threads no-shared no-module no-dso no-tests no-apps
        if ! grep -Eq '^[[:space:]]*#[[:space:]]*define[[:space:]]+OPENSSL_THREADS([[:space:]]|$)' include/openssl/configuration.h; then
            echo "error: static OpenSSL was configured without thread support" >&2
            exit 1
        fi
        make -j"$JOBS" build_libs
        cp libssl.a libcrypto.a "$SDK_DIR/lib/"
        cp LICENSE.txt "$SDK_DIR/share/licenses/OpenSSL.txt"
    )
else
    export MACOSX_DEPLOYMENT_TARGET=13.0
    MACOS_SYSROOT="$(xcrun --show-sdk-path)"
    DEP_CFLAGS="-arch arm64 -mmacosx-version-min=13.0 -isysroot ${MACOS_SYSROOT} -O3 -fPIC"
    DEP_LINK_FLAGS=""
    DEP_CXXFLAGS="-arch arm64 -mmacosx-version-min=13.0 -isysroot ${MACOS_SYSROOT} -O3 -fPIC"
fi

echo "[2/4] Building static zlib ${ZLIB_VERSION} and zstd ${ZSTD_VERSION}..."
fetch_tarball "https://github.com/madler/zlib/releases/download/v${ZLIB_VERSION}/zlib-${ZLIB_VERSION}.tar.gz" "$WORK/zlib.tar.gz"
mkdir -p "$WORK/zlib-src"
tar -xzf "$WORK/zlib.tar.gz" -C "$WORK/zlib-src" --strip-components=1
(
    cd "$WORK/zlib-src"
    CC="$HOST_CC" AR="$HOST_AR" RANLIB="$HOST_RANLIB" CFLAGS="$DEP_CFLAGS" \
        LDFLAGS="$DEP_LINK_FLAGS" ./configure --static --prefix="$SDK_DIR"
    make -j"$JOBS" libz.a
    make install
)
if [[ "$OS_KIND" == "linux" ]]; then
    cp "$SDK_DIR/lib/libz.a" "$MUSL_DIR/lib/"
    cp "$SDK_DIR/include/zlib.h" "$SDK_DIR/include/zconf.h" "$MUSL_DIR/include/"
fi

fetch_tarball "https://github.com/facebook/zstd/releases/download/v${ZSTD_VERSION}/zstd-${ZSTD_VERSION}.tar.gz" "$WORK/zstd.tar.gz"
mkdir -p "$WORK/zstd-src"
tar -xzf "$WORK/zstd.tar.gz" -C "$WORK/zstd-src" --strip-components=1
cmake -S "$WORK/zstd-src/build/cmake" -B "$WORK/zstd-build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_C_COMPILER="$HOST_CC" \
    -DCMAKE_CXX_COMPILER="$HOST_CXX" \
    -DCMAKE_C_FLAGS="$DEP_CFLAGS" \
    -DCMAKE_CXX_FLAGS="$DEP_CXXFLAGS" \
    -DCMAKE_EXE_LINKER_FLAGS="$DEP_LINK_FLAGS" \
    -DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY \
    -DCMAKE_AR="$HOST_AR" \
    -DCMAKE_RANLIB="$HOST_RANLIB" \
    -DCMAKE_INSTALL_PREFIX="$SDK_DIR" \
    -DZSTD_BUILD_STATIC=ON \
    -DZSTD_BUILD_SHARED=OFF \
    -DZSTD_BUILD_PROGRAMS=OFF \
    -DZSTD_BUILD_TESTS=OFF
cmake --build "$WORK/zstd-build" -j "$JOBS"
cmake --install "$WORK/zstd-build"

echo "[3/4] Downloading llvm-project ${LLVM_VERSION} source..."
mkdir -p "$WORK/llvm-src"
if fetch_tarball "https://github.com/llvm/llvm-project/releases/download/llvmorg-${LLVM_VERSION}/llvm-project-${LLVM_VERSION}.src.tar.xz" "$WORK/llvm.tar.xz"; then
    tar -xJf "$WORK/llvm.tar.xz" -C "$WORK/llvm-src" --strip-components=1
    rm -f "$WORK/llvm.tar.xz"
else
    git clone --depth 1 --branch "llvmorg-${LLVM_VERSION}" https://github.com/llvm/llvm-project.git "$WORK/llvm-src"
fi

if [[ "$OS_KIND" == "linux" ]]; then
    echo "[3.5/4] Building static compiler-rt builtins + libunwind + libc++abi + libc++ for ${MUSL_TRIPLE}..."
    cmake -S "$WORK/llvm-src/compiler-rt/lib/builtins" -B "$WORK/builtins-build" -G Ninja \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_SYSTEM_NAME=Linux \
        -DCMAKE_C_COMPILER="$HOST_CC" \
        -DCMAKE_ASM_COMPILER="$HOST_CC" \
        -DCMAKE_C_COMPILER_TARGET="$MUSL_TRIPLE" \
        -DCMAKE_ASM_COMPILER_TARGET="$MUSL_TRIPLE" \
        -DCMAKE_SYSROOT="$MUSL_DIR" \
        -DCMAKE_C_COMPILER_WORKS=ON \
        -DCMAKE_ASM_COMPILER_WORKS=ON \
        -DCMAKE_AR="$HOST_AR" \
        -DCMAKE_RANLIB="$HOST_RANLIB" \
        -DCOMPILER_RT_DEFAULT_TARGET_ONLY=ON \
        -DCOMPILER_RT_BAREMETAL_BUILD=OFF \
        -DCMAKE_INSTALL_PREFIX="$MUSL_DIR"
    cmake --build "$WORK/builtins-build" -j "$JOBS"
    cmake --install "$WORK/builtins-build"
    builtins=$(find "$MUSL_DIR" -type f -name 'libclang_rt.builtins*.a' -print -quit)
    test -n "$builtins"
    cp -f "$builtins" "$SDK_DIR/lib/"
    cp -f "$builtins" "$MUSL_DIR/lib/libcompiler_rt.a"

    RT_COMMON_FLAGS="--target=${MUSL_TRIPLE} --sysroot=${MUSL_DIR} -O2 -fPIC"
    cmake -S "$WORK/llvm-src/runtimes" -B "$WORK/cxx-build" -G Ninja \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_SYSTEM_NAME=Linux \
        -DCMAKE_C_COMPILER="$HOST_CC" \
        -DCMAKE_CXX_COMPILER="$HOST_CXX" \
        -DCMAKE_C_COMPILER_TARGET="$MUSL_TRIPLE" \
        -DCMAKE_CXX_COMPILER_TARGET="$MUSL_TRIPLE" \
        -DCMAKE_SYSROOT="$MUSL_DIR" \
        -DCMAKE_C_COMPILER_WORKS=ON \
        -DCMAKE_CXX_COMPILER_WORKS=ON \
        -DCMAKE_C_FLAGS="$RT_COMMON_FLAGS" \
        -DCMAKE_CXX_FLAGS="$RT_COMMON_FLAGS" \
        -DCMAKE_EXE_LINKER_FLAGS="$DEP_LINK_FLAGS -nostdlib++" \
        -DCMAKE_AR="$HOST_AR" \
        -DCMAKE_RANLIB="$HOST_RANLIB" \
        -DCMAKE_INSTALL_PREFIX="$SDK_DIR" \
        -DLLVM_ENABLE_RUNTIMES="libunwind;libcxxabi;libcxx" \
        -DLLVM_INCLUDE_TESTS=OFF \
        -DLIBUNWIND_ENABLE_SHARED=OFF \
        -DLIBUNWIND_ENABLE_STATIC=ON \
        -DLIBUNWIND_USE_COMPILER_RT=ON \
        -DLIBCXXABI_ENABLE_SHARED=OFF \
        -DLIBCXXABI_ENABLE_STATIC=ON \
        -DLIBCXXABI_USE_LLVM_UNWINDER=ON \
        -DLIBCXXABI_USE_COMPILER_RT=ON \
        -DLIBCXX_ENABLE_SHARED=OFF \
        -DLIBCXX_ENABLE_STATIC=ON \
        -DLIBCXX_ENABLE_STATIC_ABI_LIBRARY=ON \
        -DLIBCXX_HAS_MUSL_LIBC=ON \
        -DLIBCXX_USE_COMPILER_RT=ON
    cmake --build "$WORK/cxx-build" -j "$JOBS"
    cmake --install "$WORK/cxx-build"
    cp -rf "$SDK_DIR/include/c++" "$MUSL_DIR/include/"
    cp -f "$SDK_DIR"/lib/libc++*.a "$SDK_DIR"/lib/libunwind.a "$MUSL_DIR/lib/"

    LLVM_PLATFORM_ARGS=(
        "-DCMAKE_SYSTEM_NAME=Linux"
        "-DCMAKE_C_COMPILER_TARGET=${MUSL_TRIPLE}"
        "-DCMAKE_CXX_COMPILER_TARGET=${MUSL_TRIPLE}"
        "-DCMAKE_SYSROOT=${MUSL_DIR}"
        "-DCMAKE_C_FLAGS=${DEP_CFLAGS}"
        "-DCMAKE_CXX_FLAGS=${DEP_CXXFLAGS} -nostdinc++ -nostdlib++ -isystem ${SDK_DIR}/include/c++/v1 -D_LIBCPP_HAS_MUSL_LIBC=1"
        "-DCMAKE_EXE_LINKER_FLAGS=${DEP_LINK_FLAGS}"
        "-DCMAKE_CXX_STANDARD_LIBRARIES=-Wl,--start-group ${SDK_DIR}/lib/libc++.a ${SDK_DIR}/lib/libc++abi.a ${SDK_DIR}/lib/libunwind.a -Wl,--end-group"
    )
else
    echo "[3.5/4] Building static libc++abi + libc++ for macOS 13.0 arm64..."
    cmake -S "$WORK/llvm-src/runtimes" -B "$WORK/cxx-build" -G Ninja \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_OSX_ARCHITECTURES=arm64 \
        -DCMAKE_OSX_DEPLOYMENT_TARGET=13.0 \
        -DCMAKE_OSX_SYSROOT="$MACOS_SYSROOT" \
        -DCMAKE_C_COMPILER="$HOST_CC" \
        -DCMAKE_CXX_COMPILER="$HOST_CXX" \
        -DCMAKE_INSTALL_PREFIX="$SDK_DIR" \
        -DLLVM_ENABLE_RUNTIMES="libcxxabi;libcxx" \
        -DLLVM_INCLUDE_TESTS=OFF \
        -DLIBCXXABI_USE_LLVM_UNWINDER=OFF \
        -DLIBCXXABI_ENABLE_SHARED=OFF \
        -DLIBCXXABI_ENABLE_STATIC=ON \
        -DLIBCXX_ENABLE_SHARED=OFF \
        -DLIBCXX_ENABLE_STATIC=ON \
        -DLIBCXX_ENABLE_STATIC_ABI_LIBRARY=ON
    cmake --build "$WORK/cxx-build" -j "$JOBS"
    cmake --install "$WORK/cxx-build"

    LLVM_PLATFORM_ARGS=(
        "-DCMAKE_OSX_ARCHITECTURES=arm64"
        "-DCMAKE_OSX_DEPLOYMENT_TARGET=13.0"
        "-DCMAKE_OSX_SYSROOT=${MACOS_SYSROOT}"
        "-DCMAKE_C_FLAGS=${DEP_CFLAGS}"
        "-DCMAKE_CXX_FLAGS=${DEP_CXXFLAGS} -nostdinc++ -nostdlib++ -isystem ${SDK_DIR}/include/c++/v1"
        "-DCMAKE_CXX_STANDARD_LIBRARIES=${SDK_DIR}/lib/libc++.a ${SDK_DIR}/lib/libc++abi.a"
    )
fi

echo "[4/4] Building pruned static LLVM ${LLVM_VERSION} + LLD (${LLVM_TARGETS})..."
cmake -S "$WORK/llvm-src/llvm" -B "$WORK/llvm-build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_C_COMPILER="$HOST_CC" \
    -DCMAKE_CXX_COMPILER="$HOST_CXX" \
    -DCMAKE_AR="$HOST_AR" \
    -DCMAKE_RANLIB="$HOST_RANLIB" \
    -DCMAKE_INSTALL_PREFIX="$SDK_DIR" \
    -DCMAKE_PREFIX_PATH="$SDK_DIR" \
    -DCMAKE_SKIP_RPATH=ON \
    "${LLVM_PLATFORM_ARGS[@]}" \
    -DLLVM_ENABLE_PROJECTS="lld" \
    -DLLVM_TARGETS_TO_BUILD="$LLVM_TARGETS" \
    -DBUILD_SHARED_LIBS=OFF \
    -DLLVM_BUILD_LLVM_DYLIB=OFF \
    -DLLVM_LINK_LLVM_DYLIB=OFF \
    -DLLVM_BUILD_LLVM_C_DYLIB=OFF \
    -DLLVM_TOOL_LTO_BUILD=OFF \
    -DLLVM_TOOL_REMARKS_SHLIB_BUILD=OFF \
    -DLLVM_BUILD_TOOLS=OFF \
    -DLLVM_BUILD_UTILS=OFF \
    -DLLVM_INCLUDE_TOOLS=ON \
    -DLLVM_INCLUDE_UTILS=OFF \
    -DLLVM_INCLUDE_TESTS=OFF \
    -DLLVM_INCLUDE_BENCHMARKS=OFF \
    -DLLVM_INCLUDE_EXAMPLES=OFF \
    -DLLVM_INCLUDE_DOCS=OFF \
    -DLLVM_ENABLE_BACKTRACES=OFF \
    -DLLVM_ENABLE_TERMINFO=OFF \
    -DLLVM_ENABLE_LIBXML2=OFF \
    -DLLVM_ENABLE_LIBEDIT=OFF \
    -DLLVM_ENABLE_ZLIB=FORCE_ON \
    -DZLIB_LIBRARY="$SDK_DIR/lib/libz.a" \
    -DZLIB_INCLUDE_DIR="$SDK_DIR/include" \
    -DLLVM_ENABLE_ZSTD=FORCE_ON \
    -DLLVM_USE_STATIC_ZSTD=TRUE \
    -Dzstd_LIBRARY="$SDK_DIR/lib/libzstd.a" \
    -Dzstd_INCLUDE_DIR="$SDK_DIR/include"
cmake --build "$WORK/llvm-build" -j "$JOBS" --target install

verify_sdk
export_github_env
echo "Built and verified static LLVM ${LLVM_VERSION} + LLD SDK at $SDK_DIR"
