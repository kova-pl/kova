# Keel for VS Code

Official syntax highlighting and language-server support for the Keel language,
powered by the self-hosted `keelc lsp` process.

## Features

- Keel syntax highlighting, bracket matching, comments, and indentation rules.
- Diagnostics published by Stage-1 analysis, with stale diagnostics cleared as
  the document changes.
- Hover types and signatures, go-to-definition, references, completion,
  signature help, document symbols, and workspace symbols.
- Rename (including prepare-rename), quick fixes, semantic tokens, inlay hints,
  and document formatting when advertised by the compiler.

The extension has no npm runtime dependencies. It connects to `keelc` over
stdio JSON-RPC.

## Requirements

- Keel `keelc` 0.2.0 or newer.
- A trusted VS Code workspace. Syntax highlighting remains available in
  restricted workspaces, but the language server starts only after trust is
  granted.

Put `keelc` on `PATH`, or configure `keel.keelcPath` to an executable. Relative
paths in `keel.keelcPath` are resolved from the first workspace folder.

## Install

Install a packaged `.vsix`, or run the extension directly from this repository:

```sh
code --extensionDevelopmentPath="$(pwd)/editors/vscode"
```

To package a VSIX from the repository root:

```sh
cd editors/vscode
npx --yes @vscode/vsce package --no-dependencies --skip-license --out /tmp/keel.vsix
```

Development-only files such as `test_lsp_stdio.mjs` are excluded through
`.vscodeignore`.

## Configuration

| Setting | Default | Description |
| --- | --- | --- |
| `keel.keelcPath` | `keelc` | Compiler executable used for the language server. Bare names resolve through `PATH`; relative paths resolve from the workspace folder. |

Open the **Keel** output channel to inspect compiler and language-server errors.

## Development

From the repository root, syntax-check the extension:

```sh
npm --prefix editors/vscode run check
```

Run the end-to-end stdio JSON-RPC suite against a locally built compiler:

```sh
node editors/vscode/test_lsp_stdio.mjs build/macos-arm64-release/keelc
```

The suite exercises diagnostics and clearing via `didChange`, hover,
same-file and cross-module definition, completion, document and workspace
symbols, rename/prepare-rename, formatting, semantic tokens, inlay hints,
low-hit workspace-symbol latency, and index invalidation across `didOpen`,
`didChange`, and `didSave`.
