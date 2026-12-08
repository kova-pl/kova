## APPLIES_WHEN

R1 or xhigh review of scheduler, synchronization, arena, or FFI changes.

## INVARIANTS & FORBIDDEN_ANTIPATTERNS

- Trace acquisition order across normal, wake, cancel and teardown paths. In `runtime/native/rt_sync.c`, retain selected notifications and drop the source lock before delivery. Trace publication and observation of waiter state; justify any changed memory order with its matching synchronization.
- Trace the lifetime of waiters and buffers through park, wake, cancel and destroy. Check who detaches each waiter, who can still observe it, and who owns cleanup if completion races cancellation.
- Check `runtime/abi/include/keel/runtime/rt_mem.h` and `runtime/native/rt_mem_arena.c` for arena scope and reclamation. Follow `keel_str_t` and slices through callbacks, coroutine suspension, and manager destruction. Island-backed data borrows storage. Use the existing evacuation API when a value must outlive its island.
- Compare FFI widths, signedness, alignment, calling convention, allocation owner and error sentinel at the C header and Keel declaration or generated call. Check partial initialization and that foreign exceptions cannot cross the C boundary.

## CANONICAL_COMMANDS

From the repo root, set `base` to the review base and `b` to a configured single-config build directory.

```sh
git diff "$base" HEAD -- runtime/abi/include/keel/runtime runtime/native src/codegen std/internal/rt
rg -n 'sync_notify|memory_order_|sync_retire' runtime/native/rt_sync.c
cmake --build "$b" --target keelc_rt_sync_tests keelc_rt_carrier_sched_tests keelc_rt_core_mem_tests
ctest --test-dir "$b" --output-on-failure --no-tests=error \
  -R '^keelc_rt_(sync|carrier_sched|core_mem)_tests$'
```

## EXIT_CHECKLIST

- Report each finding with file and line, the failing interleaving or lifetime/ABI mismatch, and its observable impact.
- Record which paths were exercised and flag remaining platform or sanitizer coverage gaps.
