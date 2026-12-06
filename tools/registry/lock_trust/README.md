# Kova Registry Lock, Trust, and Offline Replay

This directory defines two deterministic formats and the tooling around them:

- `kova.registry.lock/v1` records one resolved package graph with immutable
  source identities, artifact SHA-256 digests, Ed25519 signatures, and exact
  transitive dependency edges.
- `kova.registry.trust/v1` is a canonical key ring with active, revoked, and
  expired signer states.

The implementation is dependency-free Python 3.10+ and performs no network
access. It consumes `tools.registry.index_format` snapshots and solver
resolutions, and uses only the Python standard library for Ed25519.

## Lockfile shape

Canonical lockfiles are one-line JSON with Unicode member names sorted by code
point and one trailing newline:

```json
{
  "digest": "sha256:...",
  "format": "kova.registry.lock/v1",
  "index_digest": "sha256:...",
  "packages": [
    {
      "dependencies": [
        {"name": "json_core", "version": "1.2.0"}
      ],
      "name": "http_client",
      "signature": {
        "algorithm": "ed25519",
        "key_id": "ed25519:release-2026",
        "value": "base64url-64-byte-signature"
      },
      "source": {
        "artifact_digest": "sha256:...",
        "kind": "tarball",
        "signature_key_id": "ed25519:release-2026",
        "url": "https://pkg.kova.dev/artifacts/http_client-1.4.3.tar.zst"
      },
      "version": "1.4.3"
    }
  ]
}
```

`index_digest` is optional. Replay uses it, when present, to check that a
supplied snapshot is consistent with the lock. Packages sort by name and SemVer
precedence, and edges sort by package name. Package names are unique. Edges must
name a package present in the lock, cannot be self-referential, cannot be
duplicated, and must form an acyclic graph.

The lock digest is:

```text
sha256:<hex SHA-256 of canonical_json({
  "format": "kova.registry.lock/v1",
  "index_digest": "...",          // omitted when absent
  "packages": [...]
})>
```

The `digest` member is excluded from its own preimage. Signature metadata is
inside the package objects, so the lock digest also commits to every
signature.

## Signed identity

Signed lockfiles contain at least one package, and every locked package has
one signature. The signature is over the canonical
JSON payload below, excluding the signature itself:

```json
{
  "dependencies": [{"name": "json_core", "version": "1.2.0"}],
  "format": "kova.registry.lock.package/v1",
  "name": "http_client",
  "source": {
    "artifact_digest": "sha256:...",
    "kind": "tarball",
    "signature_key_id": "ed25519:release-2026",
    "url": "https://pkg.kova.dev/artifacts/http_client-1.4.3.tar.zst"
  },
  "version": "1.4.3"
}
```

The signature key ID must equal `source.signature_key_id`. Verification fails
closed for unknown keys, revoked keys, expired keys, algorithm mismatches, and
signature or digest mismatches.

For index snapshots, `verify_index` accepts either one signature over the
canonical snapshot body or a mapping of package signatures. A package
signature is over:

```json
{
  "format": "kova.registry.index.package/v1",
  "package": { "...": "canonical index package record" }
}
```

`SigningKey.sign()` and `verify_signature()` accept a `LockedPackage`,
`PackageRecord`, `Snapshot`, or `Lockfile` directly and route it through the
matching canonical payload function. They also accept raw bytes, text, or
JSON-compatible mappings.

Signature and public-key values accept lowercase/uppercase hex or unpadded
URL-safe base64. Serialized lockfiles always normalize them to unpadded
URL-safe base64.

## Trust store

```json
{"format":"kova.registry.trust/v1","keys":[{"algorithm":"ed25519","comment":"release signing key","expires_at":"2027-01-01T00:00:00Z","key_id":"ed25519:release-2026","public_key":"base64url-32-byte-key","status":"active"}]}
```

Only `format` and `keys` are stored in canonical trust-store files. Key members
are `algorithm`, `key_id`, `public_key`, `status`, and optionally `expires_at`
and `comment`. A trust-store digest is available as `TrustStore.digest` and is
accepted as an optional input member for corruption detection.

New lockfiles, trust stores, and package signing payloads use `kova.*`.
Readers also accept `kovar.registry.lock/v1` and `kovar.registry.trust/v1`.
Serializing a parsed legacy document preserves its format and digest. Legacy
package signatures are checked against the corresponding legacy payload bytes.

Key status is evaluated as follows:

- `revoked` always fails.
- `expired` always fails.
- `active` with an `expires_at` at or before the evaluation time fails as
  expired.
- Otherwise the key is active.

`--at` and the Python `now=` argument accept RFC 3339 timestamps. All times are
normalized to UTC.

## Content-addressed cache

