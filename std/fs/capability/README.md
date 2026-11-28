# Kovar FS Capability

`std.fs.capability` defines the bounded, object-safe filesystem capability
contract for Kovar. The intended public source is `capability.kova`; the
checked-in bridge alias is `capability.keel` while the current compiler
consumes `.keel` source.

The module defines contracts and values only. It performs no host I/O and does
not duplicate lexical path processing from `std.path.components`.

## Rooted Capability

An `Fs` value is a capability over one backend root. `open` and `open_dir`
accept backend-relative `PathView` values and return opaque, backend-owned
`File` and `Dir` tokens. The tokens never contain a host path and cannot widen
the capability. A file handle captures the read/write access granted by its
`OpenOptions`; positional reads and writes are checked against that handle,
not only against backend-wide capabilities. Closing a file or directory handle
invalidates it for subsequent operations.

Confinement is a backend responsibility in the open operation itself. A
backend must reject absolute paths, escaping parent components, symlink
escapes, forbidden mount crossings, and component-swap races while opening.
Checking a path lexically before a separate open is not sufficient.
`std.path.components` supplies syntax and component processing; it does not
resolve links or establish confinement.

## Operations

`Fs` is object-safe and can be used as `dyn Fs`. Its methods cover:

- rooted `open` and `open_dir`
- bounded `read_dir`, returning an owning `ReadDir` iterator
- path metadata, open-file length, and mutation operations
- offset-based `read_at` and `write_at`
- file and directory sync, handle close, and capability discovery

`ReadDir.next` yields at most the snapshot bound supplied to `read_dir`.
Backends return `FsError.LimitExceeded` instead of silently truncating an
oversized directory. `ReadDirBuilder.finish` transfers the snapshot to a
move-only `ReadDir`. `ReadDir.close` releases the entries and is idempotent.
Call `ReadDir.destroy` to consume the iterator, whether it is open or closed.

Positional I/O never changes a shared file cursor. `read_at` returns a newly
owned `ByteBuffer` limited by the explicit `max_bytes`; `write_at` writes all
provided bytes at the requested offset and returns the byte count.
`file_len` reads the length through a live file handle. It continues to
describe that file after the original path is renamed or replaced.

## Capability Discovery

`FsCapabilities` advertises individual operations, including read and write
access, directory iteration, metadata, mutation, and positional read/write.
`FsCapabilities.is_read_only()` is true when no write or mutation operation is
advertised. `supports(FsOperation.Open)` reports only whether some open mode is
available. Callers that have already selected `OpenOptions` must use
`supports_open(options)` to admit the requested read/write/create mode. Other
operations use `supports(FsOperation)`. A backend must return
`FsError.Unsupported` for an operation it does not advertise, and
`FsError.ReadOnly` for a write attempted through a read-only capability.

## Errors

`FsError` distinguishes missing entries, permission failures, read-only
capabilities, lexical escapes, symlink escapes, mount crossings, unsupported
operations, invalid paths, options, and offsets, invalid handles, type
mismatches, limits, and closed handles. Escapes, permission failures, and
unsupported operations are intentionally separate so callers can make policy
decisions without parsing messages.

## Example

```kova
import std.bytes.{ByteBuffer}
import std.fs.capability.{Fs, OpenOptions}
import std.path.components.{PathView}

fn read_config(fs: dyn Fs) -> Result[ByteBuffer, std.fs.capability.FsError] {
    let file = try fs.open(
        PathView.posix("config/service.toml"),
        OpenOptions.read_only(),
    )
    defer fs.close_file(file) catch |_| {}
    return fs.read_at(file, 0, 65536)
}
```
