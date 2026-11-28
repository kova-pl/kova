# Kovar Mount Routing Fs

`std.fs.mount` implements `MountFs`, a longest-prefix router over rooted
`std.fs.capability.Fs` backends. The checked-in bridge source is `mount.keel`;
the intended Kovar source name is `mount.kova`.

## Routing Contract

`MountFs.create(issuer)` creates a router with a private random handle tag.
It accepts a positive issuer below `2^31` for API compatibility, and router
instances may share an issuer. Register child capabilities with `mount`, `mount_read_only`, or
`mount_with_access`. Register one optional root fallback with `mount_root` or
`mount_root_read_only`.

Every path is validated and normalized before mount selection:

- only POSIX-style relative paths are accepted
- empty paths, NUL bytes, leading separators, trailing separators, and
  repeated separators are rejected
- `..` and rooted components return `FsError.PathEscape`
- interior `.` components are ignored

Mount prefixes use the same normalization. A prefix matches only a complete
path or a clean segment boundary, so `a` routes `a/file` but not `ab/file`.
The longest matching prefix wins. A matching prefix is stripped before the
child backend is called; opening the mount point itself delegates `.`.
Without a matching mount or root fallback, routing returns `FsError.NotFound`.

## Handles

`File` and `Dir` values returned by the router are wrapper-issued handles. Each
one records its owning mount and delegates only to that mount's child handle.
Router tokens encode a private router tag, kind, and ID as a negative
`i64`. Mounted backends can use any `i64` for their own opaque tokens, so another
`MountFs` can serve as a child. Pass each handle to the filesystem that issued
it. An invalid authentication tag or handle kind returns
`FsError.InvalidHandle`. Keep issued tokens private because a caller that knows
the exact `i64` can reconstruct the handle.

Issued handle IDs are allocated monotonically and only live records are stored.
An open reserves its record before delegating, and a failed child open recycles
the reservation ID. Closing removes a record. A later operation on that token
fails with `FsError.Closed`, and closing it again is safe. `destroy` attempts
to close every live child handle once and discards any close errors before
freeing the router records.
Call `close_file` or `close_dir` directly to inspect a close error. Callers own
the child backends and must keep them alive through router destruction.

## Mutation and Cross-Mount Errors

A read-only mount rejects opens that request write access and every mutating
operation with `FsError.ReadOnly`, including positional writes. Sync remains
available. Child capability gaps are reported as `FsError.Unsupported`.

`rename` validates and routes both endpoints before calling either backend. If
the endpoints resolve to different mount entries, it returns
`FsError.CrossMount` without mutating either side. Same-mount renames delegate
both stripped relative paths to the owning backend. A mount point cannot be
created, removed, or used as a rename endpoint.

Mount points are synthetic directory children. Removing a directory that has a
descendant mount fails with `FsError.DirectoryNotEmpty`, and renaming either an
ancestor of a descendant mount or a destination that is such an ancestor fails
with `FsError.PermissionDenied`. These preflight checks leave the backing
directory and every mounted child unchanged.

Error mapping is stable and structured:

| Condition | `FsError` |
| --- | --- |
| Rename endpoints select different mount entries | `CrossMount` |
| Child backend does not advertise the operation | `Unsupported` |
| Child backend denies access | `PermissionDenied` |
| Explicitly read-only mount | `ReadOnly` |
| No matching mount and no root fallback | `NotFound` |
| Removing a directory with a descendant mount | `DirectoryNotEmpty` |
| Renaming a mount ancestor | `PermissionDenied` |

Current `Fs` has no link operation. A future link method must apply the same
preflight rule: different mount entries return `CrossMount` before either
backend is called.

`MountFs.capabilities()` is an aggregate: operations available through any
mount are advertised, except that explicitly read-only mounts contribute no
write operations. Per-path admission is still enforced during delegation.

## Directory Snapshots

`read_dir` returns the owning backend's bounded snapshot plus synthetic
`Directory` entries for mounts whose parent is the opened directory. A successful
rename updates the saved paths of open directory handles in the moved subtree.
Backend entries retain their order; mount entries are appended in registration order.
If an underlying entry already has the same name, it is retained in place and
reported as a directory. The merged result is bounded by `max_entries`;
overflow returns `FsError.LimitExceeded` rather than truncating.

Mount points themselves are virtual. They are visible through `read_dir` and
can be opened or queried with `open_dir` and `metadata`, which route to the
child backend root.
