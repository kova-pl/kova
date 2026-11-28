# Kovar Documentation Site Model

`tools/doc/site_model` turns a collection of Kovar packages and `*.kova`
documentation records into one deterministic site model. It owns logical page
identity, URL allocation, anchors, cross-package symbol resolution, and the
search index. It does not render HTML or Markdown.

## Public API

The package root exports:

- `Package`, `Module`, `Symbol`, `Import`, and `Link` input records.
- `build_site(...)` and `build_site_from_mapping(...)`.
- `SiteModel`, `SitePage`, `SiteSymbol`, `ResolvedLink`, and `SearchIndex`
  output records.
- `serialize_model(...)` and `serialize_search_index(...)`.

```python
from tools.doc.site_model import Module, Package, Symbol, build_site

model = build_site([
    Package("kovar.http", modules=(
        Module("client", symbols=(
            Symbol("Response", "struct", signature="struct Response"),
        )),
    )),
])

assert model.pages[0].id == "package:kovar.http"
assert model.symbols[0].id == "symbol:struct:kovar.http/client/Response"
print(model.to_json())
```

`build_site(..., strict=True)` raises `SiteModelError` when error diagnostics
exist. The default returns the complete model so a caller can report broken
links alongside a partial site.

## Canonical identity

Logical IDs never depend on display titles, URLs, or input order.

| Object | Canonical ID |
| --- | --- |
| Package page | `package:<package>` |
| Module page | `package:<package>/module:<module>` |
| Symbol | `symbol:<kind>:<package>/<module>/<name>` |

Package, module, symbol, import, and alias names reject whitespace and the
reserved characters `/`, `#`, `?`, `:`, and `\`. Symbol kinds are lower-case
identifiers such as `struct`, `enum`, `trait`, `fn`, and `const`. The slash
delimiters in symbol IDs preserve package and module component boundaries even
when either name contains dots.

## URLs and anchors

Package URLs are `p/<package-slug>/index.html`. Module URLs are
`p/<package-slug>/<module-slug>.html`. Slugs are ASCII-folded, lower-case, and
allocated in case-insensitive order because the output may land on a
case-insensitive filesystem.

When two package names collide, the later canonical name receives `-2`, `-3`,
and so on. Module slugs are allocated inside their package, with `index`
reserved for the package page. Every collision is recorded as a `url-collision`
warning containing the requested slug, allocated slug, and prior owner.

Symbol anchors default to `<kind>.<name>`. An explicit `anchor` overrides that
default. Duplicate anchors on one module page are deterministically suffixed in
symbol-ID order and recorded as `anchor-collision` warnings.

## Link resolution

A `Link.target` may be:

- `#anchor` for a symbol anchor on the current page;
- a local symbol, sibling module, or package name;
- a fully-qualified symbol or module name;
- a canonical page or symbol ID;
- an import alias followed by a name, such as `api.Response`;
- an external `http`, `https`, `ftp`, `mailto`, or `tel` URL.

Module imports are explicit aliases:

```json
{
  "imports": {
    "api": "kovar.http.api",
    "wire": "kovar.http.api.Wire"
  }
}
```

Resolution order is direct IDs and names, local symbols, names qualified by the
source package, then the longest matching import alias. A bare local symbol
returns before a same-named sibling module is considered. Every match is
deduplicated; more than one result within the selected scope produces
`ambiguous-link`.

Resolved links carry both a site URL and a relative `href` from the source page.
Their `kind` is `intra-page`, `intra-package`, or `cross-package`. Missing names
produce `broken-link`, missing fragments produce `broken-anchor`, and empty
targets or malformed URLs produce `invalid-link`. External targets remain
`external`, and one invalid URL does not prevent the remaining links from
resolving.

## Search index

The index contains package pages, module pages, and symbols. Entries include
logical IDs, package/module ownership, URL with anchor, signature, normalized
documentation text, and aliases. Entries sort by case-folded name, exact name,
kind, URL, and ID. Duplicate search IDs or URLs are `search-index-collision`
errors.

## Determinism and diagnostics

All records and diagnostics are sorted before serialization. Canonical JSON
uses sorted object keys, UTF-8 text, a trailing newline, and no timestamps or
environment-dependent data. Reordering packages, modules, symbols, imports, or
links therefore cannot change the serialized bytes.

Structural duplicates are rejected as error diagnostics while retaining one
record chosen by a canonical content key. Diagnostic codes include:

- `url-collision`, `anchor-collision`, and `search-index-collision`;
- `duplicate-package`, `duplicate-module`, `duplicate-symbol`, and
  `duplicate-import`;
- `broken-link`, `broken-anchor`, `ambiguous-link`, and `invalid-link`.

## JSON input and CLI

The input document is either a package list or an object with `site_name` and
`packages`:

```json
{
  "site_name": "Kovar API",
  "packages": [
    {
      "name": "kovar.http",
      "modules": [
        {
          "name": "client",
          "symbols": [
            {"name": "Response", "kind": "struct", "doc": "HTTP response."}
          ],
          "links": ["#struct.Response"]
        }
      ]
    }
  ]
}
```

The CLI also accepts a top-level JSON array of packages.
Malformed nested records are rejected with path-qualified `InvalidSiteInput`
errors.

Build from stdin or a file:

```bash
python3 -B -m tools.doc.site_model --input site.json --model site-model.json
python3 -B -m tools.doc.site_model \
  --input site.json \
  --model site-model.json \
  --search-index search-index.json \
  --strict
```

Without `--model` or `--search-index`, the complete model is written to stdout.
Stdout output is always UTF-8, independent of the process text encoding.
