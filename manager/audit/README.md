# Kovar workspace audit

Run the offline auditor from the repository root with Python 3.10 or later.

```sh
python3 -B -m manager.audit kovar.lock \
  --manifests manifests.json --policy policy.json \
  --host-grant host.json --boundary wasi \
  --trust trust.json --at 2026-01-01T00:00:00Z \
  --advisories advisories.json \
  --index index.ndjson --index-digest "$PINNED_INDEX_DIGEST" \
  --cache .kovar/cache
```

The command emits JSON by default. Use `--format text` for a readable report with the same findings and exit status. Exit status 0 means no finding reached the policy threshold. Status 1 means a finding reached or exceeded it. Status 2 means the input or invocation is invalid or an I/O operation failed. Input errors go to stderr without a report on stdout.

## Lock and manifests

Supply a registry v1 lockfile produced from a solver resolution. The auditor validates its canonical digest and traverses its exact name/version edges. For a lockfile without root metadata, packages with no incoming edges are the roots. A finding on a shared dependency appears once per full path, including the root and the affected version. Missing signatures and failed signature verification are findings. Invalid lock digests, invalid signature encodings, unresolved edges, duplicate identities and cycles are input errors. [Registry lock format](../../tools/registry/lock_trust/README.md)

To audit a resolution with coexisting versions, use `kovar.manager.audit.lock-graph/v1` with `format`, `packages`, `digest` and optional `roots`. Each package uses the registry lockfile package shape and signed payload. Package identity is the exact `name@version` pair. The optional `roots` array lists unique package IDs and must reach every node. A listed root may also be reachable from another root. Omitting the array derives roots from the edges. Compute the SHA-256 digest over the upstream canonical JSON encoding of the graph body with `digest` omitted. Sort packages by `(name, version)` lexically, normalize each package using its registry lock representation, and sort `roots` by package ID if present.

The manifest bundle associates an exact locked identity with its authority manifest and SPDX license. The `manifest` value may be a JSON authority record or a string containing a raw Keel manifest literal. A missing or null `license`, a blank string, `NONE`, and `NOASSERTION` all produce a missing-license finding. A missing manifest produces an integrity finding. [Authority manifest contract](../../contracts/authority/README.md)

```json
{
  "format": "kovar.manager.audit.manifests/v1",
  "packages": {
    "codec@1.2.0": {
      "license": "MIT",
      "manifest": {
        "schema": "kovar.mod/v1",
        "name": "codec",
        "version": "1.2.0",
        "capabilities": [".fs"],
        "requires": {"fs": [{"actions": ["read"], "paths": ["/workspace/media/**"]}]},
        "deps": {}
      }
    }
  }
}
```

## Policy and lock diffs

```json
{
  "format": "kovar.manager.audit.policy/v1",
  "fail_on": "high",
  "grant_ceiling": {"fs": [{"actions": ["read"], "paths": ["/workspace/**"]}]},
  "licenses": {
    "allow": ["MIT", "Apache-2.0"],
    "deny": ["BUSL-1.1"],
    "copyleft": ["GPL-3.0-only"],
    "exceptions": [{"package_id": "codec@1.2.0", "expression": "MIT OR GPL-3.0-only"}]
  }
}
```

`allow` is required. `deny`, `copyleft`, and `exceptions` default to empty arrays. Rules classify individual SPDX license terms, including qualified terms with a `+` suffix or a `WITH` exception. An unlisted term is disallowed, with an unclassified custom license reference reported as ambiguous. A qualified term inherits a base restriction unless the policy explicitly classifies the full term. All `AND` terms are checked. `OR` choices with different policy outcomes also produce an ambiguity finding. Workspace exceptions cover one exact package version and parsed expression. SPDX license identifiers are compared case-insensitively and operator precedence follows the specification. [SPDX 2.3 license expressions](https://spdx.github.io/spdx-spec/v2.3/SPDX-license-expressions/)

`grant_ceiling` uses the authority contract's scoped allow map. The auditor checks each package's direct requirements against that map and runs the compiler's host authorization check for the selected boundary. It also checks declared transitive domains against the actual lock edges. Supply `--previous-lock` and `--previous-manifests` together to detect newly required authority. The auditor pairs roots by exact `name@version` first. It pairs remaining roots by name when exactly one root with that name remains in each lock. Each package's requirements are checked against the scoped requirements of packages with the same name reachable from its paired baseline root. An unmatched root has an empty authority baseline. The baseline requires a manifest for every locked package.

## Pinned supply-chain evidence

Use trusted local copies of the manifest bundle, policy, host grant, trust store and advisory feed. The trust input uses the registry trust format and requires an explicit evaluation timestamp. Optionally verify it against an independent `--trust-digest` pin. The auditor checks each locked package signature independently. [Registry trust format](../../tools/registry/lock_trust/README.md#trust-store)

```json
{
  "format": "kovar.manager.audit.advisories/v1",
  "advisories": [
    {
      "id": "EXAMPLE-2026-01",
      "package": "codec",
      "range": ">=1.1,<2",
      "kind": "vulnerability",
      "message": "Affects the codec 1.x release line starting at 1.1."
    }
  ]
}
```

Advisory IDs must be unique. The supported kinds are `vulnerability`, `deprecation`, `revocation`, and `yank`. Use an exact range such as `=1.2.0` to pin a revocation to a release. The optional `--advisories-digest` pin uses the SHA-256 digest of the canonical feed with normalized solver ranges and entries sorted by ID. The report records both the trust and advisory digests. [Solver range syntax](../../tools/registry/solver/README.md)

The optional registry snapshot requires an independent `--index-digest` pin. It may be newer than the lock's recorded index so the audit can detect subsequent yanks. The auditor checks source identity and expected artifact digests against this snapshot and checks its normal dependency requirements against the exact locked edges. The report records the digest of the supplied snapshot when this check runs. Local artifact bytes are checked through the registry content-addressed cache. An absent cache or artifact yields an unverified-artifact finding.

## Reports and gate

Severity sorts from critical to high, medium and low. Within a severity, findings sort by category, package ID and the entire dependency path, with deterministic tie-breaking on code and finding content. Shuffling lock packages, dependency edges or JSON members produces byte-identical JSON. Corrupt digests, invalid signatures and revocations are critical. Policy violations, authority escalations, known vulnerabilities and yanks are high. Missing or ambiguous license declarations, deprecations and versions duplicated across independent roots are medium.

```sh
bash tests/v3/167/run_tests.sh
git diff --check
```
