# Kova Registry Index Format

This directory defines `kova.registry.index/v1`, the immutable snapshot format
between a Kova sparse package registry and its clients. It is a dependency-free
Python 3.10+ reference implementation used by tools and acceptance tests; it
does not perform network access.

The format is deliberately stricter than the compiler's compact sparse-index
NDJSON. Every published version carries a complete source identity, an artifact
digest, dependency constraints, and yank state before it can enter a snapshot.

## Snapshot Shape

Canonical JSON is one object with sorted member names:

```json
{
  "digest": "sha256:...",
  "epoch": 42,
  "format": "kova.registry.index/v1",
  "packages": [
    {
      "dependencies": {
        "build": [],
        "dev": [],
        "normal": [
          {
            "features": ["std"],
            "name": "json_core",
            "requirement": "^1.2.0"
          }
        ]
      },
      "name": "http_client",
      "source": {
        "artifact_digest": "sha256:...",
        "kind": "tarball",
        "signature_key_id": "ed25519:release-2026",
        "url": "https://pkg.example/artifacts/http_client-1.4.3.tar.zst"
      },
      "version": "1.4.3",
      "yanked": false
    }
  ]
}
```

`source.kind` is `tarball` or `git`. Git sources also require a full lowercase
40- or 64-character `revision`; tarball sources must omit it. URLs are
credential-free HTTPS URLs without a query, fragment, or whitespace.
`artifact_digest` is always `sha256:` plus 64 lowercase hexadecimal digits.
`signature_key_id` is an opaque, stable signer identifier.

Dependency requirements accept strict SemVer values, comparison operators,
caret/tilde partials, wildcards, comma-separated intersections, and `||`
unions. A package cannot depend on itself, and dependency names are unique
inside each of `normal`, `dev`, and `build`.

`yanked` is required. A true value requires a non-empty `yanked_reason`; a false
value forbids one.

## Canonical Rules

- JSON members are sorted by Unicode code point and encoded compactly as UTF-8.
- Duplicate JSON keys, floating-point numbers, `NaN`, infinities, and lone
  surrogate code points are rejected.
- Packages sort by package name, then SemVer precedence (numeric prerelease
  identifiers compare numerically, then lexical identifiers, then build
  metadata as a deterministic tie-break).
- Dependency groups sort by name and requirement; feature names sort
  lexicographically.
- Duplicate `(name, version)` pairs and duplicate dependencies in one group are
  rejected. A yanked version remains addressable for lockfile resolution but
  cannot be selected for a new dependency.
- There is exactly one accepted integer epoch, and it must fit in a signed
  64-bit non-negative value.

The digest is:

```text
sha256:<hex SHA-256 of canonical_json({
  "epoch": ...,
  "format": "kova.registry.index/v1",
  "packages": [...]
})>
```

The digest member is excluded from its own preimage. The same digest is stored
in both JSON and NDJSON forms.

## NDJSON

Canonical NDJSON starts with a header line and then one canonical package record
per line:

```text
{"digest":"sha256:...","epoch":42,"format":"kova.registry.index/v1"}
{"dependencies":{"build":[],"dev":[],"normal":[]},"name":"http_client",...}
```

The header is not part of the digest preimage; it identifies the same body as
the JSON form. Blank lines are rejected. The two encodings parse to identical
`Snapshot` values and digests.

## Python API

Add the repository root to `sys.path`, then:

```python
from tools.registry.index_format import (
    Dependencies,
    Dependency,
    PackageRecord,
    Snapshot,
    Source,
    parse_ndjson,
    parse_snapshot,
    serialize_ndjson,
    serialize_snapshot,
)

source = Source(
    kind="tarball",
    url="https://pkg.example/artifacts/json_core-1.2.0.tar.zst",
    artifact_digest="sha256:" + "ab" * 32,
    signature_key_id="ed25519:release-2026",
)
package = PackageRecord(
    name="json_core",
    version="1.2.0",
    source=source,
    dependencies=Dependencies(),
)
snapshot = Snapshot(epoch=42, packages=(package,))

json_text = serialize_snapshot(snapshot)
ndjson_text = serialize_ndjson(snapshot)
assert parse_snapshot(json_text).digest == parse_ndjson(ndjson_text).digest
```

`parse_snapshot`, `parse_ndjson`, and `parse_auto` verify the declared digest
and return a normalized `Snapshot`. `validate_snapshot` validates an in-memory
value. Every failure derives from `IndexFormatError` and carries a stable
`.code` plus a JSON-style `.path`.

Downstream Kova code, including `*.kova` consumers that shell out to tooling,
should rely on the canonical bytes rather than preserving caller member order.

Documents that use the legacy `kovar.registry.index/v1` identifier are also
accepted. A parsed legacy document retains its wire identity and digest
preimage, so it verifies and re-serializes byte-for-byte, including through the
CLI. Newly constructed `PackageRecord` and `Snapshot` values default to
`kova.registry.index/v1`; `Snapshot.format` always reports that canonical
identity.

## CLI

```bash
python3 -B -m tools.registry.index_format validate snapshot.json
python3 -B -m tools.registry.index_format digest snapshot.ndjson
python3 -B -m tools.registry.index_format canonicalize snapshot.json --format ndjson
```

Use `-` as the input path to read stdin. The CLI exits `1` on malformed,
invalid, or digest-corrupt input and does not emit partial canonical output.

## Acceptance Gate

```bash
tests/dwu/014/run_tests.sh
```

The tests cover golden JSON and NDJSON snapshots, canonical round-trips under
different hash seeds, source identity and yank rules, and malformed-input
fixtures. The suite uses only the Python standard library and writes temporary
data outside the worktree.
