# Public API trust paths (RFC 0055)

Run from the repository with a built compiler.

```sh
python3 scripts/trust_manifest.py --kova build/kova
python3 scripts/trust_manifest.py --kova build/kova --json
python3 scripts/trust_manifest.py --kova build/kova --api std.io.ArenaDmaBuffer.new
```

The optional exporter covers the native constructors for an arena DMA buffer
and a scheduler semaphore. It runs outside compilation. The v1 JSON document
contains one entry per selected API. Each path starts at its public symbol.
Look up each `via` identity in `symbols` for its inspect declaration and
signature. Path lines locate the manager expression or FFI call. Native
locations point to source definitions, without asserting which binary was
linked. Release paths describe subsequent cleanup, separate from construction.

The path selection and manual obligations come from source review. The tool
checks declarations with `kova inspect ai-context --doc-tags --format=json`
and checks source fragments for drift. Those checks cannot establish complete
call coverage or correct behavior. A missing or ambiguous reviewed declaration
fails export. External behavior lacks verified summaries, so each such edge
has an unknown item and the API remains incomplete. The export makes no
claim about other APIs, target-specific implementations or proof of safety.

## Offline upgrades (KOV-1918, RFC 0055 / 0044 / 0007)

Run `python3 -B scripts/dep_upgrade_report.py old.json new.json` for a read-only
JSON comparison. Each input contains a v1 `kova.lock` object under `lock` and
a `reviews` map keyed by locked package name. See the executable examples in
[the live replay](../tests/cli/test_dep_upgrade_report.py) and
[the snapshot tests](../tests/tooling/test_dep_upgrade_report.py).

- Optional top-level `"resolutions": {"lib_a": {"sh_a": "shared"}}` maps
  importer and dependency alias to the locked defining package. Use defining
  names in package paths. Unmapped edges without an exact name and version
  match appear in `unresolved_edges`. Versions alone never resolve aliases.
- Each reviewed API has a direct-to-defining `package_path`, an optional `callers`
  prefix excluding the entry, and the export's `api`, `paths`, `manual`
  and `unknown` fields. Prepend the local entry to imported SDK paths.
  Without a caller prefix, the API retains its defining package and reports
  an unknown call path. Package-level native claims come from the lock and have unknown paths.
  Explicit call paths rank ahead of package-only evidence. Attribute edits
  appear in `trust_delta.changed`. Missing counterpart reviews appear in
  `missing_reviews` and incomplete API comparisons in `trust_delta.unknown`.
  The shortest reviewed package path wins, then the shortest call path,
  with lexical tie breaking.
  `first_by_kind` keeps simultaneous boundaries visible. Missing reviews
  limit coverage. An empty delta makes no assertion about unreviewed code.
- `surface` is a KOV-1909 snapshot with package-qualified declarations.
  Read the declaration key and changes alongside the defining package and
  both versions. `targets` lists declared SDK target names. A listed target
  does not imply that a native artifact ran on this host.
- Record `offline_cache_hit` independently of `frozen_provenance`. Supply the
  exact replayed lock entry as `pin` with the offline verification outcome.
  The report consumes that evidence and does not authenticate the producer.
  A path dependency or an unmatched Git pin has unknown frozen provenance.
  Only explicit boolean evidence establishes `update_authorized`.
  Set `capabilities_declared` to true only for an explicit declaration.
  The lock writer also emits an empty array for omitted capabilities.
  The report never fetches, grants updates or writes a lock.
