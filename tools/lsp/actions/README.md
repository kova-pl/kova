# Keel LSP code actions

From the repository root, run the standalone action server with Python 3.9 or
newer.

```sh
python3 -B -m tools.lsp.actions
python3 -B -m tools.lsp.actions --jsonl < requests.jsonl
```

The default stdio transport uses LSP `Content-Length` framing. With `--jsonl`,
each nonempty input or output line is one JSON-RPC message. Open a document
before requesting actions. The server uses the in-memory text provided by
`didOpen` and updates it with full or incremental `didChange` notifications.
Request and edit ranges use zero-based UTF-16 coordinates.

Quick fixes use the Keel diagnostics in `context.diagnostics`. Supported cases
include unused plain imports, unused or unnecessarily mutable local bindings,
assignments to an immutable local, simple local identifier typos, and supported
missing punctuation. Refactors add explicit types to simple initializers or
extract a selected scalar expression from a local initializer. Automatic
requests without a kind filter return quick fixes.

Request `source` or a specific source action via `context.only` to organize
contiguous groups of plain imports or apply nonoverlapping Keel lint fixes
across the document. Provide document-wide diagnostics in the context to fix
lints outside the selected range.

Clients that advertise `workspace.workspaceEdit.documentChanges` receive edits
with the current document version. Clients that advertise code action
`dataSupport` and list `edit` in `resolveSupport.properties` receive actions
whose edits are added by `codeAction/resolve`. Resolve a deferred action before
changing or closing its document.
