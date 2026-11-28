# Keel/Kovar rename server

Run `python3 tools/lsp/rename/server.py` with Python 3.10 or later. The standalone server accepts LSP `Content-Length` frames and newline-delimited JSON-RPC on stdin. Each reply uses the request's transport.

Initialize the server with `rootUri`, `workspaceFolders`, or both. The rename index uses `.keel` and `.kovar` files under those roots, their source imports, and open documents. It applies full or incremental `textDocument/didChange` notifications to the open document overlay. All positions and ranges use zero-based UTF-16 coordinates.

Ordinary import lookup uses the importing file, the compiler entry directory, and the nearest `keel.mod` to find sources. If those searches produce competing targets for an affected import, the server rejects the rename.

`textDocument/prepareRename` returns the identifier range and spelling at the cursor. `textDocument/rename` returns URI-sorted `changes` with source-ordered edits. The server validates the proposal by resolving the source again with the proposed names. Conflicts, changes in binding identity, ambiguous member ownership, and edits outside the writable workspace produce `InvalidParams`.

Module aliases use text edits. A module rename that changes a source filename requires the client's `workspace.workspaceEdit.documentChanges` capability and the `rename` resource operation. The server returns versioned text document edits followed by the file rename operations. The client applies all workspace edits.

Run `tests/dwu/110/run_tests.sh` to replay the request and response fixtures through both transports.
