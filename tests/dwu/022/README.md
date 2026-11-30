# DWU-022: Release LLVM target selection

`cmake/llvm_release/targets.cmake` selects exactly the host LLVM family (`AArch64`
or `X86`) plus `WebAssembly` for single-configuration Release builds. Debug builds
retain the existing project policy. Explicit macOS architecture selection takes
precedence over the detected processor; universal builds are rejected.

## Root integration contract: E(llvm-target-selection)

The root CMake files and presets are outside this work unit's write set. The
integration owner must include the module from the root `CMakeLists.txt`, or add
the following cache variable to the Release presets:

```json
"CMAKE_PROJECT_keelc_INCLUDE": "${sourceDir}/cmake/llvm_release/targets.cmake"
```

The module defers configuration until the root project has discovered LLVM/LLD,
created `keel_codegen`, `keel_host_driver`, and `_keel_public_exe`, found Python3,
and enabled CTest. It replaces LLVM/LLD entries in both the private and propagated
static link lists, preserving other dependencies. Stale `KEEL_LLVM_TARGETS` cache
values are replaced. No compiler source changes are required: the backend already
initializes only native and WebAssembly targets.

## Required toolchain

Use matching LLVM 23+ and LLD built with only `AArch64;WebAssembly` (arm64 host) or
`X86;WebAssembly` (x86_64 host). For example, with a locally supplied LLVM source
tree, build/install it in a private directory using:

```sh
cmake -S "$LLVM_SOURCE/llvm" -B "$LLVM_BUILD" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$LLVM_INSTALL" \
  -DLLVM_ENABLE_PROJECTS=lld '-DLLVM_TARGETS_TO_BUILD=AArch64;WebAssembly' \
  -DBUILD_SHARED_LIBS=OFF -DLLVM_BUILD_LLVM_DYLIB=OFF -DLLVM_LINK_LLVM_DYLIB=OFF
cmake --build "$LLVM_BUILD" --target install
```

Point `LLVM_DIR` and `LLD_DIR` at that installation's `lib/cmake/llvm` and
`lib/cmake/lld`. `KEEL_LINK_LLVM_DYLIB` must be OFF. The default Homebrew shared LLD
and all-target LLVM installation cannot satisfy this gate. Merely shrinking a
consumer's component list leaves all-target initialization references in compiled
LTO/LLD archives; the module fails early with an actionable dependency diagnostic.
It also checks transitive LLVM/LLD targets for shared or monolithic libraries.

## Verification

Fast dependency-policy and link-map regression tests, including a real native
link against small test archives:

```sh
python3 -B -m unittest discover -s tests/dwu/022 -p 'test_*.py' -v
```

The integrated Release build adds `keelc_llvm_release_link_probe`, using the same
entry point and backend closure as `keelc-seed-boot`. Its private linker map stays
out of `keel_backend_libs.rsp`. CTest checks this map for foreign target archives,
monolithic/shared LLVM, and missing host/Wasm code generators. A second test uses
the public Release compiler to emit a native executable and a freestanding
`wasm32-unknown-unknown` module from `smoke.keel`, runs both, and checks the result
21 (native exit status and `keel_fn_main` export). Node is required; the Wasm test
does not silently skip. Each smoke run isolates temporary files and compiler
caches and removes them afterward.

The host owns the full acceptance run with its isolated toolchain/environment:

```sh
cmake --preset macos-arm64-release
cmake --build --preset macos-arm64-release
ctest --preset macos-arm64-release --output-on-failure
```
