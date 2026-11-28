# DWU `w1-016` Acceptance Tests

These tests cover the deterministic multi-package documentation site model for
Kovar packages and `*.kova` modules.

Run them from any directory:

```bash
bash tests/dwu/016/run_tests.sh
```

The suite verifies:

- canonical package, module, and symbol IDs plus their allocated page URLs;
- module and package slug collision handling on case-insensitive filesystems;
- the reserved package `index` URL and deterministic `-2` suffixes;
- duplicate explicit anchor resolution on a module page;
- local, sibling-module, imported, fully-qualified, external, and broken links;
- local-symbol precedence over same-named sibling modules;
- malformed-URL diagnostics that do not abort other link resolution;
- unambiguous IDs when dotted package and module names share a dotted spelling;
- independent search-index output, stable ordering, aliases, and URL uniqueness;
- explicit diagnostics for URL, anchor, duplicate record, and broken-link
  collisions;
- byte-identical full-model and search-index serialization for reversed and
  shuffled package/module/symbol/link/import orders;
- byte-identical CLI output across process hash seeds;
- top-level JSON package-list input;
- path-aware nested type validation;
- UTF-8 stdout behavior under an ASCII process encoding;
- deterministic structural-duplicate handling and strict-mode failures.

The fixtures are under `fixtures/`, and the expected canonical bytes are under
`golden/`. Regenerate the goldens only when the model contract intentionally
changes:

```bash
python3 -B -m tools.doc.site_model \
  --input tests/dwu/016/fixtures/multi_package.json \
  --model tests/dwu/016/golden/multi_package_model.json \
  --search-index tests/dwu/016/golden/multi_package_search.json
python3 -B -m tools.doc.site_model \
  --input tests/dwu/016/fixtures/collisions.json \
  --model tests/dwu/016/golden/collisions_model.json \
  --search-index tests/dwu/016/golden/collisions_search.json
```

All tests use process-local memory or a temporary directory, so a passing run
leaves the worktree unchanged.
