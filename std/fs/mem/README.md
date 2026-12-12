# Deterministic In-Memory `Fs`

`std.fs.mem.MemFs` implements `std.fs.capability.Fs` over a private,
backend-owned entry table. It performs no host I/O.

## Construction

Every backend root has a positive caller-supplied issuer ID and a distinct
runtime generation. Handles encode the generation and the handle kind.
A replacement root gets a fresh generation even when it uses the same
issuer, so stale file and directory tokens remain invalid.

```keel
import std.fs.mem.{MemFs}

let mut fs = try MemFs.new(1)
defer fs.destroy()
```

`MemFs.create(issuer)` creates a read-write root,
`MemFs.read_only(issuer)` creates a read-only root, and
`MemFs.with_capabilities(issuer, caps)` creates a root with explicit
capabilities. The issuer is available through `fs.issuer()`. Construction
reports allocation failures as `FsError` and returns `LimitExceeded` when
the handle generation range is exhausted.

## Determinism

- Paths are normalized by processing POSIX components and dropping `.`
  components.
- `read_dir` returns a bounded snapshot in bytewise lexicographic name order.
- The same construction and mutation sequence produces the same entries,
  metadata, reads, and writes. Handle tokens identify their issuing root.
- `Metadata` exposes only `kind` and `len`, both of which are derived directly
  from the current entry table. The backend does not synthesize timestamps.

## Confinement

Paths are capability-relative and must use `PathStyle.Posix`. The backend
rejects empty paths, embedded NUL bytes, absolute paths, Windows-style paths,
and every parent (`..`) component with `FsError.InvalidPath` or
`FsError.PathEscape`. Lookups walk each normalized component, so a file cannot
be used as an intermediate directory.

The root cannot be renamed or removed. Renaming a directory to a path inside
itself returns `FsError.InvalidPath`.

## Handles and I/O

`File` and `Dir` are opaque tokens whose validity and access rights are owned
by the issuing `MemFs`. A closed handle remains closed across repeated
`close_file` or `close_dir` calls, and operations on it return
`FsError.Closed`.

Open files reference stable entry slots. Removing or renaming a path does not
invalidate another open handle; removed data stays readable and writable
through existing handles until the backend is destroyed. `read_dir` snapshots
are independent of later mutations and use the move-only `ReadDir` type.
If an `open` fails, existing file contents and directory entries stay intact.

`write_at` is always positional and never inherits an append cursor. An empty
write validates the offset and handle but does not extend the file. Writes
past EOF zero-fill the gap. `OpenOptions.append` grants write access but does
not affect positional writes.

## Resource Lifecycle

Call `close_file` and `close_dir` when finished with handles. `ReadDir.close`
releases its snapshot and is idempotent; `ReadDir.destroy` consumes the
iterator. The move-only `MemFs` owns its tables, entry names, and file buffers
independently of the active memory scope. Call `MemFs.destroy` or `MemFs.close`
after the last operation to consume the root and release that storage.

## Example

```keel
import std.bytes.{ByteBuffer}
import std.fs.capability.{Fs, FsError, OpenOptions}
import std.fs.mem.{MemFs}
import std.path.components.{PathView}

fn write_config() -> Result[void, FsError] {
    let mut fs = try MemFs.new(1)
    defer fs.destroy()
    try fs.create_dir(PathView.posix("config"))
    let file = try fs.open(
        PathView.posix("config/service.toml"),
        OpenOptions.create_new(),
    )
    defer fs.close_file(file) catch |_| {}
    let data = match ByteBuffer.from_str("mode = \"safe\"\n") {
        Ok(move value) => value,
        Err(_) => { return Err(FsError.Io) },
    }
    defer data.destroy()
    let _ = try fs.write_at(file, 0, data.as_slice())
    return Ok(void)
}
```
