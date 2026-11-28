# Rooted OS `Fs`

`std.fs.os.OsFs` implements the `std.fs.capability.Fs` contract over a trusted
root directory. `OsFs.rooted` accepts a relative or absolute host path for that
directory. The resulting capability accepts POSIX, root-relative `PathView`
values and rejects absolute paths, parent components, empty paths, and NUL
bytes.

## Confinement

Each path lookup starts at the held root descriptor. Linux uses `openat2` with
`RESOLVE_BENEATH`, `RESOLVE_NO_SYMLINKS`, and `RESOLVE_NO_XDEV`. macOS uses
root-relative beneath and no-symlink lookup flags and checks the resolved
object's volume and, for nested paths, its live path. Symlinks can be
inspected with `metadata(path, false)`. Following one returns
`FsError.SymlinkEscape`.

File creation, directory creation and removal, and rename are supported for
direct children of the root. On Linux and macOS, `remove_file` returns
`FsError.Unsupported` for an existing regular file because neither platform
provides an atomic regular-file-only unlink. Nested name changes return `FsError.Unsupported`
when they would require acting through a movable parent descriptor. Existing
nested files and directories support lookup and handle-based I/O. File
truncation happens on the validated file descriptor. Rename uses an atomic
no-replace operation and returns `FsError.AlreadyExists` for an occupied
destination.

`create_file_atomic` writes and syncs the file before publishing it atomically
as a direct child of the root. Linux links an unnamed `O_TMPFILE` inode from
its descriptor, using procfs when the caller lacks `CAP_DAC_READ_SEARCH`.
macOS creates an empty file with `O_CREAT | O_EXCL` and a 64-bit random suffix
in a private system-provided per-user directory on the same volume. It checks
the entry against the open descriptor to reject an already visible replacement,
then unlinks it. The backend requires `st_nlink == 0` on that descriptor
before writing.

On macOS, the staging directory owner's UID is inside the trust boundary.
XNU lacks `O_TMPFILE`, `funlink`, and an inode-conditioned `unlinkat`. A
same-UID process can replace the name between the inode check and unlink,
causing the unlink to remove the replacement and leave the original stage
linked. A second `0700` directory also permits access by that UID. If the
stage is still linked after unlink returns, the backend fails before writing.

After syncing, `fclonefileat` uses the staged descriptor to atomically create
a copy-on-write clone at a vacant destination. Closing the descriptor releases
the unnamed stage on success or failure. This requires filesystem support for
cloning an unlinked file. Filesystems without the required staging support
return `FsError.Unsupported`.

Path keys reflect the destination directory's filename rules. On macOS,
`OsFs` supplies ASCII keys for APFS and HFS volumes using the volume's case
setting. On Linux, it supplies keys for ext4, F2FS, tmpfs, OverlayFS, and Btrfs.
Linux casefolded directories also use ASCII keys. Keys for other names or
unrecognized filesystems return `FsError.Unsupported`.

## Handles and limits

`File` and `Dir` are opaque tokens issued by one backend. File tokens retain
the access rights granted at open. The backend reuses closed handle slots.
Each slot's generation keeps previously issued tokens closed. Handle storage
tracks peak use across file and directory handles. The token space allows
65,536 slots per backend and 1,048,575 backend IDs per process. Exhausted
IDs or generations produce `FsError.LimitExceeded`.
`read_at` returns an owned buffer,
including for empty reads. `read_dir` returns a move-only snapshot or an
error if the directory exceeds the caller's entry limit or enumeration fails.

`OsFs.close` and `OsFs.destroy` close the root and all outstanding handles.
Either call invalidates every copy of the backend. Calls through a closed
backend return `FsError.Closed`, and its operation capabilities are disabled.

`capabilities` reflects the runtime's current `FS_READ` and `FS_WRITE` bits.
Read operations return `FsError.Unsupported` when read access is absent.
Writes and mutations return `FsError.ReadOnly` without write access.

## Native build

Compile the companion C source with the target's C compiler and link the
object into the Keel executable. Linux requires a kernel with `openat2` and
a C toolchain with the Linux UAPI headers. macOS requires the beneath and
no-symlink lookup flags exposed by the SDK and kernel.

```sh
cc -std=c11 -pthread -c std/fs/os/native.c -o os_fs.o
keelc run main.keel --link-lib="$PWD/os_fs.o"
```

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
