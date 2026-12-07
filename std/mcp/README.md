# MCP Typed HIR REPL

Build the standalone `keel-mcp` tool and put it on `KOVA_TOOL_PATH`. It uses the
compiler's existing external-command dispatcher. Create its workspace snapshot
with `keelc check --emit-sema-json`.

```sh
export KOVA_STD_DIR="$PWD/std"
mcp_tools=$(mktemp -d)
keelc build std/mcp/cli.keel -o "$mcp_tools/keel-mcp"
keelc check tests/mcp/fixtures/model.keel --emit-sema-json > "$mcp_tools/model.json"
KOVA_TOOL_PATH="$mcp_tools" keelc mcp --snapshot "$mcp_tools/model.json" \
  --source model.keel tests/mcp/fixtures/model.keel \
  --eval 'k.hir.callGraph("root", "both", 1)'
```

Omit `--eval` for Content-Length framed stdio, or add `--line-json` for
one request per line. Use `--source SNAPSHOT_PATH FILE` for files whose snippets,
error sites, or test annotations should appear in query results. The snapshot
path is the file name as it appears in the compiler's JSON.

The `keel_repl` tool accepts one primitive call with JSON arguments per cell.
Use `k.info("hir")` to list the eight Typed HIR primitives. A cell can bind its
result with `let name = k.hir...` or `const name = k.hir...`. Later cells can
read the value by name, list bindings with `k.vars()`, and remove them with
`k.clear(name)`. Fuel counts input bytes plus dispatch, and `max_chars` limits
the number of characters shown in a truncated JSON value's preview.

Query results reflect the supplied snapshot. The tool reports `unknown` for
reference access that the v0.4.4 snapshot leaves unclassified. Context chains use
function-level bind and read facts, with fallback availability reported as
`null`. Workspace updates can be applied by checking the source again and
starting a session with the new snapshot.

To link the protocol, HIR, and REPL tests as one image and verify cold and warm
runs, execute `python3 tests/mcp/verify_batch.py /path/to/keelc`.
