"""Compare one editable call through diagnostics, LSP hover and Agent context."""

import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lsp"))
from test_snapshot_lifecycle import frame, replies


def compare_interfaces(cli, src, env, record, invoke, diagnostics):
    source = src.read_text()
    lines = source.splitlines()
    row = next(i for i, line in enumerate(lines) if "    edit(" in line)
    doc = {"uri": src.as_uri()}
    messages = [
        frame("initialize", {}, 1),
        frame("initialized", {}),
        frame("textDocument/didOpen", {"textDocument": {
            **doc, "version": 1, "languageId": "kova", "text": source,
        }}),
        frame("textDocument/hover", {
            "textDocument": doc, "position": {"line": row, "character": 5},
        }, 2),
        frame("shutdown", request_id=3),
        frame("exit"),
    ]
    record["lsp"] = invoke([cli, "lsp"], src.parent, env, b"".join(messages))
    record["agent"] = invoke([cli, "check", src, "--format=agent"], src.parent, env)
    record["inspect"] = invoke(
        [cli, "inspect", "ai-context", src, "--symbol", "edit", "--format=json", "--slim"],
        src.parent, env,
    )
    by_method = replies(record["lsp"]["stdout"].encode())
    [published] = [msg["params"] for msg in by_method
                   if msg.get("method") == "textDocument/publishDiagnostics"]
    assert published["version"] == 1 and published["uri"] == doc["uri"]
    [response] = [m for m in by_method if m.get("id") == 2]
    hover = ((response.get("result") or {}).get("contents") or {}).get("value", "")
    context = json.loads(record["inspect"]["stdout"])
    signatures = {"hover": hover, "inspect": context.get("signature", "")}

    positions = {
        p: [(d["code"], d["line"], d["col"]) for d in diagnostics(record[p])
            if d["severity"] == "error"]
        for p in ("check", "build")
    }
    positions["lsp"] = [(d["code"], d["range"]["start"]["line"] + 1,
                         d["range"]["start"]["character"] + 1)
                        for d in published["diagnostics"] if d["severity"] == 1]
    agent = [json.loads(line) for line in record["agent"]["stdout"].splitlines()]
    positions["agent"] = []
    for item in agent:
        if "loc" in item:
            _, line, col = item["loc"].rsplit(":", 2)
            positions["agent"].append((item["code"], int(line), int(col)))

    # Counts refer to observed trace markers, not the number of internal walks.
    counts = {phase: result["stderr"].count("kova stage memory: parse_declarations ") or None
              for phase, result in record.items() if phase in (*positions, "inspect")}
    expected = [("E0909", row + 1, lines[row].rindex("mut n") + 1)] if "mut n" in lines[row] else []
    flags = {
        "diagnostics": all(items == expected for items in positions.values()),
        "commands": record["lsp"]["exit"] == record["inspect"]["exit"] == 0
                    and record["agent"]["exit"] == int(bool(expected))
                    and agent[-1]["complete"] and agent[-1]["total_errors"] == len(expected),
        **{key: all(re.search(rf"\bmut\s+{name}\b", sig) for name in ("left", "right"))
           for key, sig in signatures.items()},
    }
    return {"positions": positions, "signatures": signatures, "parse_markers": counts,
            "checks": flags, "status": "pass" if all(flags.values()) else "gap"}
