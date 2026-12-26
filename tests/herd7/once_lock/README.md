# KOV-1939 OnceLock AArch64 proxies

These are handwritten AArch64 litmus proxies for `std/sync/once_lock.kova` at
`cb700b519`, not generated compiler output or hardware evidence. The model is
only a scoped publication/observation check.

`publish` writes the payload and then Release-stores `INIT` (line 109-110).
`is_initialized` Acquire-loads the state word (line 38-39), and `with_get`
guards the payload read at line 88 with that check. The model asks whether P1
can observe `INIT` yet read the old payload.

The suite has two positive (`Allow`) controls showing the stale read is
permitted under weak ordering, and one negative (`Forbid`) case under a
properly matched Release/Acquire pair:

| Case | Publish | Observe | Expected |
| --- | --- | --- | --- |
| `both_relaxed` | Relaxed | Relaxed | `Allow` |
| `unmatched_release` | Release | Relaxed | `Allow` |
| `matched_release_acquire` | Release | Acquire | `Forbid` |

Run the structural validator locally:

```powershell
python -B -m unittest tests/herd7/once_lock/test_oncelock_litmus.py
```

`herd7` is optional. To check the underlying models when it is installed
(the live check is skipped when the executable is unavailable):

```powershell
python -B tests/herd7/once_lock/test_oncelock_litmus.py --herd7 (Get-Command herd7).Source
```

The test includes a temporary mock-output parser check and validates the
`exists` condition separately from the expected verdict. It rejects altered
expectations and does not infer any expected value from a measurement.

## Unchecked scope

- State-word slot reuse and the `UNINIT` reset in `read_owned`/`destroy`.
- Payload destruction, allocator release, and `Drop` behavior.
- Concurrent non-atomic payload data races.
- Compiler-generated AArch64, binary layout, and real hardware execution.

Accordingly, a passing `Forbid` result means only that the supplied release/
acquire proxy forbids the stale-read shape. It is not evidence that the compiler
emits those instructions or that a particular machine behaves that way.
