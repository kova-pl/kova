# DWU-066 Rooted OS Filesystem Gate

Run from the repository root.

```sh
bash tests/dwu/066/run_tests.sh
```

The runner resolves the compiler from `KEELC`, `build/keelc`,
`/Users/jihuayu/code/keel/build/keelc`, or `PATH`, in that order. It uses
`CC` or `cc` to build the native shim and fault-injection hooks. It checks
formatting and compilation, runs with the native memory sanitizer, compares
stdout with `main.stdout`, and reports `dirty_files=0` after removing the
scratch tree.

The suite opens a relative root. It covers direct-child file creation, directory removal, and rename,
nested lookup and positional I/O, directory snapshots and metadata, and
traversal, absolute-path, NUL, symlink, type, and bounds errors. It checks
that a write-only host file can be opened for writing and that a newly
created file gets mode `0600` with an unrestrictive umask.

It verifies that backend aliases become closed, stale tokens fail against a
replacement backend, and reads survive destruction of the caller's arena.
The native test hooks move a parent between classification and open, occupy
a destination immediately before rename, and fail enumeration after a
directory entry has been yielded. The suite checks the reported errors and
verifies that the affected files retain their contents.
