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
dwu-072 native staging PASS
dwu-072 zip extraction PASS
dirty_files=0
```

Run the native staging checks independently on Linux or macOS without
`keelc` using `bash tests/dwu/072/run_native_smoke.sh`.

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
- EOCD signatures in archive comments with invalid or ambiguous directories,
  including a structurally valid directory with a nonzero disk number.
- Local/central name, flags, method, size, and CRC mismatches; data corruption;
  Zip64 markers; unsupported compression; truncated archives; directory data.
- Failure before commit leaves the destination unchanged, including an archive
  whose first entry is valid and whose later entry is rejected.
- `ForbidOverwrite` rejects existing files. `ReplaceRegularFile` publishes a new
  file through the atomic replacement capability and preserves existing handles.
- Case-insensitive destination aliases and file/directory prefixes reject
  before creating entries. The real filesystem fixture checks its own case
  behavior.
- An OS file-size limit interrupts a staged write. The final path and staging
  entry are absent after failure, an earlier file remains intact, and an
  occupied destination rejects atomic publication.
- At the native sync boundary, the destination directory is empty and the
  staging inode has no links. Publication links it on Linux and clones it on
  macOS. A sync failure discards the stage, and a competing destination symlink
  stays in place.
- On macOS, a competing process replaces the stage before the inode check or
  reuses its old name during sync. The first case fails before writing. After
  detachment, both successful publication and sync failure preserve the
  competing entry. An injected unlink success with a still-linked stage also
  fails before writing or publication.
- Real `OsFs` extraction of flat archives plus top-level and nested symlink
  escape attempts against a host directory. A hard-linked destination rejects
  replacement before mutation on `OsFs`.
- Memory sanitizer and whitespace checks.
