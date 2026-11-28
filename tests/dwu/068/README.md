# DWU-068 Immutable Embedded FS Gate

This suite exercises `std.fs.embed` through the same `std.fs.capability.Fs`
contract used by other filesystem backends. It performs no host filesystem I/O.
The checked-in source remains `.keel` while the bridge compiler is used; the
intended Kovar extension is `.kova`.

## Run

```sh
bash tests/dwu/068/run_tests.sh
```

The runner resolves the compiler from `KEELC`, `$ROOT/build/keelc`,
`/Users/jihuayu/code/keel/build/keelc`, then `keelc` on `PATH`. It checks
formatting and types, verifies that the compiler rejects `ReadDir` copies and
builder ownership violations, and runs the native test twice (normal and
`--sanitize=mem`). It compares stdout with `main.stdout`, removes its private
scratch directory, and reports `dirty_files=0` on success.

Expected output:

```text
dwu-068 embedded fs PASS
dirty_files=0
```

## Coverage

- Static asset-table construction plus builder construction with implicit
  parent directories, duplicate rejection, invalid-kind rejection, and
  file-ancestor conflicts
- Object-safe `dyn Fs` dispatch for reads and directory snapshots
- Full, positional, bounded, zero-length, EOF, and invalid-offset reads,
  including files containing NUL bytes
- File, directory, and root metadata
- Deterministic root and nested `read_dir` order independent of insertion order
- Bounded snapshots, over-limit rejection without live-allocation growth, and
  repeated snapshots with long parent and entry names
- Absolute paths, parent components, NUL bytes, wrong styles, missing entries,
  and type mismatches
- Rejection of every write-open flag and mutating operation with
  `FsError.ReadOnly`
- Issuer isolation between live instances and after backend replacement
- Repeated file and directory opens and closes without handle-table growth,
  including closed-handle errors and idempotent close
- Native `--sanitize=mem` execution
