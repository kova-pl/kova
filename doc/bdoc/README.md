# Keel documentation bundles

`doc.bdoc` builds a single queryable archive from a multi-package
documentation site definition and a source checkout. It uses the site model
for symbol identity, link resolution and renderer-compatible URLs.

## Build and query

Run from the repository root with Python 3.10 or later.

```sh
python3 -B -m doc.bdoc --input site.json --source-root /path/to/checkout -o api.bdoc
python3 -B -m doc.bdoc --bundle api.bdoc --query 'symbol:fn:alpha/core/answer'
python3 -B -m doc.bdoc --bundle api.bdoc --query 'core/ans' --kind fn
python3 -B -m doc.bdoc --bundle api.bdoc --query 'core/answer' --examples
python3 -B -m doc.bdoc --bundle api.bdoc --query 'core/answer' --references
```

Queries return JSON arrays in canonical order. Partial queries match
case-sensitive substrings of slash-separated or dotted symbol paths. With
no term, the CLI returns all records for the requested view. The Python API
supports repeated queries on the same loaded bundle.

```python
from doc.bdoc import Bundle, build_bundle

bundle = build_bundle(site_definition, "/path/to/checkout")
saved = Bundle.from_bytes(bundle.to_bytes())
symbols = saved.query("alpha/core", kind="fn")
examples = saved.examples("symbol:fn:alpha/core/answer")
references = saved.references("symbol:fn:alpha/core/answer")
pages = saved.pages()
```

## Input and source locations

The input extends the JSON accepted by `tools.doc.site_model`. Each symbol
requires a `source_span` for its declaration. Set `doc_span` to associate
examples in its documentation with that symbol. Supply `doctest_files` to
include additional Keel or Markdown files.

```json
{
  "doctest_files": ["alpha/guide.md", {"path": "guides/tutorial.md", "package_root": "alpha"}],
  "packages": [
    {
      "name": "alpha",
      "modules": [
        {
          "name": "core",
          "symbols": [
            {
              "name": "answer",
              "kind": "fn",
              "doc": "Returns the answer.",
              "source_span": {
                "rel_path": "alpha/src/lib.keel",
                "start_line": 8,
                "start_col": 1,
                "end_line": 10,
                "end_col": 2
              },
              "doc_span": {
                "rel_path": "alpha/src/lib.keel",
                "start_line": 3,
                "start_col": 1,
                "end_line": 7,
                "end_col": 8
              }
            }
          ]
        }
      ]
    }
  ]
}
```

Source paths can be checkout-relative POSIX paths or absolute paths within
the supplied checkout. The builder resolves symlinks, rejects paths that
escape the checkout, and archives only normalized relative paths. The CLI
defaults the checkout root to the input file's directory. Spans use
one-based lines and UTF-8 byte columns with an exclusive end. The builder
validates endpoints against the source text.

The builder scans `.keel`, `.md` and `.markdown` files named by symbol spans
or `doctest_files`. Use a path string for automatic package discovery or an
object with `path` and `package_root` to select the package for a file. The
package root must be inside the checkout and contain `keel.mod`. Use `.` for
a package at the checkout root. An example belongs to the symbol whose `doc_span`
contains it. When spans overlap, the latest start wins, then the earliest
end, then the canonical symbol ID. Standalone examples remain available
through the unfiltered example view.

Cross-package references retain their source and target IDs and the
resolved relative HTML link. The same site definition can be passed to
`tools.doc.site_render` to generate the linked pages. The builder reports
site-model errors such as duplicate symbols or unresolved internal links.

## Doctest verification

```sh
python3 -B -m doc.bdoc --input site.json --source-root /path/to/checkout \
  --verify --compiler /path/to/keelc -o api.bdoc
```

The extractor retains example code, including hidden setup lines, and source
locations. The optional verification step uses the runner in
`tools/doc/doctest/run.py` with native Stage-1 `keelc`. It groups files by
package root and checks the SHA-256 of the code read by the runner before
attaching results. A code mismatch aborts the build. Use process-isolated
fences for trusted examples that should run as native executables. See the runner's
[mode and compiler documentation](../../tools/doc/doctest/README.md).

The result is `null` until verification runs. Verified examples record
`passed`, `failed` or `skipped`, plus diagnostic codes and checkout-relative
point spans where available. A diagnostic with no checkout source location
has a null span. The archive omits raw runner messages and process output
because they can contain generated paths and other run-specific text.
A completed verification with failing examples still writes the archive and
exits with status 1. Invalid input or a runner error exits with status 2.

## Archive format

Version 1 uses compact UTF-8 JSON with sorted object keys and a trailing
newline. Its envelope contains the schema ID `keel.doc.bundle.v1`, the
`payload`, and the lowercase SHA-256 of the payload encoded the same way.
The payload contains package and module pages, symbols, resolved internal
references, and doctest examples. Symbol IDs use the site-model spelling
`symbol:<kind>:<package>/<module>/<name>`. Examples use IDs of the form
`example:<rel_path>:<start_line>:<start_col>`.

The reader checks the schema, IDs, references, span bounds and canonical
encoding, and limits input to 64 MiB. Archived coordinates range from 1 to
2³¹−1. With the same documentation, source locations and verification
outcomes, checkout relocation and input traversal order leave the archive
bytes unchanged.
