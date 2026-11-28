# DWU-069 Simulated Fs Crash Replay Gate

This suite exercises `std.fs.sim` without host filesystem I/O. It uses the
capability contract from `std.fs.capability`, including positional I/O,
issuer-bound handles, bounded deterministic directory snapshots, and durable
versus live namespace state.

## Run

```sh
tests/dwu/069/run_tests.sh
```

The runner resolves the compiler in this order:

1. `KEELC` when set
2. `$ROOT/build/keelc`
3. `/Users/jihuayu/code/keel/build/keelc`
4. `keelc` on `PATH`

It checks formatting, compiles the positive and negative sources, runs the
suite in a private temporary directory, repeats the suite with
`--sanitize=mem` when the compiler advertises it, compares stdout, and reports
`dirty_files=0` after a successful run.

Expected output:

```text
dwu-069 fs sim crash replay PASS
dirty_files=0
```

## Coverage

- Seeded PRNG reproducibility and deterministic operation-log hashes
- CRUD, positional reads and writes, append-option admission, truncate, stable
  handles, directory rename, and bounded sorted `read_dir`
- Absolute and parent path rejection, NUL rejection, Windows-style rejection,
  type errors, duplicate creation, and root removal protection
- Cross-backend handle rejection for every file and directory operation
- Read-only capability admission and denial
- Exact-step `EIO`, `NoSpace`, and crash fault injection
- Aligned and unaligned 4 KB writes, multi-sector journaling, and sync clearing
- Crash before sync with full loss, fully replayed data, and a torn replay of
  only the first 4 KB sector
- Crash after `sync_file` or explicit `flush` preserving committed data
- Namespace creation/removal and data visibility across metadata sync, with
  pending data dropped or replayed by mask
- Truncate replay selection: mask `0` preserves the durable image and bit `0`
  commits the live truncation
- File and recursive directory rename rollback before directory sync, and
  durability after sync
- Compile-time rejection of copying a `ReadDir` snapshot
