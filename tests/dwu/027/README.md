# DWU-027: native C runtime sanitizer presets

Use separate build directories for ASan+UBSan and TSan. The presets require
a native Unix Clang or GCC toolchain with the selected sanitizer libraries,
plus the project's usual LLVM 23+ and LLD packages.

On macOS arm64, run from the repository root:

```sh
cmake --preset macos-arm64-asan-ubsan
cmake --build --preset macos-arm64-asan-ubsan
ctest --preset macos-arm64-asan-ubsan --output-on-failure

cmake --preset macos-arm64-tsan
cmake --build --preset macos-arm64-tsan
ctest --preset macos-arm64-tsan --output-on-failure
```

On Linux x86_64, use the corresponding `linux-x64-asan-ubsan` and
`linux-x64-tsan` configure, build and test presets. Each preset uses its own
`build/<preset-name>` directory and a Debug configuration with debug symbols
and frame pointers. Configuration checks both C instrumentation and linking
the selected sanitizer runtime; unsupported toolchains fail configuration.

The build presets build `keelc_runtime_sanitizer_smoke`. Its dependency,
`keel_rt_sanitizer`, recompiles the actual sources of `keel_rt_core_objects`
and `keel_rt_sys_objects` with either `-fsanitize=address,undefined` or
`-fsanitize=thread`. The archive propagates instrumentation to its caller and
the sanitizer link option to the final C executable. It retains the native
runtime's include paths, definitions, compile options and system libraries.
The smoke executable links only this runtime archive.

The CTest presets run only the built smoke target and fail if no test is
found. The C11 test checks allocation, buffer growth, byte contents and
release on two joined pthread workers, including shared runtime allocation
accounting. Compile-time checks reject an uninstrumented smoke caller.
Sanitizer findings terminate the test with a failure; none are suppressed.

For instrumentation evidence, inspect `compile_commands.json` in each build
directory, and build with `--verbose` to inspect the final link command.
The `rt_bytes.c.o` member under `CMakeFiles/keel_rt_sanitizer.dir/runtime/native/`
must reference `__asan_*` and `__ubsan_*` symbols in the ASan+UBSan build, or
`__tsan_*` symbols in the TSan build (`nm -u` can show these references).

Instrumentation is scoped to the new archive and its smoke caller. The
runtime used by generated programs and the compiler's embedded linker,
the Wasm archives, and the existing release/debug presets keep their normal
configuration. Windows and Wasm sanitizer presets are not provided.
Allocator-specific quarantine and RSS checks remain in the regular
`keelc_rt_core_mem_tests` target.

The host's full release acceptance check remains:

```sh
cmake --preset macos-arm64-release
cmake --build --preset macos-arm64-release
ctest --preset macos-arm64-release --output-on-failure
```
