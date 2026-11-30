# Keel inlay hints

Run the standalone language server with Python 3.10 or later and a Stage-1
`keelc` that supports `check --emit-sema-json --emit-analysis=<path>`.

```sh
python3 tools/lsp/inlay/server.py --transport stdio --compiler /path/to/keelc
```

The compiler can also be selected through `KEELC`. The server checks the local
build, the reference checkout under `~/code/keel`, and `PATH` by default.
`--transport lines` accepts one JSON-RPC message per line. The default transport
detects line-delimited input and LSP `Content-Length` framing.

Send `initialize` and open a document with `textDocument/didOpen` before
requesting `textDocument/inlayHint`. Send full or incremental edits with
`textDocument/didChange`. A request uses a local `file://` URI and a half-open
UTF-16 range. Requests for closed documents return an empty array.

The server uses Keel semantic snapshots for inferred binding and closure
parameter types, resolved call signatures, and callable return types. Type hints
appear after inferred names and intermediate calls in a chain. Parameter hints
appear before the argument and skip already named arguments and identifiers
that match the parameter. Keel spells mutable bindings `let mut`. The server
also recognizes `var` binding syntax in editor buffers. When compiler facts are
unavailable for an expression, the server may omit its hint.

The server analyzes open buffers and copies of project sources in a temporary
workspace. Transitive imports within the project see unsaved buffers. The
project root comes from the nearest `keel.mod`, the initialized workspace, or
the source directory. Dependencies addressed relative to a directory outside
that root may be unavailable in the temporary workspace.

Set any of these booleans in `initializationOptions`.

| Option | Default | Behavior |
| --- | --- | --- |
| `typeHints` | `true` | Show inferred binding and closure parameter types. |
| `parameterHints` | `true` | Show call-site parameter names. |
| `returnTypeHints` | `true` | Show intermediate call results and inferred closure return types. |
| `skipLiterals` | `true` | Suppress names on bare literal arguments. |
| `skipTrivial` | `false` | Suppress names on bare identifiers and member paths. |

Tooltips appear inline unless the client advertises `tooltip` in
`capabilities.textDocument.inlayHint.resolveSupport.properties`. In that case,
send the returned hint, including its `data`, to `inlayHint/resolve`. Changes to
open documents or to a document's loaded disk dependencies invalidate its
earlier hints.

Run the transcript, formatter, and memory sanitizer checks with
`bash tests/dwu/108/run_tests.sh`.
