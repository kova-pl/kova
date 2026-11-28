# Kovar Static Documentation Renderer

`tools/doc/site_render` turns a `tools.doc.site_model.SiteModel` into a
deterministic, self-contained static HTML documentation site.

The renderer consumes the canonical package, module, symbol, link, and search
records produced by `tools/doc/site_model`; it does not discover source files
or resolve links itself.

## Artifacts

Every site contains:

- `index.html`, a package index for the whole documentation set;
- `p/<package>/index.html` package pages and `p/<package>/<module>.html`
  module pages;
- `search-index.json`, `search-index.js`, `search.js`, and `style.css`.

Module pages contain deterministic symbol sections with their model-assigned
anchors. Cross-package links use the relative `href` values already resolved by
the site model. Search works from any page, including when the site is opened
directly from the filesystem.

## Python API

```python
from pathlib import Path

from tools.doc.site_model import build_site_from_mapping
from tools.doc.site_render import render_site, write_site

model = build_site_from_mapping(
    {"site_name": "Kovar API", "packages": []},
    strict=True,
)
files = render_site(model)
assert "index.html" in files
write_site(model, Path("site"))
```

`render_site` returns a dictionary keyed by POSIX-style relative paths.
`render_site_bytes` returns the same mapping encoded as UTF-8, and `write_site`
renders a source document or model before writing the artifacts under an output
directory. Empty source documents render the normal empty-site artifacts.
`write_site_files` writes an already-rendered artifact mapping. `SiteRenderer`
provides the same operations as an object wrapper. The renderer functions also
accept a JSON-compatible site document or a serialized `SiteModel.to_dict()`
payload; `load_site_model` exposes the serialized-model decoder directly.

All documentation text, titles, names, signatures, aliases, anchors, and link
labels are HTML-escaped. Link targets are restricted to safe relative URLs or
the `ftp`, `http`, `https`, `mailto`, and `tel` schemes; unsafe or malformed
targets are rendered as plain text without an `href`. Search-result URLs are
derived from validated page and symbol records rather than trusting serialized
search payloads. Renderer-owned element IDs use a reserved prefix that cannot
collide with model-assigned symbol anchors. Artifact writes reject symlinks in
the output path and destination.

## CLI

The CLI accepts the same JSON input as `tools.doc.site_model`:

```bash
python3 -B -m tools.doc.site_render \
  --input site.json \
  --output site \
  --strict
```

The input may also be supplied on stdin. Without an output directory, the
rendered root `index.html` is written to stdout. Input and output are always
UTF-8, regardless of `PYTHONIOENCODING`. Both source site documents and JSON
written by `python3 -m tools.doc.site_model --model` are accepted.
