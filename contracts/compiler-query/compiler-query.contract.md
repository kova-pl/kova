# Kovar compiler-query protocol v1

This document is normative for the compiler-query boundary shared by
`kovar daemon`, native stdio MCP (`kovar mcp`), and the browser playground.
The key words MUST, MUST NOT, SHOULD, and MAY are used as defined by RFC 2119.
The canonical machine-readable form is
[`schema/compiler-query.v1.schema.json`](schema/compiler-query.v1.schema.json);
the tool manifest is [`schema/mcp-tools.v1.json`](schema/mcp-tools.v1.json).

The protocol is transport-neutral. A daemon UDS frame, an MCP tool result, and
a browser worker message carry the same request and result envelopes. Typed HIR,
query graph nodes, pointers, and cancellation internals never cross this
boundary.

## 1. Versioning and envelopes

Every message identifies `"schema": "kovar.compiler-query.v1"` and carries
integer `schema_major` and `schema_minor` fields. Version 1.0 uses
`schema_major: 1` and `schema_minor: 0`.

- A major-version change is required for removing or renaming fields, changing
  field meaning, changing an operation's semantics, or making an optional field
  mandatory.
- A minor-version change may add optional result fields or optional request
  fields. A client MUST ignore unknown optional result fields from a newer
  compatible minor version. A server MUST reject a request whose minor version
  it does not implement with `E_UNSUPPORTED_VERSION`; it MUST NOT execute any
  part of that request.
- Patch releases do not change the wire schema.
- The seven operation names are fixed for major version 1. No aliases are
  recognized. Adding an operation requires a minor-version bump and an explicit
  capability advertisement.

The request envelope is:

```json
{
  "schema": "kovar.compiler-query.v1",
  "schema_major": 1,
  "schema_minor": 0,
  "kind": "request",
  "request_id": "req:open-1",
  "cancellation_token": "ct:00000000000000000000000000000001",
  "op": "open_snapshot",
  "payload": {}
}
```

The result envelope is:

```json
{
  "schema": "kovar.compiler-query.v1",
  "schema_major": 1,
  "schema_minor": 0,
  "kind": "result",
  "request_id": "req:open-1",
  "cancellation_token": "ct:00000000000000000000000000000001",
  "op": "open_snapshot",
  "status": "ok",
  "snapshot_id": "snp:...",
  "revision": 41,
  "published_revision": null,
  "payload": {},
  "error": null
}
```

`request_id` and `cancellation_token` are client-generated and are echoed
unchanged. A request ID plus its cancellation token identifies one attempt.
Reusing a request ID with a different token or different payload is
`E_DUPLICATE_REQUEST`. Retransmitting the identical canonical request MAY
return the cached result.

`status` is `ok` or `error`. An `ok` result has a non-null payload and a null
error. An `error` result has a null payload and a non-null error. Cancellation
is an error result with code `E_CANCELLED`.

An unknown operation is rejected with an `error` result that echoes the
unknown `op` string, uses code `E_UNKNOWN_OP`, and carries null `snapshot_id`,
`revision`, `published_revision`, and `payload`. This is the only result for
which `op` is not one of the seven fixed operation names. The server classifies
the operation after validating the common envelope shape but before validating
an operation-specific payload, so an unknown operation cannot be reported as
`E_INVALID_REQUEST` or echoed into an invalid result.

`snapshot_id` and `revision` in the result identify the immutable snapshot the
request was evaluated against, or are null when no snapshot was resolved.
`published_revision` is the workspace's current publication pointer for
`check` and `diagnostics`; it is null for operations that do not participate in
diagnostic publication.

### 1.1 Canonical JSON

Digests in this protocol are computed over canonical JSON:

- object keys are sorted by Unicode code point;
- there is no insignificant whitespace;
- strings are UTF-8 with literal non-ASCII characters, short escapes for
  backspace, tab, line feed, form feed, and carriage return, and lowercase hex
  for other control escapes;
- integers use base ten with no leading zero or plus sign;
- non-finite numbers and floating-point values are forbidden in hashed
  structures.

`sha256:<hex>` is lowercase SHA-256 over the canonical UTF-8 bytes.

## 2. Snapshots and revisions

A snapshot is immutable. It binds all query inputs:

- the workspace identity and base workspace revision;
- the complete source inventory, including unsaved overlays;
- the target triple and pointer width;
- the profile and feature set;
- resolved dependency fingerprints (and therefore upstream `.bmeta` identities).

The `snapshot` object contains:

