# Rooted OS `Fs`

`std.fs.os.OsFs` implements the `std.fs.capability.Fs` contract over one
trusted root directory. Paths passed to the capability are POSIX,
backend-relative `PathView` values; they never name a host path directly.

## Confinement

The backend holds a descriptor for the root directory. Each lookup duplicates
that descriptor and walks one component at a time with
`openat(..., O_NOFOLLOW)`, so:

- absolute paths and parent (`..`) components are rejected before lookup;
- embedded NULs, empty paths and non-POSIX path styles are rejected;
- intermediate and final symlinks are rejected with `FsError.SymlinkEscape`;
- mutations use the same parent descriptors as lookup (`mkdirat`,
  `unlinkat`, and `renameat`) rather than re-joining a host path;
- directory and file device changes beneath the root are rejected with
  `FsError.CrossMount`.

The backend targets POSIX systems that provide `openat`, `pread`, `pwrite`,
and directory `fsync`.

## Handles and limits

`File` and `Dir` values are opaque tokens issued by one `OsFs` instance.
Handles capture read/write rights at open time and become `FsError.Closed` at
close. `read_dir` takes a bounded snapshot with `ReadDirBuilder`; it returns
`FsError.LimitExceeded` instead of truncating an oversized directory.

`OsFs.destroy` closes the root descriptor and every handle still open in the
captured backend value. Callers should close handles promptly and destroy the
backend after their last operation.

## Capabilities

`capabilities` reflects the runtime's current `FS_READ` and `FS_WRITE` bits.
Read operations are rejected with `FsError.Unsupported` when read access is
absent. Writes and mutations return `FsError.ReadOnly` without write access.

## Example

```keel
import std.fs.capability.{Fs, OpenOptions}
import std.fs.os.{OsFs}
import std.path.components.{PathView}

fn read_config(root: String) -> Result[void, std.fs.capability.FsError] {
    let fs = try OsFs.rooted(root)
    defer fs.destroy()
    let file = try fs.open(
        PathView.posix("config/service.toml"),
        OpenOptions.read_only(),
    )
    defer fs.close_file(file) catch |_| {}
    let bytes = try fs.read_at(file, 0, 65536)
    defer bytes.destroy()
    return Ok(void)
}
```
