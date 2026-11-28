# Deterministic Simulated Filesystem

`std.fs.sim` is an in-memory `Fs` backend for deterministic tests of
filesystem capability code and crash-consistency protocols. It performs no
host I/O. The checked-in source is `.keel`; the intended Kovar extension is
`.kova`.

## Construction

```kova
import std.fs.capability.{Fs, OpenOptions}
import std.fs.sim.{SimFs}
import std.path.components.{PathView}

let fs = try SimFs.create(42)
let file = try fs.open(
    PathView.posix("state/log.bin"),
    OpenOptions.create_new(),
)
```

`SimFs.create(seed)` starts with a writable capability rooted at `.` and an
empty directory. `create_with_caps` selects a different `FsCapabilities`
value. Every backend has an allocation-backed issuer ID independent of its
seed; handles contain the issuer in their upper bits and a backend-local slot
in their lower 16 bits. A handle from one backend is rejected by another with
`FsError.InvalidHandle`, even when both seeds and slot numbers match.
`crash_and_replay` allocates a fresh issuer for every recovered backend. Use
`create_with_issuer(seed, caps, issuer)` only when a test needs an explicit
handle namespace.

The PRNG is SplitMix64 seeded from `create`'s seed. `next_random_u64` exposes
the reproducible sequence. Filesystem operations themselves do not consume
randomness, so the same seed and operation sequence always produce the same
namespace state, sector journal, and operation log.

## Capability Behavior

The backend implements the full `Fs` trait:

- file open with read, write, create, exclusive, truncate, and append options
- positional `read_at` and `write_at`
- file and directory sync
- create, remove, rename, metadata, and bounded `read_dir`
- idempotent close with issuer and closed-state validation

Paths are POSIX, backend-relative paths. Empty paths, absolute paths, parent
components, embedded NUL bytes, and Windows path syntax are rejected. `.` and
repeated separators are normalized; `..` is always an escape, even when it
would lexically return inside the root.

Directory snapshots are sorted by name and reject a directory larger than the
requested `max_entries` bound with `FsError.LimitExceeded`. `ReadDir` is the
capability's `@unique` snapshot type and cannot be copied. `File` and `Dir`
remain the opaque token types defined by `std.fs.capability`; their tokens are
never paths and the backend enforces issuer ownership and close invalidation.
Removing a directory detaches an already-open handle; later snapshot or sync
operations through that handle fail with `FsError.InvalidHandle` instead of
resolving the replacement at the same path.

Append is accepted as an open option for capability compatibility. As required
by the `Fs` contract, `write_at` is always positional and never inherits an
append cursor.

## Durable and Live State

Every node has a live namespace/data view and a step-versioned durable image.
Normal reads and writes observe the live view immediately. Durability changes
only through:

- `sync_file`: commits pending data and length changes for that inode
- `sync_dir`: commits namespace metadata in the directory subtree
- `flush`: commits all pending namespace and data changes

Creating or removing a name is a metadata update. A newly created file can be
written and `sync_file`d while its directory entry is still non-durable. A
crash then loses the name even though the inode data was written.

Data updates are journaled at 4096-byte sector granularity. Each pending
transaction stores the full post-image of every touched sector and the logical
length after the write. The complete journal is retained so a replay at an
older step can still see transactions that a later `sync_file` or `flush`
committed. The per-node durable data step determines which transactions are
already represented in the selected image.

Metadata commits are applied in operation order. A recovered node is restored
only when its durable parent chain exists, so an entry whose ancestor was never
made durable cannot attach itself to a newly recreated directory.

Cross-directory renames are atomic namespace updates. A source-directory sync
records readiness but keeps the old binding; the rename is published only
after both source and destination directory scopes have been synced, or after
`flush`. A rename within one directory commits with that directory's sync.

## Crash Replay

```kova
let recovered = try fs.crash_and_replay(
    seed,
    crash_step,
    partial_4k_mask,
)
```

`crash_step` is inclusive. The recovered backend selects the newest durable
image at or before `crash_step` and replays writes that were not committed for
their inode in that image:

- pending transactions older than the newest eligible transaction replay fully,
  in journal order
- the newest pending transaction at or before `crash_step` follows
  `partial_4k_mask`, even when later non-writing operations also precede the
  crash
- later transactions, later durable images, and all non-durable metadata are
  dropped
- data committed by `sync_file` or `flush`, and metadata committed by
  `sync_dir` or `flush`, is already durable
- replay never exposes a commit whose step is later than `crash_step`

Bit `N` of `partial_4k_mask` controls the `N`th 4 KB sector of that newest
transaction. Mask `0` drops it, and `ALL_4K_SECTORS` replays all of it. With at
most 64 sectors per transaction, each sector can be selected independently;
larger transactions replay sectors beyond 63 only when the full mask is
supplied. Replayed sectors are applied in ascending sector order.
For a truncate transaction, bit `0` controls whether the truncate is replayed.

The returned backend has a new issuer ID, no open handles, no pending journal,
and a fresh seed value. Its log contains records through `crash_step` plus one
`CrashReplay` record. Original capabilities can still be inspected because
`crash_and_replay` does not mutate the source backend.

## Fault Injection

`schedule_fault(operation, at_step, kind)` installs a one-shot failure for an
exact global operation step. The three fault kinds are:

- `SimFault.Io`: returns `FsError.Io`
- `SimFault.NoSpace`: returns `FsError.LimitExceeded`, since the capability
  contract has no separate no-space error
- `SimFault.Crash`: returns `FsError.Io` and marks the backend crashed

After a crash fault the backend reports `has_crashed() == true` and later
operations return `FsError.Closed`. Recovered backends start with no scheduled
faults. `clear_faults` removes all rules before they fire.

## Operation Log

Every capability call records `step`, `SimOp`, path text, and a numeric
outcome. `operation_count`, `operation_at`, and `log_hash` expose the log.
`log_hash` is an FNV-1a transcript over step, operation, outcome, and path, so
two identical seeded runs can be compared without allocating a text transcript.
Fault records contain the requested error outcome.

## Limits

- Symlinks and mounts are not represented; there is no way to create them
  through `Fs`.
- The simulator is single-threaded and not a concurrency model.
- Crash replay models power loss and torn sector visibility, not media
  corruption or arbitrary bit flips.
- A directory sync commits entries whose parent binding is already durable.
  Callers must sync both parents of a cross-directory rename before relying on
  the new name.

See `tests/dwu/069/` for CRUD, confinement, issuer isolation, sector-boundary,
fault, historical replay, orphan reachability, stale-handle, durability, and
atomic-rename coverage.
