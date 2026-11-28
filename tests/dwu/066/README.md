# DWU-066 Rooted OS Filesystem Gate

This suite exercises `std.fs.os.OsFs` through the
`std.fs.capability.Fs` contract on a private scratch directory tree.

## Run

```sh
bash tests/dwu/066/run_tests.sh
```

The runner resolves the compiler in this order:

1. `KEELC` when set
2. `$ROOT/build/keelc`
3. `/Users/jihuayu/code/keel/build/keelc`
4. `keelc` on `PATH`

It creates a temporary root plus an out-of-root target and two escaping
symlinks, checks formatting and compilation, runs the suite with the native
memory sanitizer, compares stdout with `main.stdout`, and reports
`dirty_files=0` after removing the scratch tree.

## Coverage

- File creation, fixed-right handles, positional writes, truncation,
  metadata, bounded snapshots, sync, rename, and removal
- Rooted directory iteration with file, directory, and symlink kinds
- Parent-component, absolute-path, embedded-NUL, wrong-style, and empty-path
  rejection
- Final and intermediate symlink escape rejection plus non-following symlink
  metadata
- Missing entries, wrong file types, existing destinations, invalid options,
  invalid offsets, closed handles, and cross-backend tokens
- Descriptor cleanup validated by `--sanitize=mem`
