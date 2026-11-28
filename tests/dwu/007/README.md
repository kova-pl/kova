# DWU w1-007: sequential tar

This suite covers the Kovar `std.archive.tar` reader and writer:

- 512-byte USTAR headers with octal and base-256 numeric fields.
- Header checksum generation and verification.
- USTAR prefix/name path splitting.
- PAX `x` and `g` records for long paths, long link targets, sizes above
  8 GiB, and nanosecond mtimes.
- Sequential payload framing, zero padding, and the required two-block EOF.
- Rejection of truncated headers/data, bad checksums, bad padding, malformed
  PAX lengths, invalid typeflags, and invalid sizes.

## Public shape

- `TarReader.create(archive)` borrows a `ByteBuffer`; `next()` returns
  `Ok(None)` only after two consecutive zero blocks.
- Reader-produced `TarEntry` values own copied payloads; call `destroy()` after
  use.
- `TarWriter.create()` appends entries and `finish()` emits the archive plus
  two zero blocks. Destroy the writer after taking the finished archive. The
  writer selects USTAR automatically and emits PAX records only when required.
- `TarEntry.regular`, `directory`, `symlink`, and `hard_link` build writer
  inputs with conservative default modes.

## Tests

- `header_test.keel`: header round-trip, base-256 size, path splitting, and
  checksum rejection/repair.
- `pax_test.keel`: record sizing, large sizes, high-resolution and negative
  mtimes, overlay precedence, unknown binary attributes, and malformed input.
- `reader_test.keel`: USTAR and PAX sequences, binary payloads, directories,
  symlinks, empty files, global PAX state, and bounded large sizes.
- `writer_test.keel`: USTAR/PAX round-trips, long paths and link targets,
  high-resolution timestamps, global PAX output, and empty archives.
- `rejection_test.keel`: truncation, bad checksum, corrupt PAX, padding,
  invalid typeflags, invalid sizes, and EOF rules.

## Run

```sh
bash tests/dwu/007/run.sh
```

Set `KEELC=/path/to/keelc` to override the compiler. The runner builds in a
temporary directory and removes it on exit.