| Field | Meaning |
| --- | --- |
| `snapshot_id` | Opaque, unique identity. Version 1 derives it from `input_digest`; clients MUST treat it as opaque. An ID is never reused for different snapshot inputs. |
| `workspace_id` | Stable workspace identity. |
| `workspace_revision` | Monotonically nondecreasing base revision supplied by the workspace host. |
| `overlay_revision` | Monotonically nondecreasing count of accepted overlay updates for this lineage. |
| `revision` | Monotonically increasing logical query revision. The first root starts at `workspace_revision`; each accepted overlay increments it by one. A new root opened after an existing head uses `max(workspace_revision, previous_head_revision + 1)`. |
| `parent_snapshot_id` | The parent snapshot, or null for an initial snapshot. |
| `target`, `options` | Canonical target and compiler options. `features` is sorted lexicographically. |
| `files` | Complete inventory of `{path, digest}` entries sorted by `path`. |
| `dependencies` | Resolved upstream package fingerprints as `{package, digest}` entries sorted by package. |
| `input_digest` | Content and configuration digest of the snapshot descriptor. |

Version 1 derives `input_digest` from canonical JSON containing exactly:
`workspace_id`, `workspace_revision`, `overlay_revision`, `revision`,
`parent_snapshot_id`, `target`, `options`, the sorted `files` inventory, and the
sorted `dependencies` inventory. `snapshot_id` is `"snp:"` followed by the
digest hex.

### 2.1 Workspace revision updates

`open_snapshot` may open a workspace at a newer revision. The new revision MUST
be greater than or equal to the last observed revision for that workspace.
Opening revision `r` while the workspace head is `h > r` is
`E_STALE_REVISION`; here "workspace head" means `workspace_revision`, not the
logical overlay revision. The server MUST NOT silently substitute its current
workspace revision. The workspace revision advances only when the snapshot is
successfully committed; a rejected open changes neither the workspace revision
nor the snapshot head.

### 2.2 Overlay updates and isolation

`update_overlay` is atomic and optimistic:

- the request names one `snapshot_id` and the exact `expected_revision`;
- the snapshot MUST still be the workspace head; updates to an older snapshot
  are rejected with `E_STALE_REVISION`;
- all mutations are validated before any is applied;
- a failed or cancelled update creates no snapshot and changes no head;
- the final inventory is checked against the 100000-file snapshot limit before
  the new snapshot is registered; an oversized result is `E_LIMIT_EXCEEDED`
  and no snapshot or head change is committed;
- an accepted update creates a new immutable snapshot whose parent is the old
  snapshot; the old snapshot remains readable until it is explicitly evicted.

The server retains at least the current head and the previous 32 revisions for
each workspace for at least five minutes. Eviction returns
`E_SNAPSHOT_NOT_FOUND`, never a different snapshot.

Every operation that names a snapshot also names its exact `revision`. A
mismatch is `E_STALE_REVISION` with details containing
`requested_revision`, `head_revision`, and `head_snapshot_id` when known.
Snapshot isolation is not best-effort: a stale query MUST NOT be upgraded to a
newer revision.

### 2.3 No stale-revision publication

Publication is atomic per workspace and revision. The published revision
pointer may only advance. A completed result for revision `r` may be returned
to the client that asked for `r`, but it MUST NOT replace a publication for a
revision greater than `r`. A cancelled or failed request publishes nothing.
Late diagnostics for an old revision remain pinned to that revision and cannot
contaminate the current diagnostic set.

## 3. Diagnostics

The diagnostic object has exactly these members:

| Field | Type | Requirement |
| --- | --- | --- |
| `severity` | enum | `error`, `warning`, `note`, or `help`. |
| `code` | string | Stable diagnostic or lint code. |
| `message` | string | Deterministic human-readable message. |
| `hint` | string, optional | Deterministic remediation hint. |
| `span` | span | Exact source span. |
| `revision` | integer | MUST equal the result envelope `revision`. |
| `fixes` | array | Ordered deterministic fixes; may be empty. |

A span has `file`, `start_byte`, `end_byte`, `start_line`, `start_column`,
`end_line`, and `end_column`:

- `file` is a normalized project-relative POSIX path with no `.` or `..`
  segment and no leading slash;
- byte offsets are zero-based and the end is exclusive;
- line and column are one-based; columns count UTF-8 bytes;
- zero-length spans are permitted for insertions;
- `start_byte <= end_byte` and both positions must map exactly to the named
  file.

A fix has `title`, `span`, and `replacement`. Its span is inside the same file.

Diagnostics are sorted by:

1. `span.file` in byte order;
2. `span.start_byte`;
3. `span.end_byte`;
4. severity rank (`error`, `warning`, `note`, `help`);
5. `code`;
6. `message`.

Fixes within one diagnostic are sorted by span start, span end, title, and
replacement. Symbols use the same span rules and are sorted by file, start
offset, name, and kind.

