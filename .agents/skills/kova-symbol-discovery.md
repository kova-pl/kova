## APPLIES_WHEN

A change needs a native runtime primitive, stdlib FFI, or a shim for an apparent missing symbol.

## INVARIANTS & FORBIDDEN_ANTIPATTERNS

- `keel_rt` is a CMake target for the native archive. The runtime headers use C linkage for `keel_*` functions.
- Start with `runtime/abi/include/keel/runtime/rt_types.h` for strings and buffers and `runtime/abi/include/keel/runtime/rt_io.h` for TCP and I/O. Follow declarations into `runtime/native/` and existing Kova bindings such as `std/internal/rt/rt.kova`.
- Match argument types, ownership, error sentinels and target support at an existing call site. Reuse the binding when it carries the same contract. Add a shim only where an actual representation or ownership boundary requires one.
- Count added and deleted lines against the task budget. Keep renames, formatting and repeated forwarding functions out of a scoped change.

## CANONICAL_COMMANDS

From the repo root, with `b` set to the configured build directory.

```sh
kova-query keel_buf_new --json
rg -n '\bkeel_(buf_new|buf_free|str_value_cstr)\b' runtime/abi/include/keel/runtime runtime/native compiler tests
rg -n 'add_library\(keel_rt|rt_types_core\.c|rt_types_legacy\.c' CMakeLists.txt
cmake --build "$b" --target keel_rt
nm -g "$b/libkeel_rt.a" | rg ' [TW] _?keel_(buf_new|buf_free|str_value_cstr)$'
git diff --numstat HEAD
```

The archive query is for macOS/Linux. A definition in the archive establishes linkage there; check the selected runtime variant separately.

## EXIT_CHECKLIST

- Found a declaration, a definition in the selected runtime, and a caller with the same contract, or identified the missing piece.
- Reused the existing operation and kept the diff within the task's LOC budget.
