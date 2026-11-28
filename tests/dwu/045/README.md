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
- cancellation of a queued writer, poison wakeup of a queued writer, and sticky
  poison behavior with zero leaked counts;
- a negative compile gate proving guards are `@unique` and cannot be copied.

Run the gate from the repository root:

```sh
tests/dwu/045/run_tests.sh
```

The runner resolves the compiler in this order: explicit `KEELC`, the
repository's `build/keelc`, the shared `/Users/jihuayu/code/keel/build/keelc`,
then `keelc` on `PATH`. It formats and checks the new Kovar sources, builds and
runs every positive fixture under one `mktemp` directory, verifies the negative
copy gate, and removes the temporary directory on every exit path.

Expected final lines:

```text
DWU 045 RwLock PASS
dirty_files=0
```
