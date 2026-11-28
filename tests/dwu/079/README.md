# DWU `w4-079` Acceptance Tests

These tests cover the deterministic static HTML documentation renderer for the
multi-package site model produced by DWU `w1-016`.

Run them from any directory:

```bash
bash tests/dwu/079/run_tests.sh
```

The suite verifies:

- the root package index, package pages, and module pages;
- symbol sections with their model-assigned anchors and signatures;
- relative cross-package links in package, module, and symbol sections;
- every generated local link, asset reference, and fragment target;
- a client-side search index and assets that work from nested pages;
- search-result URLs re-derived from validated page and symbol records;
- strict escaping of documentation, titles, labels, and link URLs;
- rejection of malformed and script-capable links without emitting an `href`;
- renderer IDs that cannot shadow model-assigned symbol anchors;
- empty source documents that render and write a complete site;
- refusal to write through symlinked artifact paths;
- byte-identical artifacts after reversed and shuffled input order;
- byte-identical directory output across process hash seeds;
- identical output from source JSON and serialized `SiteModel` JSON;
- UTF-8 CLI output while `PYTHONIOENCODING=ascii`.

All tests use process-local memory or a temporary directory, so a passing run
leaves the worktree unchanged.
