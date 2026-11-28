# DWU 045: fair upgradable RwLock

Acceptance coverage for `std/sync/rwlock/**`:

- linear read, write, and upgradable-read guards with lexical `using` cleanup;
- concurrent readers, `try_read`/`try_write` contention, and writer exclusion;
- queued writers blocking later readers, FIFO writer-to-reader handoff, and a
  sustained multi-task reader/writer stress corpus;
- one upgradable guard at a time beside shared readers;
- `try_upgrade` failure releasing its reservation, `upgrade` waiting for
  existing readers to drain, upgrade timeout cleanup, and atomic upgradable or
  writer downgrade;
- cancellation at the state gate and while queued, including release of the
  upgradable reservation;
- inherited scope and shield deadlines for immediate admissions, plus inherited
  timeout cleanup for a queued upgrade;
- `try_upgrade` returning while the state gate is held, with the gate owner
  releasing the reservation and admitting a queued writer;
- completion wait setup failures returning `Other`, and sticky poison wakeup
  returning `Poisoned`, both with zero leaked counts;
- rollback of the probe buffer, spin gate, and lock state when completion
  allocation fails and isolation catches the constructor trap;
- a negative compile gate proving guards are `@unique` and cannot be copied.

Run the gate from the repository root:

```sh
bash tests/dwu/045/run_tests.sh
bash tests/dwu/045/run_tests.sh --sanitize=mem
```

The runner resolves the compiler in this order: explicit `KEELC`, the
repository's `build/keelc`, the shared `/Users/jihuayu/code/keel/build/keelc`,
then `keelc` on `PATH`. It formats and checks the new Kovar sources, builds and
runs every positive fixture under one `mktemp` directory, verifies the negative
copy gate, and removes the temporary directory on every exit path. The
sanitizer option runs the same fixtures with `keelc run --sanitize=mem`.
Fixtures that need private state access or fault injection are compiled with a
temporary copy of the implementation.

Expected final lines:

```text
DWU 045 RwLock PASS
dirty_files=0
```
