## APPLIES_WHEN

Changing `bootstrap/`, `runtime/sync/`, the runtime ABI, CMake link inputs, or Stage-1 bootstrap cache keys.

## INVARIANTS & FORBIDDEN_ANTIPATTERNS

- The portable bitcode seed and its LLVM worker link the fail-fast C stubs in `bootstrap/seed_wait_stubs.c`. The self-hosted runtime gets its implementations from the pure-Kova `runtime/sync/wait_core_exports.kova`. Match names and signatures against `runtime/abi/include/keel/runtime/rt_wait_core.h` and keep the stubs private to the seed link.
- Windows COFF eagerly resolves the seed worker's references. Check parity for all nine Wait Core and CleanupReserve symbols, including `keel_wait_core_wake`. Compare defined symbols in the COFF objects and keep the explicit seed object in the link.
- The contents of `cmake/prepare_stage0_std.py` must invalidate both Stage-1 object and executable keys in `scripts/ci_cache_helper.py`. A warm build can reuse the exact cache entries that hide a missing cold link input.

## CANONICAL_COMMANDS

Set `base` to the review base and `b` to a fresh build configured with `-DKEEL_BOOTSTRAP_FROM_SEED=ON`.

```sh
python3 scripts/pre_merge_deliverable_gate.py --base "$base" --head HEAD --json
python3 -m unittest tests/tooling/test_ci_cache_helper.py
cmake --build "$b" --target kova
```

Inspect the Windows objects with `llvm-nm --defined-only` when validating COFF.

## EXIT_CHECKLIST

- Verify the nine-symbol match and the clean seed link. Record the Windows COFF result when available.
- Verify that changing only the Stage-0 std preparation script changes both cache keys.

## LOCAL BUILDS

Local builds default to `KOVA_AUTO_BOOTSTRAP_CACHE=ON`; CI and static builds bypass it. The candidate must pass a current-source compatibility check, otherwise CMake falls back to the seed. Force a cold start with `-DKOVA_AUTO_BOOTSTRAP_CACHE=OFF` or `-DKEEL_BOOTSTRAP_FROM_SEED=ON`.

Use `python3 scripts/build_with_mem_budget.py cmake --build <build-dir> --target kova` to pace concurrent worktree builds using live memory pressure and compiler RSS.
