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

### Locked replay and R22 checker handoff (KOV-2032)

Set `KOVA_BIN` to the built CLI. Run from the repository root with a fresh
output directory. Keep that directory in place because the Git URLs are absolute.

```sh
out=$(mktemp -d)/r22
python3 -B tests/cli/locked_replay_kov2032.py --output "$out"
```

Read `$out/outcomes.json` (`kova.locked-replay.v1`). Each `cases[]` entry names
a directory. Its `app/` is the pre-update replay fixture, including `kova.lock`.
`after/` preserves the update attempt. Run `kova fetch --offline` in `app/`
before `kova check main.kova`. Stop on rejection. Standalone checking can see
stale cached symbols. The runner only uses file Git origins and needs no registry.

| case | offline | explicit update |
| --- | --- | --- |
| missing_transitive | missing cached identity via forward | restores the pinned package |
| source_swap | rejects a different URL at equal name, version, revision and digest | changes URL only |
| capability | rejects changed revision | E0983, then E0985 until the root requests net and grants the exact path |
| legacy | reads the literal v1 lock unchanged | rewrites canonical JSON |
| corrupt | digest mismatch | cache collision, preserves lock |
| withdrawal | cached pin still resolves after origin removal | origin unavailable, preserves lock |

Before updating the legacy fixture, the runner writes
`legacy/migration-preview.json`. Its `diff` contains unified diff lines from the
literal lock to the canonical seed JSON. The case repeats this preview under
`migration_preview` and checks the updated bytes against the seed.

For KOV-2122, match `checker.pin` against the entire dependency lock entry.
Resolve `checker.entry` relative to that package only after successful validation.
A source swap invalidates the old match. A missing checkout provides no checker.
Withdrawal models loss of the Git origin. Native revocation policy remains
unimplemented. Neither a cache hit nor successful resolution grants permission
to run an analyzer. The Python payload is a receipt probe for these fixtures.
Only a separate positive control runs it explicitly.

A case passes when the observed exits, diagnostics and side effects match the
table. Unexpected outcomes produce `status: fail` and a nonzero runner exit.
Inspect `steps` for per-command evidence. Unsupported fetch/build flags are
recorded as `unimplemented` under `source_swap` and require new expectations
when implemented. Each case independently runs `kova build main.kova -o consumer.exe`
and requires the same dependency rejection as offline fetch or a native
artifact on success. Git Trace2 must see the seed and explicit update and remain
silent during replay. Each case reports `network_isolation: verified` only when
a loopback connection succeeds outside macOS `sandbox-exec` and is denied
under the same profile used for the CLI. A failed control fails the case.
Without a sandbox, `network_isolation: unimplemented` means only Git transport
is monitored, even when the case passes. Cache presence, verified provenance and update authorization
remain separate in the KOV-1918 report.

### Third-party rule grants (KOV-2122)

Run `kova fetch --offline` with an existing lock, then
`kova check main.kova --format=json`. A dependency checker in the imported
package graph starts as `NOT_CHECKED`. Review its rule ID and the full
`ki_…` instance in the status reason. Passive annotations and the legacy
`[checks].enable` list cannot grant a dependency permission to run.

Add one single-line inline table per rule to the consumer's `kova.toml`
beside `mod.kova`. Replace the placeholders with the reviewed instance and
lock hash. Copy `package`, `version`, `source` and `digest` from the lock
entry's `name`, `vers`, `url` and `hash`. Include `revision` for a Git
`rev` and `subdir` whenever the lock entry specifies a subdirectory.

```toml
[checks.rules]
"vendor.audit" = { package = "rules", instance = "ki_<instance-hash>.rules", version = "1.0.0", source = "path:rules", digest = "<lock-hash>", facts = "v1", scope = "project", budget = 5000, policy = "required" }
```

Only project scope and v1 facts are supported. A checker may declare
`fact_version: "v1"` (alias `facts`) and `rule_version: "v1"` on
`@comptime_check`. Both default to v1. Duplicate or incompatible versions
prevent execution. The budget is 1–200000
steps. The rule declaration and environment can lower that ceiling.
`disabled` skips the rule. `advisory` warns on findings or an unavailable
matching rule. `required` fails acceptance on rule errors or a missing
match. Dependency integrity errors, sandbox violations and fuel exhaustion
remain hard failures. A changed instance needs a new review even if the
package name and version are unchanged.

The grant selects an existing checker body in the checked graph. It never
fetches a package or launches an external script. Ordinary `build` skips
the sidecar. Run `python3 -B tests/cli/test_locked_rules_kov2122.py` with
`KOVA_BIN` set to repeat the cold consumer tests. The network denial control
uses the macOS sandbox described above.
