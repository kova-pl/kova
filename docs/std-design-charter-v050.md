# v0.5.0 standard library design charter

KOV-1569 freezes Option A for the single breaking cutover from v0.4.7 to
v0.5.0. Skip v0.4.8. This contract binds KOV-1562, KOV-1563, KOV-1564,
KOV-1565, KOV-1566 and KOV-1570. The audit describes B0 at `4cc440ad9`.
Target APIs below are migration requirements, not claims of B0 availability.

## Package boundary

[The manifest](../contracts/std_core_manifest.json) tracks the live tree.
Its schema-1 tier and target_repo describe older extraction plans. The B0
(`4cc440ad9`) baseline froze 60 package keys (`24` `TIER1_FREEZE`, `15`
`STD_EXPERIMENTAL`, `17` `MOVE_TO_X` — correcting the prior count-column
typo of `18` while listing `17` — and `4` `INTERNAL_ONLY`). The table below
aligns with the 67 live manifest keys after 7 post-B0 package additions.
Internal visibility always takes precedence.

| Tier | Count | Cutover imports |
| --- | ---: | --- |
| TIER1_FREEZE | 27 | std.bytes, std.cmp, std.collections, std.core, std.encoding, std.err, std.ffi, std.fmt, std.fs, std.hash, std.io, std.iter, std.json, std.math, std.mem, std.net, std.os, std.par, std.path, std.process, std.rand, std.regex, std.sync, std.task, std.text, std.time, std.url |
| STD_EXPERIMENTAL | 19 | std.alloc, std.bits, std.check, std.cli, std.compress, std.crypto, std.derive, std.dev, std.http, std.meta, std.obs, std.serde, std.signal, std.simd, std.testing, std.tls, std.unicode, std.uuid, std.validate |
| MOVE_TO_X | 17 | x.archive, x.cache, x.config, x.config_core, x.csv, x.decimal, x.diag, x.dotenv, x.fs, x.otel, x.resilience, x.schema, x.semver, x.tls, x.toml, x.validate, x.yaml |
| INTERNAL_ONLY | 4 | std.sys, std.contracts, std.internal, std.recipes |

- Core public contracts frozen at B0 stay compatible through 0.5.x. Isolate
  unstable items such as advanced memory managers and reactors with item-level
  `@experimental`. Package-level `@experimental` marks the second tier and
  surfaces W0113 on import while showing the opt-in and reason in discovery
  (see the post-B0 marker gap tracked for `KOV-1653` below).
- Ship all 17 extensions in this repository for offline use. The dotenv,
  TOML and YAML codecs share values and binding through `x.config_core`.
  `x.config.layers` composes these codecs. They must not import `x.config`
  or its submodules. This removes ADR-R08 SCC B. The current manifest records
  no package-level cycles.
- Move cache and resilience together and route progress incidents to std.obs.
- DELETE_OR_MERGE removes four old names from discovery and distribution.
  Drop std.wasm and std.web, merge std.config into x.config and move
  std.extract's BitpackReader into experimental std.bytes.bitpack.
- Reject external imports of internal packages with E0925. Exclude them
  from public suggestions. Keep the public annotation budget at 18/18
  with no new keywords.

### Post-B0 manifest alignment and KOV-1653 tier disputes

Six packages were added to `contracts/std_core_manifest.json` after the B0
(`4cc440ad9`) snapshot. Listing them in the table above records **live
manifest alignment only** (KOV-1853); it does **not** retroactively certify
0.5.x stability guarantees for unreviewed `TIER1_FREEZE` additions and does
**not** silently promote `STD_EXPERIMENTAL` packages. All tier and marker
disputes below remain open for `KOV-1653`:

