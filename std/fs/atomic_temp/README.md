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
`RESOLVE_NO_XDEV`. macOS uses `O_RESOLVE_BENEATH` and `O_NOFOLLOW_ANY`.

## RootDir

`RootDir.open(path)` resolves the host path once, opens the resulting
directory, and holds that descriptor. `AtomicFile` and `TempDir` duplicate the
descriptor before use, so closing the `RootDir` does not invalidate children
already created from it.

Paths accepted by `AtomicFile` are relative POSIX paths. Absolute paths,
parent components, NUL bytes, empty paths, and overlong components are
rejected. Every parent component is resolved beneath the held root without
following symlinks or crossing a mount.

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

`AtomicFile` creates a uniquely named sibling of the destination with
`O_CREAT | O_EXCL | O_NOFOLLOW` and mode `0600`. The destination directory
entry is not touched until commit:

1. `write` / `write_all` / `write_bytes` / `write_str` write directly to the
   staging descriptor.
2. `flush` and `sync` both `fsync` the staging file. Writes are synchronous
   POSIX writes, so there is no process-local buffering to drain.
3. `commit` or `persist` performs `fsync(stage)`, closes the stage descriptor,
   atomically renames the stage over the destination, then attempts
   `fsync(parent directory)`.

The staging entry is visible beside the destination before commit. The
destination's bytes, type, and existence remain unchanged until the rename.
An existing destination is replaced atomically; a destination directory causes
commit to fail without replacing it. A destination that is itself a symlink is
replaced as a directory entry; its external target is never opened or changed.

### Durability

A successful commit means the staged file contents were synced before the
rename. The parent-directory sync is attempted on POSIX but is best effort:
filesystems that reject directory `fsync` with `EINVAL` or `ENOTSUP` do not
make an already completed rename report failure. A hard directory-sync error
also cannot roll back the rename and is not reported as a commit failure. On
such filesystems the new directory entry is visible and file data is durable,
but the rename's directory-entry persistence after power loss is not
guaranteed.

### Failure and cleanup

Before the rename, any commit failure closes the stage, unlinks it only if the
name still identifies the inode this handle created, and leaves the previous
destination intact. After a successful rename, commit has already changed the
destination; cleanup never unlinks the destination.

`abort`, `abort_if_uncommitted`, and `close` are idempotent and remove only the
owned staging sibling. `close` without commit has abort semantics. Keel has no
implicit user-defined destructor, so a linear resource must be closed,
aborted, or destroyed explicitly:

```keel
let mut output = try AtomicFile.create("/srv/service", "state.bin")
defer output.destroy()
try output.write_all(payload)
try output.commit()
```

The native bridge also registers live staging files and temporary directories
with `atexit`, so a normal process exit cleans resources that were not
explicitly destroyed.
`SIGKILL`, power loss, and similar non-recoverable interruption cannot run
user-space cleanup; such an interruption may leave a hidden `.keel-atomic-*`
sibling or temporary directory. It cannot expose a partially written
destination, because the rename never ran.

## TempDir

`TempDir.create(root)` allocates a cryptographically random, dot-prefixed name
and creates it as a direct child of the root with mode `0700`. Collisions are
retried with fresh names; `create_with_prefix` validates the caller's prefix.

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
directory. A child symlink is unlinked with its parent directory descriptor;
it is never opened or followed. Actual child directories are opened with
`O_DIRECTORY | O_NOFOLLOW`, and each final `rmdir` checks the recorded
device/inode pair so a concurrently replaced entry is not removed. A child on
a different device is left in place rather than traversed as a mount crossing.

An already missing temporary directory, or a name replaced by an unrelated
entry, is treated as already cleaned and does not panic. Cleanup continues past
individual `ENOENT` races and reports the first remaining I/O failure.

All native allocations and path lengths are checked. Long names, descriptor
exhaustion, allocation failure, and filesystem errors surface as `FsError`
values rather than panics.
