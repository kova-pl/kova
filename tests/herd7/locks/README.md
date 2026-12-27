# KOV-1941: handwritten AArch64 lock litmus

Model-only checks for `std/sync/locks.kova`. Production code is untouched.
`herd7` is optional: the Python suite validates litmus syntax, exact source
line mappings, independent read-from/outcome specs, and parses a captured or
live herd7 report. CI does not require the binary.

```sh
python3 -B -m unittest discover -s tests/herd7/locks -p 'test_*.py' -v
python3 -B tests/herd7/locks/test_locks_litmus.py
# optional live herd7 check
python3 -B tests/herd7/locks/test_locks_litmus.py --herd7 /path/to/herd7
```

Each `.litmus` file is one AArch64 test because herd7 accepts one test per
file. The three groups are:

- `same-lock/`: `STLR` unlock then `LDAR` payload and `LDR` lock observations; stale payload is forbidden (`Never`).
- `failed-try/`: failed `LDXR` trials plus atomic proxy observations; the failed attempt may observe a stale proxy (`Sometimes`), with no non-atomic `x` race.
- `different-lock/`: `m` release and a `n` release/acquire have no matching synchronization edge; stale payload is allowed (`Sometimes`).

The failed-try file observes only atomic `m` and `p`; `x` is never read.
`manifest.json` pins exact `std/sync/locks.kova` lines/symbols, separate
supplemental `CoMutex`/runtime mappings, independent expected outcomes and
read-from sources. It records the public API gap (`Mutex` has no `try_lock`),
the OS/wait-queue/ownership gap, and keeps model conclusions separate from
real-hardware evidence. No measured silicon, compiler-lowering, fairness, or
cancellation claim is made.