`check` publishes the complete diagnostic list atomically when
`publish: true`. `diagnostics` never compiles: it returns the already
published list for that exact snapshot or `E_DIAGNOSTICS_NOT_PUBLISHED`.
`is_current` reports whether that snapshot's revision is still the workspace
publication pointer; it does not re-label the diagnostics.

## 4. Cancellation

Every request carries a cancellation token. `cancel` names the target request
and repeats its token:

```json
{
  "target_request_id": "req:check-7",
  "target_cancellation_token": "ct:00000000000000000000000000000002",
  "mode": "cooperative"
}
```

`mode` is `cooperative` or `preemptive`. The two modes are implementation
strategies and MUST be externally indistinguishable:

- cooperative cancellation checks at deterministic query safe points and may
  allow shared work to finish when another live subscriber still needs it;
- preemptive cancellation may stop a worker immediately;
- neither mode may publish, cache, or return a partial result for the
  cancelled request.

The request lifecycle is `queued -> running -> publishing -> committed`.
Cancellation is linearized at the publication commit:

| Target state when cancel is processed | `cancel` state | Target terminal result |
| --- | --- | --- |
| `queued`, `running`, or pre-commit `publishing` | `cancelled` | `status: "error"`, code `E_CANCELLED` |
| already cancelled | `already_cancelled` | unchanged |
| `committed` / completed | `too_late` | original successful result |
| unknown or evicted request | `not_found` | none |
| target operation is not cancellable | `not_cancellable` | unchanged |

`E_CANCELLED` is the deterministic `Cancelled` error code. It always has
message `"request cancelled"` and `retryable: false`. A token mismatch is
`E_CANCEL_TOKEN_MISMATCH` and has no effect on the target. Repeated
cancellation is idempotent and returns the same terminal acknowledgement. The
cancel operation itself is not cancellable. Cancelling a `diagnostics` request
or a `cancel` request, including a cancel that targets its own request ID and
token, returns `not_cancellable` and leaves the target state unchanged.

Cancelling `open_snapshot` or `update_overlay` before commit creates no
snapshot and does not advance the workspace head. Cancelling `run_test`
terminates the attempt; an enqueue or partial test run is never reported as a
completed test.

## 5. The seven operations

The canonical payloads are defined in
[`schema/compiler-query.v1.schema.json`](schema/compiler-query.v1.schema.json).
The MCP tool names are exactly the operation names.

| Operation | Cancellable | Idempotent |
| --- | --- | --- |
| `open_snapshot` | yes | no |
| `update_overlay` | yes | no |
| `check` | yes | no |
| `diagnostics` | no | yes |
| `hover_or_symbols` | yes | yes |
| `run_test` | yes | no |
| `cancel` | no | yes |

### 5.1 `open_snapshot`

Creates an initial snapshot from a workspace revision, or from an explicit
`sources` inventory for the browser playground. `sources`, when present, is the
complete source set, not a patch. Each `text_sha256` MUST match the UTF-8 bytes.
`dependencies`, when present, is the resolved upstream fingerprint inventory;
otherwise the workspace host supplies it. Initial snapshots have
`overlay_revision: 0` and no parent.

### 5.2 `update_overlay`

Applies one or more write/delete mutations to the current head and returns the
new snapshot. Duplicate paths or deleting a missing path are invalid. The old
snapshot is unchanged. A stale `expected_revision` or non-head snapshot is
rejected without partial application.

### 5.3 `check`

Evaluates `full`, `syntax`, or `types` on the pinned snapshot. The result
contains the complete sorted diagnostics, a severity summary, whether this
result became the published revision, and a `semantic_digest`. `semantic_digest`
is SHA-256 over canonical JSON containing the domain marker
`"kovar.compiler-query.parity.v1"`, `target`, `options`, `summary`, and the
diagnostics with each diagnostic's `revision` removed. It is the one-shot/warm
parity anchor. `syntax` reports only syntax-phase diagnostics, `types` adds
name-resolution and type diagnostics, and `full` adds lint and migration
diagnostics. A mode request MUST NOT return or publish diagnostics from a later
phase; publishing stores exactly the diagnostics produced by the selected mode
for the pinned snapshot.

### 5.4 `diagnostics`

Reads published diagnostics for the exact snapshot. No analysis is triggered.
The result carries `is_current` and the same `semantic_digest` as the producing
`check`.

### 5.5 `hover_or_symbols`

One operation with two deterministic query forms:

- `hover` resolves the declaration or local at a one-based line/byte-column
  position; absent information is represented by null `contents` and `range`;
