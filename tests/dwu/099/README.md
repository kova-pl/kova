# DWU-099

The suite exercises `std.http.file_server` over the same assets through both
`OsFs` and `EmbedFs`:

- content types, index files, trailing-slash redirects, listings, fallback
- `ETag`, `If-None-Match`, `304`, and `HEAD`
- bounded, open-ended, suffix, clamped, malformed, and multiple ranges
- encoded separator/NUL/backslash/dot-segment and invalid UTF-8 rejection
- bounded streaming and immediate cancellation with handle cleanup

OS-only coverage adds symlink-file and symlink-directory escapes plus a live
`race.txt` swap between a regular file and an outside-pointing symlink. The
runner also performs one loopback HTTP exchange and checks the outside
sentinel remains unchanged.

Run from the repository root:

```sh
bash tests/dwu/099/run_tests.sh
```

The runner stages a compiler against this worktree's `std`, builds
`std/fs/os/native.c`, and runs the suite in regular and `--sanitize=mem`
modes. It prints `skipped=0` and `dirty_files=0` on success.
