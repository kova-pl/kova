## APPLIES_WHEN

Reconciling a merge or rebase that touches Keel headers, source membership or tests.

## INVARIANTS & FORBIDDEN_ANTIPATTERNS

- Resolve in the integration worktree. Compare both sides and the base before selecting a contract. Check each proposed resolution against the assigned `write_set`; surface any needed out-of-scope edit before proceeding.
- Settle the header contract first, especially C linkage, type layout and ownership in `runtime/abi/include/keel/runtime/`. Reconcile definitions and native/generated callers next. Then reconcile CMake source membership, link dependencies and test registration. Preserve both parents' independent changes.
- Keep `keel_rt`'s core/sys object composition and the separate Wasm archive wiring coherent. Compare presets when the conflict affects configuration. Stage only reviewed paths within `write_set`.

## CANONICAL_COMMANDS

```sh
git status --short
git ls-files -u
# For a conflicted file present in all three stages, set path to that file.
git show ":1:$path"
git show ":2:$path"
git show ":3:$path"
git diff --name-status --no-renames HEAD
git diff --check
git diff --cached --name-status --no-renames HEAD
git diff --cached --check
```

Compare the path lists and untracked paths in status against `write_set`. After staging, run the checks again. Example post-merge gate for a native runtime/build/FFI conflict on macOS arm64.

```sh
cmake --preset macos-arm64-debug
cmake --build --preset macos-arm64-debug --target keelc_runtime_tests keelc_build_system_tests keelc_tooling_ffi_tests
ctest --preset macos-arm64-debug --no-tests=error \
  -R '^keelc_(runtime|build_system|tooling_ffi)_tests$'
```

## EXIT_CHECKLIST

- Index has no unmerged entries. The staged patch and file list satisfy `write_set` and the diff checks pass.
- Configured and rebuilt affected targets, ran the relevant CTest cases and recorded the results before advancing the integration branch.