- `symbols` resolves a document (`scope: "document"`, with `file`) or workspace
  (`scope: "workspace"`, with null `file`) symbol list, optionally filtered by
  a case-sensitive substring in `text`, and truncated at `limit`.

Document symbols use only the pinned file; workspace symbols use only the
pinned snapshot. Results never mix revisions.

### 5.6 `run_test`

Runs one named test against the pinned snapshot with an explicit deterministic
seed and timeout. Tests are isolated from the workspace and from each other.
`attempts` is one; retries are caller-visible new requests. `duration_ms` is
measurement data and is excluded from semantic parity. A timed-out test is
`outcome: "timed_out"`; a cancellation is `E_CANCELLED`. Output truncation, if
any, is deterministic and reported by `stdout_truncated` / `stderr_truncated`.
The test ID's source file and test symbol MUST exist in the pinned snapshot;
otherwise the result is `E_TEST_NOT_FOUND`, even if a same-named test exists in
the fixture corpus or the workspace head.

### 5.7 `cancel`

Implements the state machine in section 4. It is idempotent and never throws
away an already committed result.

## 6. One-shot parity

A cold one-shot CLI invocation and a warm daemon/MCP query MUST expose the same
result envelope and the same diagnostic schema for the same semantic input.
The cold adapter may use revision 0 and a transient snapshot ID; those are
pinning metadata, not semantic content.

For `check` and `diagnostics`, parity requires:

1. identical canonical target and options;
2. identical diagnostic arrays after removing each diagnostic's `revision`;
3. identical severity summary;
4. identical `semantic_digest`;
5. each side's diagnostic `revision` equal to its own envelope revision.

An unsaved overlay is materialized into the cold one-shot input before
comparison. A warm overlay result and the materialized cold result therefore
compare equal even though their snapshot IDs and revisions differ.

## 7. Transport bindings

Daemon hello and MCP `initialize` MUST advertise the supported
`schema_major`, `schema_minor`, operation names, and implementation version
before accepting requests. A client that sees a different major version MUST
fall back to a one-shot path or report an incompatibility; it MUST NOT send a
best-effort envelope.

- **Daemon:** one request envelope per framed message; one result envelope per
  response. The daemon owns warm snapshots and the publication pointer.
- **MCP stdio:** the seven tool names map one-to-one to operations. Tool
  `arguments` are the request envelope and the tool result is the result
  envelope. Protocol-level failures stay inside the result envelope; stdout is
  reserved for JSON-RPC. MCP cancellation notifications use the same target
  request ID and token as the `cancel` operation.
- **Browser playground:** the worker accepts the same envelope over
  `postMessage`. Terminating the worker is equivalent to preemptive
  cancellation: no partial result is published and the snapshot store is
  unchanged.

## 8. Limits and failure behavior

Version 1 limits: 100000 files per snapshot, 4096 overlay mutations per update,
100000 diagnostics per result, 1000 symbols per query, 16 MiB each for test
stdout and stderr, and 600000 ms per test timeout. Exceeding a limit is
`E_LIMIT_EXCEEDED` with no partial application.

Error codes are:

`E_UNSUPPORTED_VERSION`, `E_UNKNOWN_OP`, `E_INVALID_REQUEST`,
`E_DUPLICATE_REQUEST`, `E_SNAPSHOT_NOT_FOUND`, `E_STALE_REVISION`,
`E_DIAGNOSTICS_NOT_PUBLISHED`, `E_CANCELLED`, `E_CANCEL_TOKEN_MISMATCH`,
`E_TEST_NOT_FOUND`, `E_TEST_TIMEOUT`, `E_LIMIT_EXCEEDED`, and `E_INTERNAL`.

`E_DIAGNOSTICS_NOT_PUBLISHED` is retryable after publication.
`E_STALE_REVISION` is not retryable as-is; the caller must open or select a
fresh snapshot. `E_CANCELLED` is never retryable as-is.

## 9. Conformance

`verify.py` validates:

- schema and tool-catalog structure for exactly the seven operations;
- every scenario request and result envelope;
- snapshot isolation, positive revision monotonicity, stale rejection, and
  no stale publication, including rejected-open and oversize-overlay atomicity;
- mode-aware check results and publication, including syntax-only checks that
  must not publish name-resolution diagnostics;
- cooperative and preemptive cancellation transitions, token binding, and
  idempotence, including `not_cancellable` targets;
- `run_test` resolution against the pinned source inventory;
- schema-valid `E_UNKNOWN_OP` results for unknown operation names;
- cold one-shot versus warm overlay parity, including fix ordering.

Run:

```sh
python3 contracts/compiler-query/verify.py
```

The verifier is deterministic, uses only the Python standard library, and
does not write outside a temporary directory.
