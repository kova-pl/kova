## APPLIES_WHEN

Renaming syntax or modules across many files, editing `bootstrap.lock` or GitHub workflows, or generating project manifests in scripts and tests.

## INVARIANTS & FORBIDDEN_ANTIPATTERNS

- For a migration spanning 50+ files, use at most two idempotent Python scripts. Batch the rewrite with a read-only check or report mode, a separate apply mode, and stable path ordering. Preserve trivia where possible and report ambiguous matches for review. A second apply should produce an empty diff.
- Feed `setup-kova` from the current `bootstrap.lock` `stage0_version` via step outputs. Use `scripts/ci_cache_helper.py native-keys --github-output` or a workflow step that reads the lock. Remove stale hardcoded pins such as `0.4.3` when migrating these jobs.
- Generated `mod.kova` content must use a typed `Mod {` header. Replace bare opening braces in the generator. For Python f-strings, write `Mod {{` so the generated file starts with `Mod {`. Check the generated file with the current Stage-1 compiler.

## CANONICAL_COMMANDS

Set `base` to the review base and `migration_path` to the file or subtree for a BC-04 report.

```sh
python3 scripts/migrate_bc04_as.py report "$migration_path"
python3 scripts/bootstrap_lock.py validate bootstrap.lock
python3 scripts/pre_merge_deliverable_gate.py --base "$base" --head HEAD --json
```

## EXIT_CHECKLIST

- Verify repeatability, inspect the diff, and check every generated `mod.kova`.
- Confirm the workflow pin and lock agree on every affected platform.
