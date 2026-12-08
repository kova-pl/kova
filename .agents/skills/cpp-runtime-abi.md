## APPLIES_WHEN

Editing a C runtime entry point, C++ caller, generated call, or native runtime linkage.

## INVARIANTS & FORBIDDEN_ANTIPATTERNS

- C11 runtime sources live in `runtime/native/`. C++23 callers use the C-linkage declarations under `runtime/abi/include/keel/runtime/`. Check compiler-facing declarations in `runtime/abi/include/keel/runtime/rt_keel_abi.h` and lowering in `src/codegen/llvm_backend.cpp` when generated code calls the entry.
- `keel_rt` already includes the `keel_rt_core_objects` and `keel_rt_sys_objects`. Check the intended consumer before adding another archive with overlapping objects. `keel_rt_wasm` builds separate Wasm archives.
- Match widths, alignment, layout, calling convention and pointer lifetimes across all declarations. The `keel_str_value_*` compiler entry points in `runtime/abi/include/keel/runtime/rt_types.h` use explicit addresses. Keep C-string scratch storage live through the call and preserve the owner of borrowed island values.
- Keep C++ exceptions within C++ and pair handles or allocations with their owning runtime's release API.

## CANONICAL_COMMANDS

From the repo root, set `b` to a fresh build directory for sanitizer runs. This Clang example requires LLVM 23+ and LLD CMake packages.

```sh
san='-fsanitize=address,undefined -fno-omit-frame-pointer'
CC=clang CXX=clang++ cmake -S . -B "$b" -DCMAKE_BUILD_TYPE=Debug \
  -DCMAKE_C_FLAGS="$san" -DCMAKE_CXX_FLAGS="$san" -DCMAKE_EXE_LINKER_FLAGS="$san"
cmake --build "$b" --config Debug --target keelc_runtime_tests
ctest --test-dir "$b" -C Debug --output-on-failure --no-tests=error -R '^keelc_runtime_tests$'
```

Run `keelc_rt_core_mem_tests` in a regular build. Its quarantine case checks for a raw fault signal in a child process, and its RSS assertions depend on the allocator. For compiler-to-native FFI changes, build and run `keelc_tooling_ffi_tests` in a regular build. Its target brings in `keelc`.

## EXIT_CHECKLIST

- Header, implementation, caller and owning CMake target agree. Check native and Wasm independently when both share the ABI.
- Record the test configuration and any untested ABI consumer.
