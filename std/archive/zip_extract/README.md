# `std.archive.zip_extract`

Bounded, traversal-safe ZIP extraction over the
`std.fs.capability.Fs` contract.

The checked-in bridge source uses `.keel`; the package contract is written for
Kovar `.kova` sources.

## API

```keel
import std.archive.zip_extract.{
    AtomicReplaceFs,
    ExtractError,
    ExtractLimits,
    ExtractReport,
    OverwritePolicy,
    extract,
    extract_with_replacement,
}
```

`extract(fs, archive, limits)` borrows the complete archive in a
`ByteBuffer`, validates and decodes every entry, then commits the resulting
manifest through the confined filesystem capability.

`ExtractLimits.new()` installs conservative defaults:

| Field | Default | Meaning |
| --- | --- | --- |
| `max_entries` | 1024 | Central-directory entries |
| `max_entry_uncompressed_bytes` | 16 MiB | Actual decoded bytes per file |
| `max_total_uncompressed_bytes` | 64 MiB | Actual decoded bytes per call |
| `max_compression_ratio` | 256 | Expanded bytes per compressed byte |
| `max_path_depth` | 32 | Normalized path components |
| `max_path_bytes` | 4096 | Normalized UTF-8 path bytes |
| `overwrite_policy` | `ForbidOverwrite` | Existing destination handling |

`OverwritePolicy.ForbidOverwrite` stages and syncs each file before publishing
it atomically at a vacant destination. Directories may already exist, so
several archives can share a destination tree.
`OverwritePolicy.ReplaceRegularFile` requires `extract_with_replacement` and
an `AtomicReplaceFs` backend when a destination file already exists.
That backend publishes a fully written file by atomically
replacing the directory entry within the same confined root. Existing handles
and other hard links retain the original inode and contents. With plain
`extract`, a request to replace an existing regular file fails preflight with
`DestinationUnsupported`. This includes `std.fs.os.OsFs`, whose rename operation
requires a vacant destination.

## Validation

The parser accepts one EOCD record with an optional comment, one central
directory immediately before it, and ZIP32 sizes. It checks the structure of
the central directory for every candidate EOCD that reaches the end of the
archive and rejects ambiguous archives. Multi-disk archives,
Zip64 markers, data descriptors, encryption, and compression methods other
than stored (0) and Deflate (8) are rejected.

Each central entry is cross-checked against its local file header:

- exact name bytes and length
- flags and compression method
- CRC32, compressed size, and uncompressed size
- non-overlapping local-header/data ranges

Entry names are canonical UTF-8 POSIX-relative paths. Absolute paths, `/` or
`\` prefixes, drive and stream colons, UNC and backslash forms, NUL/control
bytes, empty or dot components, parent traversal, trailing dot/space
components, and file/directory prefix conflicts are rejected. The extractor
uses the destination backend's path keys to detect duplicate names and
file/directory prefix conflicts, including aliases of absent entries. Both
overwrite policies apply these checks after removing one trailing slash from
directory names.

Unix external-attribute modes reject symlinks, FIFOs, character devices,
block devices, and sockets. MS-DOS volume-label, device, reparse-point, and
encrypted attributes are rejected too. ASi Unix extra fields carrying hard-link
targets are rejected; ordinary timestamp and ownership extras are ignored.

Deflate payloads are decoded through
`std.compress.bounded_stream.deflate_stream.DeflateReader`. The declared
uncompressed size is only a consistency check: the reader enforces the actual
per-entry, cumulative, and compression-ratio ceilings while expanding, and the
result must then match the declared size and CRC32.

## Failure contract

EOCD/central/local parsing, path validation, conflict detection, bounded
decompression, CRC verification, and destination preflight all complete before
the first destination mutation. Archive, policy, checksum, decompression, or
preflight failures therefore leave the destination unchanged.

The commit phase itself is fail-stop. Directories are created before files. A
file becomes visible at its final path after the backend finishes writing and
syncing it. If the backend fails during commit, entries already committed by
that call remain and the error is returned. Callers that need all-or-nothing
directory replacement should extract into a fresh backend root and publish it
with their own atomic rename.

Extracting nested entries requires a backend that can create directories and
atomically publish files through the capability at nested paths.
`std.fs.os.OsFs` handles flat archives on filesystems with the platform's
atomic staging support. It returns `DestinationUnsupported` for nested name
changes or unavailable staging. The DWU-072 suite uses a deterministic
capability backend for nested coverage and `OsFs` for real host confinement
checks.

## Example

```keel
let file = try fs.open(PathView.posix("archive.zip"), OpenOptions.read_only())
defer fs.close_file(file) catch |_| {}
let archive = try fs.read_at(file, 0, 67108864)
defer archive.destroy()

let report = try extract(fs, archive, ExtractLimits.new())
println("files=" ++ report.files)
```
