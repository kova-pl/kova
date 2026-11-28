# Standalone compiler-query MCP server

`services/mcp-stdio` is a standalone stdio process that exposes the seven
`kovar.compiler-query.v1` operations as MCP tools. It does not start, contact,
or embed the Keel compiler or daemon. The deterministic mock engine reads the
normative corpus and schema from `contracts/compiler-query/`.

## Run

```sh
services/mcp-stdio/mcp-stdio
```

or:

```sh
python3 -B services/mcp-stdio/server.py
```

The process reads JSON-RPC 2.0 messages from stdin and writes JSON-RPC responses
to stdout. Newline-delimited frames and LSP-style `Content-Length` frames are
accepted. Nothing except a complete JSON-RPC record is ever written to stdout;
logs and diagnostics go to stderr.

Useful options:

```text
--contract-dir PATH       override contracts/compiler-query
--cancel-window-ms N      mock operation window (default 100)
--workers N               concurrent tool calls (default 8)
--log-level error|debug
--version
```

The corresponding environment variables are
`KEEL_COMPILER_QUERY_CONTRACT`, `KEEL_MCP_CANCEL_WINDOW_MS`,
`KEEL_MCP_WORKERS`, and `KEEL_MCP_LOG_LEVEL`.

## MCP binding

The server implements:

- `initialize` and `notifications/initialized`,
- `tools/list`,
- `tools/call`,
- `notifications/cancelled`,
- `ping`,
- clean EOF shutdown.

Initialize advertises compiler-query schema 1.0, all seven operation names, and
the implementation version. `tools/list` retains the exact catalog metadata
from `schema/mcp-tools.v1.json` and adds MCP `inputSchema`/`annotations` data.

Each tool name is the compiler-query operation name. The `arguments` object of
`tools/call` is a complete request envelope:

```json
{
  "name": "check",
  "arguments": {
    "schema": "kovar.compiler-query.v1",
    "schema_major": 1,
    "schema_minor": 0,
    "kind": "request",
    "request_id": "req:check-1",
    "cancellation_token": "ct:00000000000000000000000000000001",
    "op": "check",
    "payload": {
      "snapshot_id": "snp:...",
      "revision": 41,
      "mode": "full",
      "publish": true
    }
  }
}
```

The successful JSON-RPC `result` is the compiler-query result envelope itself,
including error results (`status: "error"`). JSON-RPC errors are reserved for
transport and MCP framing failures.

The exact operation names are:

1. `open_snapshot`
2. `update_overlay`
3. `check`
4. `diagnostics`
5. `hover_or_symbols`
6. `run_test`
7. `cancel`

## Cancellation

Cancellation is linearized at the publication commit. A cancellation that wins
before commit leaves snapshots, overlays, diagnostics, and publication
untouched; the target call returns `E_CANCELLED`. A cancellation that loses the
race returns `too_late`, and the original result remains committed.

Clients may cancel with the `cancel` tool or with:

```json
{
  "jsonrpc": "2.0",
  "method": "notifications/cancelled",
  "params": {
    "requestId": "req:check-1",
    "cancellationToken": "ct:00000000000000000000000000000001",
    "mode": "preemptive"
  }
}
```

`requestId` may be the compiler-query request ID or the JSON-RPC request ID of
the in-flight `tools/call`. The standard MCP spelling and the contract
`target_request_id` / `target_cancellation_token` fields are both accepted.
Notifications never produce a response.

## Tests

```sh
bash tests/v3/164/run_tests.sh
```

The suite starts the real process, exchanges messages over OS pipes, verifies
all seven tools, checks catalog parity with the contract, exercises fixture
scenarios, cancellation races, and corrupt/unknown protocol input, and audits
that every stdout byte belongs to a JSON-RPC message.
