# Kovar Embedded FS Backend

`std.fs.embed` implements the `std.fs.capability.Fs` contract over an
immutable, path-sorted collection of embedded files and directories. It never
touches the host filesystem and never returns mutable access to asset storage.
The checked-in bridge source uses `.keel`; the intended Kovar source name is
`embed.kova`.

## Construction

Assets can be supplied as a table of `EmbedEntry` values or through
`EmbedFsBuilder`.

```kova
import std.collections.{Vec}
import std.fs.embed.{EmbedEntry, EmbedFs}

fn site_assets() -> Result[EmbedFs, std.fs.capability.FsError] {
    let entries = Vec[EmbedEntry].create()
    entries.push(EmbedEntry.file("index.html", "<h1>Keel</h1>"))
    entries.push(EmbedEntry.file("assets/app.css", "body { margin: 0; }"))
    entries.push(EmbedEntry.directory("assets/empty"))
    return EmbedFs.from_entries(entries)
}
```

Builder form:

```kova
let mut builder = EmbedFs.builder()
try builder.add_file("config/default.toml", "mode = \"safe\"")
try builder.add_dir("public/empty")
let fs = try builder.build()
```

Paths are backend-relative POSIX paths. Construction rejects empty paths,
embedded NUL bytes, absolute paths, parent components, and duplicate entries.
Missing parent directories are created implicitly. A file cannot also be an
ancestor of another entry.

`EmbedFs.from_assets` is an alias for `EmbedFs.from_entries`.

## Read-Only Contract

Capability discovery returns `FsCapabilities.read_only()`:

- Files can be opened read-only, read positionally with `read_at`, metadata
  can be queried, and directories can be opened and iterated.
- Every write-open mode returns `FsError.ReadOnly`.
- `write_at`, `create_dir`, `remove_file`, `remove_dir`, and `rename` return
  `FsError.ReadOnly`.
- `sync_file` and `sync_dir` validate their handles and succeed without host
  I/O.

File and directory handles are opaque, issuer-bound tokens. Passing a handle
from one `EmbedFs` to another returns `FsError.InvalidHandle`. Closing a handle
is idempotent; later reads, syncs, or directory snapshots return
`FsError.Closed`.

## Paths and Confinement

Open operations validate and normalize paths before lookup. Repeated
separators and interior `.` components are accepted. Absolute paths and any
`..` component return `FsError.PathEscape`; invalid text and unsupported path
styles return `FsError.InvalidPath`. The backend has no symlink entries, mount
points, or host path to escape to.

## Directory Snapshots

`read_dir` returns a move-only, bounded `ReadDir` snapshot. Entries are sorted
by path at construction, so repeated snapshots have deterministic ordering
independent of insertion order. If the directory contains more entries than
`max_entries`, the operation returns `FsError.LimitExceeded` instead of
truncating. Closing a snapshot releases its entries and is idempotent.

## Ownership

`EmbedFs.destroy` releases the backend's node table, handle tables, and issuer
identity. Destroy open handles before the backend; handles do not retain a
host path or extend backend lifetime.
