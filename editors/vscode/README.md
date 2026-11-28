# Kovar for VS Code

Official syntax highlighting and language-server support for the Kovar language,
powered by the self-hosted `kovar lsp` process.

## Features

- Syntax highlighting, bracket matching, comments, and indentation rules for
  `.kova` files, including `build.kova`.
- Diagnostics published by Stage-1 analysis, with stale diagnostics cleared as
  the document changes.
- Hover types and signatures, go-to-definition, references, completion,
  signature help, document symbols, and workspace symbols.
- Rename (including prepare-rename), quick fixes, semantic tokens, inlay hints,
  and document formatting when advertised by the compiler.

The extension has no npm runtime dependencies. It connects to `kovar` over
stdio JSON-RPC.

## Requirements

- Kovar `kovar` 0.3.0 or newer.
- A trusted VS Code workspace. Syntax highlighting remains available in
  restricted workspaces, but the language server starts only after trust is
  granted.

Open the project folder so Kovar can locate `kovar.mod`, `kovar.work`, and
`kovar.lock` and use its `.kovar-cache` directory.

Put `kovar` on `PATH`, or configure `kovar.kovarPath` to an executable. Relative
paths in `kovar.kovarPath` are resolved from the first workspace folder.

## Install

Install a packaged `.vsix`, or run the extension directly from this repository:

```sh
code --extensionDevelopmentPath="$(pwd)/editors/vscode"
```

To package a VSIX from the repository root:

```sh
npm --prefix editors/vscode run package:vsix -- --out /tmp/kovar-0.3.0.vsix
code --install-extension /tmp/kovar-0.3.0.vsix
```

Development-only files such as `test_lsp_stdio.mjs` are excluded through
`.vscodeignore`.

## Configuration

| Setting | Default | Description |
| --- | --- | --- |
| `kovar.kovarPath` | `kovar` | Compiler executable used for the language server. Bare names resolve through `PATH`; relative paths resolve from the workspace folder. |

Open the **Kovar** output channel to inspect compiler and language-server errors.

## Development

From the repository root, syntax-check the extension:

```sh
npm --prefix editors/vscode run check
```

Run the end-to-end stdio JSON-RPC suite against a locally built compiler:

```sh
node editors/vscode/test_lsp_stdio.mjs build/macos-arm64-release/kovar
```

The suite exercises diagnostics and clearing via `didChange`, hover,
same-file and cross-module definition, completion, document and workspace
symbols, rename/prepare-rename, formatting, semantic tokens, inlay hints,
low-hit workspace-symbol latency, and index invalidation across `didOpen`,
`didChange`, and `didSave`.