| Post-B0 package | Manifest tier | `std/` `@experimental` marker | Status and `KOV-1653` disposition |
| --- | --- | --- | --- |
| std.cmp | TIER1_FREEZE | absent | Manifest-aligned only; post-B0 stability freeze unverified — ratify or demote in `KOV-1653`. |
| std.core | TIER1_FREEZE | absent | Manifest-aligned only; post-B0 slice/core stability freeze unverified — ratify or demote in `KOV-1653`. |
| std.par | TIER1_FREEZE | absent | Manifest-aligned only; scoped fork-join concurrency surface unverified — ratify or demote in `KOV-1653`. |
| std.bits | STD_EXPERIMENTAL | absent | Classified `STD_EXPERIMENTAL` in manifest, but `std/bits/bits.kova` omits `@experimental(...)` (no W0113) — add marker or formally review tier in `KOV-1653`. |
| std.derive | STD_EXPERIMENTAL | absent | Classified `STD_EXPERIMENTAL` in manifest, but `std/derive/*.kova` omit `@experimental(...)` (no W0113) — add marker or formally review tier in `KOV-1653`. |
| std.simd | STD_EXPERIMENTAL | absent | Classified `STD_EXPERIMENTAL` in manifest, but `std/simd/simd.kova` omits `@experimental(...)` (no W0113) — add marker or formally review tier in `KOV-1653`. |
| std.check | STD_EXPERIMENTAL | present | Added by RFC-0029 v2 (`KOV-1809`); `std/check/*.kova` carry package-level `@experimental(...)` markers. |

## Capacity and ownership

`new()` creates an empty owner infallibly with zero allocations. Default
growth uses the global heap. Use `*_in(mgr)` for an explicit manager whose
lifetime covers the owner. `with_capacity(cap)` starts empty with space
for at least cap elements. `try_with_capacity(cap)` returns a Result.

| Operation | Minimum usable capacity after success |
| --- | --- |
| `reserve(additional)`, `try_reserve(additional)` | checked len + additional |
| `reserve_total(capacity)`, `try_reserve_total(capacity)` | max(len, capacity) |

Count logical elements (bytes for Bytes, entries for maps), never raw buckets.
At length 3 with capacity 4, reserve(4) guarantees at least 7, reserve_total(4)
requires no growth. Neither changes length, order or values, nor shrinks.
Bounded storage checks the same postcondition without growing. Reject negative
inputs, overflow and bound violations before allocating. Fallible forms return
typed errors distinguishing invalid capacity, exceeded limits and allocation
failure. Preserve contents and ownership on error. Non-try capacity forms
fail fast on failure. Migrate old Vec total requests to the total verbs,
including observed calls. Rename reserve_additional to try_reserve.

For bounded or fallible insertion the canonical result is
`Result[void, CapacityRejected[T]]`. On success the container owns T.
On failure return the reason and the entire unconsumed T to the caller
for retry or destruction. Leave the collection logically unchanged.
For maps T includes key and value, for queues it includes priority. Retain
meaningful success payloads such as SlotKey and displaced entries. Indexed
errors must also return T on invalid index. An overwrite returns the evictee.

For preflight, call `try_reserve*` before moving an `@unique` argument.
After success, reserved insertion within that budget cannot allocate.
A one-step `try_push` that can fail after accepting ownership must also
return the rejected value. Never use bool or a bare error for that move.
Test full, overflow and allocator failure with a live owner, then retry or
drop the rejection and check exactly one destruction per value.

Use `mut self` for mutation and `Drop::drop(move self)` as the sole canonical
destructor. Retire .release, .dispose and named `destroy` methods. Drop remaining elements once and
free owned storage once. For non-Copy values, get/get_mut borrow, take and
swap_remove transfer ownership (the latter may reorder), and replace returns
the old owner. Never copy out implicitly. Contiguous storage exposes
`.as_slice()` and exclusive `.as_mut_slice()` without allocation or copy.
End borrows before structural mutation or destruction.

## B0 container audit and B1 migration

The reserve column records the B0 argument and return convention. All
growable rows adopt both capacity pairs and both constructors above.
Existing fallible delta calls become try_reserve. Fixed rows check bounds.
The last column lists the B0 receiver and any explicit cleanup action. Every
row converges on `Drop::drop(move self)`.

