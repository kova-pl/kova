# Keel for VS Code

Run this command from the repository root to open a VS Code Extension Development Host.

    code --extensionDevelopmentPath="$(pwd)/editors/vscode"

You can also copy this directory to your VS Code extensions directory and reload the window. The extension runs directly from the checked-in files.

Open a file with the .keel extension in a trusted workspace. Put the Keel compiler on PATH or set keel.keelcPath to its executable, then reload VS Code. The Keel output channel shows language server errors.

The extension provides syntax highlighting, hover, formatting and diagnostics with the current compiler. It enables definition, completion and document symbols when the compiler advertises those capabilities.

To test the stdio connection, run node editors/vscode/test_lsp_stdio.mjs followed by the path to your built keelc binary.
