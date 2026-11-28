# DWU-037 FS Capability Gate

This suite exercises the Kovar `std.fs.capability` contract through a
deterministic in-memory backend. It performs no host filesystem I/O. The
checked-in test source remains `.keel` only while the current bridge compiler
is used; the intended Kovar extension is `.kova`.

## Run

```sh
tests/dwu/037/run_tests.sh
```

The runner resolves the compiler in this order:

1. `KEELC` when set
2. `$ROOT/build/keelc`
3. `/Users/jihuayu/code/keel/build/keelc`
4. `keelc` on `PATH`

It checks formatting, compiles the suite, and runs it with `--sanitize=mem`
in a private temporary directory. It compares stdout with `main.stdout`,
removes the temporary directory, and reports `dirty_files=0` after a successful run.

Expected output:

```text
dwu-037 fs capability PASS
dirty_files=0
```

## Vector Coverage

- Object-safe `dyn Fs` dispatch through open, directory iteration, positional
  read, and directory sync paths
- Bounded `ReadDir` iteration, exhaustion, close idempotence, closed-iterator
  errors, empty directories, and over-limit rejection
- Offset-based read and write without a shared cursor, short reads, zero-length
  I/O, writes beyond EOF with zero-filled holes, invalid offsets, closed
  handles, and per-handle read/write rights
- Capability discovery for read-only, writable, and non-positional backends,
  including exact `supports_open(options)` admission and explicit
  `Unsupported` and `ReadOnly` failures
- Stable handles across unrelated removals and nonempty directory renames
- Rooted confinement rejection for absolute paths, parent components,
  embedded NULs, wrong path styles, symlinks, mount crossings, denied nodes,
  and non-directory traversal
- Exclusive create behavior and invalid open option combinations