`ContentAddressedCache(root)` stores committed artifacts at:

```text
<root>/sha256/<64 lowercase hex characters>
```

Downloads and imports write to `<root>/.staging/.fetch-*.part` first. A commit
flushes and re-hashes the staging file itself, checks that it still matches the
writer's stream, and atomically renames it with `os.replace`. The committed
object is verified again and rolled back if publication changed it. Writers
hold an exclusive lock on a persistent `sha256/<hex>.lock` file through
publication, verification, and rollback. A mismatch,
exception, or interrupted fetch removes only the staging file and cannot expose
partial bytes at the committed content address. Committed objects are verified
again on every read and replay.

`CacheMissingError.code == "cache_missing"` and
`CacheCorruptError.code == "cache_corrupt"` distinguish absent and tampered
artifacts.

## Python API

Add the repository root to `sys.path`, then:

```python
from pathlib import Path

from tools.registry.index_format import parse_snapshot
from tools.registry.lock_trust import (
    ContentAddressedCache,
    SigningKey,
    TrustStore,
    lock_snapshot,
    parse_lockfile,
    replay_lockfile,
    serialize_lockfile,
    verify_lockfile,
)

snapshot = parse_snapshot(open("index.json", "rb").read())
signer = SigningKey.from_seed(seed_bytes, key_id="ed25519:release-2026")
lock = lock_snapshot(snapshot, {"http_client": "^1.4"}, signer=signer)
lock_bytes = serialize_lockfile(lock).encode("utf-8")

parsed = parse_lockfile(lock_bytes, require_canonical=True)
trust = TrustStore((signer.trusted_key(),))
report = verify_lockfile(parsed, trust)

cache = ContentAddressedCache("cache")
for package in parsed.packages:
    artifact = Path("artifacts") / f"{package.name}-{package.version}"
    cache.store_file(artifact, package.artifact_digest)
replayed = replay_lockfile(parsed, trust, cache, output_dir="vendor")
```

The main entry points are:

- `lockfile_from_resolution`, `build_lockfile`, `create_lockfile`, and
  `lock_snapshot`
- `parse_lockfile`, `serialize_lockfile`, `canonicalize_lockfile`,
  `validate_lockfile`
- `TrustStore`, `SigningKey`, `verify_signature`, `verify_lockfile`,
  `verify_index`
- `ContentAddressedCache`, `AtomicCacheWriter`, `CacheEntry`
- `replay_lockfile`, `offline_replay`, `replay`

`lockfile_from_resolution` accepts a solver `Resolution`, a
`package -> version` mapping, or an iterable of selections/records. It checks
that every selected version is published, every locked edge resolves, and every
selected version satisfies the index requirement.

`verify_lock_against_snapshot` also checks completeness: every dependency in
the selected groups (normally `normal`) must have a locked edge, and every edge
must satisfy at least one matching index requirement. Use the
`dependency_groups=` argument when a lock intentionally includes `dev` or
`build` edges.

## CLI

```bash
python3 -B -m tools.registry.lock_trust lock index.json \
  --require 'http_client=^1.4' \
  --signing-key release.seed --key-id ed25519:release-2026 \
  -o kova.lock

python3 -B -m tools.registry.lock_trust verify kova.lock \
  --trust trust.json --index index.json \
  --expected-lock-digest "$TRUSTED_LOCK_DIGEST" --cache .cache

python3 -B -m tools.registry.lock_trust replay kova.lock \
  --trust trust.json --cache .cache --output-dir vendor

python3 -B -m tools.registry.lock_trust trust trust.json \
  --require-active ed25519:release-2026
```

`lock` writes the canonical lockfile itself. `verify`, `replay`, and `trust`
emit canonical JSON by default; `--format text` provides a compact human view.
`-` reads stdin for input paths and writes stdout for output.

`verify --index` requires a lock with a recorded `index_digest` and a matching
`--expected-lock-digest` from an independently trusted source. The package
signatures cover package identity and resolved edges. The trusted lock digest
also covers the recorded index digest, which `verify` compares with the supplied
snapshot before reporting `index_verified`.

Exit status is deterministic:

- `0`: command completed and every requested check passed.
- `1`: validation, trust, signature, cache, or I/O failure.
- `2`: command-line usage error from `argparse`.

Handled failures print a stable `tool: code: message` line to stderr and do not
write partial stdout.

## Acceptance gate

```bash
tests/dwu/076/run_tests.sh
```

The suite covers canonical lock round-trips, digest tampering, duplicate and
non-canonical entries, RFC 8032 Ed25519 vectors, active/revoked/expired key
decisions, signature and source mismatches, index and solver integration,
interrupted cache fetches, corrupted/missing artifacts, offline replay,
materialization, and CLI exit behavior.