| Container | B0 reserve | B0 insertion and B1 ownership action | destroy / release |
| --- | --- | --- | --- |
| Vec | needed total, void | try_reserve is total bool. try_push and push_reserved return T on rejection, retain both guarantees. insert returns InsertRejected. | self / move self |
| Bytes | extra delta, Result | push_byte and append return BytesErr. Preserve OOM and borrowed append inputs, migrate fallible with_capacity to try_with_capacity. | self / absent |
| HashMap | additional delta, Result | insert returns Option[V]. Prefer insert_reserved rejection with MapEntryView and preserve UpsertReplaced on success. | self / move self |
| IndexMap | absent | insert returns Option[V], upsert returns replaced pair. Add ordered reservation and HashMap-style pair rejection. | self / self |
| Deque | additional delta, Result | push_front/back are void. Keep push_back_reserved and push_front_reserved returning T on rejection. | self / self |
| SlotMap | additional delta, Result | Count reusable slots first. Keep insert_reserved returning SlotKey or rejected T. | self / self |
| PriorityQueue | additional delta, Result | Reserve priorities, sequences and values together. Keep push_reserved returning rejected PriorityItem. | self / self |
| ArrayVec | absent | Fixed N. push and push_reserved return T on failure. Replace lossy try_push CapacityExceeded and insert InsertError with payload errors. | mut self / mut self |
| SmallVec | additional delta, Result | Spill past N. Keep push_reserved and try_push_observed rejection, convert insert InsertError to payload error like insert_reserved. | mut self / mut self |
| RingBuf | absent | Fixed after construction. Keep push rejection and explicit push_overwrite evictee. Replace bool try_push_front/back, guard asserting push_front/back. Move new(capacity) to with_capacity. | self / self |

## I/O and error boundaries

Use one absolute monotonic Deadline throughout an operation including partial
progress and retries. Report Timeout on expiry and Canceled on cancellation.
Keep both distinct from EOF, IoFailed and OutOfMemory.

- `Reader::read(mut self, dst: []mut u8)` returns a fallible byte count.
  Initialize only the reported prefix. Zero for a nonempty request means EOF.
- `Writer::write(mut self, src: []u8)` returns a fallible consumed count.
  Both operations borrow only for the call, allow short progress and never
  resize or retain the caller's buffer.
- `io.read_exact(reader, dst: []mut u8)` and `io.write_all(writer, src: []u8)`
  return a fallible void result. Advance over the remaining suffix, succeed
  immediately on empty input, fail on premature EOF or zero write progress,
  and propagate the original error without resetting the deadline.

Before KOV-1562 removes `*_owned_bytes`, TcpStream and TlsStream recv_bytes
must return OutOfMemory on allocation failure before reading any data.
Keep invalid limits as IoFailed. Destroy a newly allocated buffer on read
failure and transfer it to the caller on success.

## Discovery contract

Document each public operation's allocation bound and manager, copies versus
borrows or moves, ownership on each outcome, cleanup, suspension and worst
case or amortized complexity. Use existing checked annotations such as
`@no_alloc`, `@no_suspend` and `@complexity` where justified. Missing evidence
means unknown. Keep `kova query <symbol> --json` v2 cards usable with import,
signature, constructor, cleanup, example and source location. v3 must expose
the same facts plus structured stability, cost, effects, failure ownership,
migration replacements and complete recipes for reservation, rejection,
read_exact and write_all. Examples must use the current spelling and compile.

## Verification

Run `python3 -m unittest tests.tooling.test_std_design_charter` to compare
the tables against manifest membership, package markers and B0 signatures.
This is a static audit. As each B1 row migrates, replace its baseline check
with executable tests of the capacity example and rejection cases above.

With a worktree-local B0 compiler at build/kova and openssl on PATH, run
`python3 -m unittest tests.cli.test_stream_recv_oom`. The test generates
a short-lived localhost certificate and requires a completed TLS exchange.
Both streams must still deliver the original payload after arena exhaustion.
