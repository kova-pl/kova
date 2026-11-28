# Atomic Files and Confined Temporary Directories

`std.fs.atomic_temp` adds crash-safe replacement and bounded temporary
directories on top of a resolved root capability.

The module has a small native companion because the rooted capability
intentionally exposes only direct-child mutation and does not unlink regular
files. The bridge performs the missing operations with held directory
descriptors; it never reopens an unchecked host path.

## Building

Compile the companion source and link it into the executable:

```sh
cc -std=c11 -Wall -Wextra -Werror -pthread -I include \
    -c std/fs/atomic_temp/native.c -o atomic_temp.o
keelc run app.keel --link-lib="$PWD/atomic_temp.o"
```

Linux requires `openat2` with `RESOLVE_BENEATH`, `RESOLVE_NO_SYMLINKS`, and
`RESOLVE_NO_XDEV`. If the umask masks owner read permission, the bridge uses
`fchmodat2` on a path descriptor or the descriptor's procfs link on older
systems.
macOS uses `O_RESOLVE_BENEATH` and `O_NOFOLLOW_ANY`. Publishing a temporary
directory requires filesystem support for an exclusive rename
(`RENAME_NOREPLACE` on Linux or `RENAME_EXCL` on macOS).

## RootDir

`RootDir.open(path)` resolves the host path once, opens the resulting
directory, and holds that descriptor. `AtomicFile` and `TempDir` duplicate the
descriptor before use, so closing the `RootDir` does not invalidate children
already created from it.

Paths accepted by `AtomicFile` are relative POSIX paths. Absolute paths,
parent components, terminal dots, NUL bytes, empty paths, and overlong
components are rejected. Every parent component is resolved beneath the held
root without following symlinks or crossing a mount.

For an atomic file, the root and every directory from it through the
destination's parent must be owned by the effective user and deny group and
other writes. A temporary directory's root has the same requirement. Use a
filesystem that enforces POSIX ownership and mode bits. On macOS these
directories must have no extended ACL entries and the volume must enforce
ownership. The bridge checks these protections before staging and returns
`PermissionDenied` for shared writable locations. Before an atomic file
commit it rechecks the directory chain from the held root and verifies that
the destination parent still resolves to the held directory. To work under
a shared location such as `/tmp`, pass a private subdirectory as the root.

Keep these protections in place for the lifetime of each handle. The bridge
assumes that processes with the same effective UID and privileged processes cooperate.
A same-UID process with filesystem access can enter a `0700` workspace or
replace its entry during setup. Treat any untrusted process as a separate
security principal or confine its filesystem access with an OS sandbox.

```keel
let mut root = try RootDir.open("/srv/service")
defer root.destroy()

let mut output = try root.atomic_file("config/routes.json")
defer output.destroy()
try output.write_str("{}\n")
try output.commit()
```

For one-shot use, `AtomicFile.create(root_path, relative_destination)` and
`TempDir.create(root_path)` open and release a temporary `RootDir`
automatically. Use the `RootDir` form when several operations should share one
resolved capability.

## AtomicFile

`AtomicFile` creates a randomly named `0700` staging directory beside the
destination and retains its descriptor. It creates the staged file inside
with `O_CREAT | O_EXCL | O_NOFOLLOW` and mode `0600`.

1. `write` / `write_all` / `write_bytes` / `write_str` write directly to the
   staging descriptor.
2. `flush` and `sync` both `fsync` the staging file. Writes are synchronous
   POSIX writes, so there is no process-local buffering to drain.
3. `commit` or `persist` performs `fsync(stage)`, keeps that descriptor
   open while atomically renaming the stage from the held directory over the
   destination, then attempts to sync the staging directory, retire it, and
   sync the destination parent.

The staging directory is visible beside the destination before commit.
Commit and abort continue using the held directory if its name changes.
The destination's bytes, type, and existence remain unchanged until the rename.
An existing destination is replaced atomically; a destination directory causes
commit to fail without replacing it. A destination that is itself a symlink is
replaced as a directory entry; its external target is never opened or changed.

### Durability

A successful commit means the staged file contents were synced before the
rename. Directory syncs are best effort:
filesystems that reject directory `fsync` with `EINVAL` or `ENOTSUP` do not
make an already completed rename report failure. A hard directory-sync error
also cannot roll back the rename and is not reported as a commit failure. On
such filesystems the new directory entry is visible and file data is durable,
but the rename's directory-entry persistence after power loss is not
guaranteed.

### Failure and cleanup

Before the rename, any commit failure closes the stage, unlinks it only if the
name still identifies the inode this handle created, and leaves the previous
destination intact. If the parent loses its protection, cleanup returns a
permission error and leaves the stage in place. A write that accepts a prefix
before failing poisons the stage. Later writes, syncs, and commit return that
error, and abort or a failed commit cleans up the stage. Start a fresh
`AtomicFile` to retry the data.

`abort`, `abort_if_uncommitted`, and `close` are idempotent. They remove the
owned staging file and retire its empty workspace. `close` without commit has
abort semantics. Keel has no implicit user-defined destructor, so a linear
resource must be closed, aborted, or destroyed explicitly:

```keel
let mut output = try AtomicFile.create("/srv/service", "state.bin")
defer output.destroy()
try output.write_all(payload)
try output.commit()
```

The native bridge also registers live staging files and temporary directories
with `atexit`. On normal process exit it waits for active bridge operations
before releasing remaining resources.
`SIGKILL`, power loss, and similar non-recoverable interruption cannot run
user-space cleanup; such an interruption may leave a hidden `.keel-atomic-*`
sibling or temporary directory. It cannot expose a partially written
destination, because the rename never ran.

## TempDir

`TempDir.create(root)` creates a mode `0700` directory inside a private
workspace and opens it there, including under a restrictive umask. It
atomically moves the directory to a cryptographically random, dot-prefixed
name directly under the root and retains the original descriptor. If the
public name is occupied, it retries with a fresh name.
`create_with_prefix` validates the caller's prefix.

`close` recursively removes the directory unless `keep` or `persist` was
called. `keep` and `persist` close the native descriptors but leave the
directory in place; a later `close`/`destroy` only releases bookkeeping.
`path` / `relative_path` return the path relative to the creating `RootDir`.

```keel
let mut temporary = try TempDir.create("/srv/service")
defer temporary.destroy()
let rel = temporary.path()
// Use /srv/service/<rel>.
```

Recursive cleanup walks only descriptors opened beneath the temporary
directory. It unlinks child symlinks from their parent directory and opens
child directories with the same confinement checks used for path resolution.
On Linux it checks every child for mount boundaries, including same-device
directory and regular-file bind mounts. Cleanup leaves mounted children
intact and returns `CrossMount`. It also checks child directory permissions
before scanning, so a directory open to other writers can cause cleanup to
return `PermissionDenied` and leave part of the tree.

An already missing temporary directory, or a name replaced by an unrelated
entry, is treated as already cleaned and does not panic. Cleanup continues past
individual `ENOENT` races and reports the first remaining I/O failure.

All native allocations and path lengths are checked. Long names, descriptor
exhaustion, allocation failure, and filesystem errors surface as `FsError`
values rather than panics.
