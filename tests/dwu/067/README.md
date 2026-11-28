# DWU-067 In-Memory FS Gate

This suite exercises `std.fs.mem.MemFs` through the public
`std.fs.capability.Fs` contract. It performs no host filesystem I/O.

## Run

```sh
tests/dwu/067/run_tests.sh
```

The runner uses `KEELC`, then `$ROOT/build/keelc`, then
`/Users/jihuayu/code/keel/build/keelc`, then `keelc` on `PATH`. It checks the
capability and backend formatting, checks the suite, verifies that `ReadDir`
and `MemFs` are move-only, runs the suite in a private temporary directory, compares
stdout, and reports `dirty_files=0` after a successful run. If the compiler
advertises `--sanitize=mem`, the suite runs a second time with it enabled.

Expected output:

```text
dwu-067 deterministic mem fs PASS
dirty_files=0
```

## Coverage

- Lexicographic `read_dir` ordering across backends populated in different
  insertion orders, bounded snapshot limits, empty directories, exhaustion,
  close idempotence, and snapshot isolation from later mutations
- CRUD, metadata, stable handles across remove and rename, nonempty directory
  rejection, root mutation rejection, and sync operations
- Positional reads and writes, overwrite, zero-filled holes, append-mode
  positional writes, truncation, empty writes that do not extend, invalid
  offsets, per-handle access rights, closed handles, and invalid tokens
- Confinement rejection for parent components, absolute paths, embedded NULs,
  wrong path styles, empty paths, and directory renames into descendants
- Read-only and selectively advertised capability failures, issuer isolation,
  cross-kind tokens, invalid issuer IDs, and stale tokens after issuer reuse
- Root tables, entry names, and file contents that survive temporary arenas,
  plus snapshots that survive root teardown
- Allocation cleanup for constructor failures and oversized snapshots,
  and preservation of file contents and directory entries when `open` fails
