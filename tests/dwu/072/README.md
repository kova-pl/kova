# DWU-072: Bounded, traversal-safe ZIP extraction

Acceptance coverage for `std/archive/zip_extract/**`.

## Run

```sh
tests/dwu/072/run_tests.sh
```

The runner resolves the compiler from `KEELC`, `$ROOT/build/keelc`,
`/Users/jihuayu/code/keel/build/keelc`, then `PATH`. For the shared build under
`/Users/jihuayu/code/keel`, it uses this worktree's standard library and builds
`keel_rt` in scratch with CMake. It compiles the rooted OS filesystem backend,
checks formatting and compilation, runs the suite with
`--sanitize=mem`, compares the expected output, verifies that host link
escapes did not modify the outside directory, and runs `git diff --check`.

Expected output:

```text
dwu-072 zip extraction PASS
dirty_files=0
```

## Coverage

- Stored, Deflate, empty, directory, and multi-entry extraction through a
  deterministic capability backend, including implicit parent creation.
- Absolute paths, `..` traversal, drive/stream colons, backslash separators,
  NUL bytes, dot components, empty names, path depth, and path byte ceilings.
- Symlink, FIFO, character/block device, socket, DOS reparse/device, and hard
  link metadata rejection.
- Pre-existing destination symlinks, including a symlink as a parent component,
  under both overwrite policies.
- Per-entry, cumulative, and compression-ratio bomb ceilings enforced against
  actual decoded bytes even when the declared uncompressed size is forged.
- Entry-count ceilings, duplicate names under both overwrite policies, and
  file/directory prefix conflicts.
- EOCD signatures in archive comments with invalid or ambiguous directories.
- Local/central name, flags, method, size, and CRC mismatches; data corruption;
  Zip64 markers; unsupported compression; truncated archives; directory data.
- Failure before commit leaves the destination unchanged, including an archive
  whose first entry is valid and whose later entry is rejected.
- `ForbidOverwrite` rejects existing files. `ReplaceRegularFile` publishes a new
  file through the atomic replacement capability and preserves existing handles.
- Real `OsFs` extraction of flat archives plus top-level and nested symlink
  escape attempts against a host directory. A hard-linked destination rejects
  replacement before mutation on `OsFs`.
- Memory sanitizer and whitespace checks.
