# DWU-072: Bounded, traversal-safe ZIP extraction

Acceptance coverage for `std/archive/zip_extract/**`.

## Run

```sh
tests/dwu/072/run_tests.sh
```

The runner resolves the compiler from `KEELC`, `$ROOT/build/keelc`,
`/Users/jihuayu/code/keel/build/keelc`, then `PATH`. It compiles the rooted OS
filesystem backend, checks formatting and compilation, runs the suite with
`--sanitize=mem`, compares the expected output, verifies that host symlink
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
- Entry-count ceilings and duplicate or file/directory prefix conflicts.
- Local/central name, flags, method, size, and CRC mismatches; data corruption;
  Zip64 markers; unsupported compression; truncated archives; directory data.
- Failure before commit leaves the destination unchanged, including an archive
  whose first entry is valid and whose later entry is rejected.
- `ForbidOverwrite` rejects existing files while `ReplaceRegularFile` replaces
  only verified regular files.
- Real `OsFs` extraction of flat archives plus top-level and nested symlink
  escape attempts against a host directory.
- Memory sanitizer and whitespace checks.
