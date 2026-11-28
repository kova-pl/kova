# Deterministic In-Memory `Fs`

`std.fs.mem.MemFs` implements `std.fs.capability.Fs` over a private,
backend-owned entry table. It performs no host I/O.

## Construction

Every backend root has a positive issuer ID. Handles contain the issuer and
the handle kind, so a `File` or `Dir` token cannot be used against another
backend or as a token of the wrong kind.

```keel
import std.fs.mem.{MemFs}

let mut fs = try MemFs.create(1)
defer fs.destroy()
```

`MemFs.create(issuer)` creates a read-write root,
`MemFs.read_only(issuer)` creates a read-only root, and
`MemFs.with_capabilities(issuer, caps)` creates a root with explicit
capabilities. Use a distinct issuer for each live instance.

## Determinism

- Paths are normalized by processing POSIX components and dropping `.`
  components.
- `read_dir` returns a bounded snapshot in bytewise lexicographic name order.
- The same construction and mutation sequence therefore produces the same
  entries, handles, metadata, reads, and writes.
- `Metadata` exposes only `kind` and `len`, both of which are derived directly
  from the current entry table. The backend does not synthesize timestamps.

## Confinement

Paths are capability-relative and must use `PathStyle.Posix`. The backend
rejects empty paths, embedded NUL bytes, absolute paths, Windows-style paths,
and every parent (`..`) component with `FsError.InvalidPath` or
`FsError.PathEscape`. Lookups walk each normalized component, so a file cannot
be used as an intermediate directory.

The root cannot be renamed or removed. A directory rename into itself or one
of its descendants is rejected with `FsError.InvalidPath`.

## Handles and I/O

`File` and `Dir` are opaque tokens whose validity and access rights are owned
by the issuing `MemFs`. A closed handle remains closed across repeated
`close_file` or `close_dir` calls, and operations on it return
`FsError.Closed`.

Open files reference stable entry slots. Removing or renaming a path does not
invalidate another open handle; removed data stays readable and writable
through existing handles until the backend is destroyed. `read_dir` snapshots
are independent of later mutations and use the move-only `ReadDir` type.

`write_at` is always positional and never inherits an append cursor. An empty
write validates the offset and handle but does not extend the file. Writes
past EOF zero-fill the gap. `OpenOptions.append` grants write access but does
not affect positional writes.

## Resource Lifecycle

Call `close_file` and `close_dir` when finished with handles. `ReadDir.close`
releases its snapshot and is idempotent; `ReadDir.destroy` consumes the
iterator. Call `MemFs.destroy` after the last operation to release all entry
buffers, handle tables, and the root table. Destroy consumes the backend value;
do not use it after destruction.

## Example

```keel
import std.bytes.{ByteBuffer}
import std.fs.capability.{Fs, FsError, OpenOptions}
import std.fs.mem.{MemFs}
import std.path.components.{PathView}

fn write_config(fs: dyn Fs) -> Result[void, FsError] {
    let file = try fs.open(
        PathView.posix("config/service.toml"),
        OpenOptions.create_new(),
    )
    defer fs.close_file(file) catch |_| {}
    let data = match ByteBuffer.from_str("mode = \"safe\"\n") {
        Ok(value) => value,
        Err(_) => { return Err(FsError.Io) },
    }
    defer data.destroy()
    let _ = try fs.write_at(file, 0, data)
    return Ok(void)
}
```
