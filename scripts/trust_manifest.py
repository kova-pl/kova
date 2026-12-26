"""Opt-in RFC 0055 export for reviewed public entry points."""
import argparse
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]

# Paths start at a safe constructor. Cleanup is a lifetime dependency,
# separate from the calls executed while constructing the value.
REVIEWS = {
    "std.io.ArenaDmaBuffer.new": {
        "file": "std/io/transfer.kova",
        "helper": "ArenaDmaBuffer.allocate",
        "manager": ("mem", "ArenaMgr", "with (mem: arena)"),
        "resource": "pinned arena byte range",
        "calls": ("keel_mem_current", "keel_chunk_mgr_alloc_bytes", "kova_arena_dma_pin"),
        "cleanup": ("ArenaDmaBuffer.drop", "kova_arena_dma_unpin"),
        "manual": {
            "keep_alive": "Retain the arena through pin admission and the buffer through final I/O completion.",
            "layout": "Check the usize handle and address conversion to manager and byte pointers, and the size in bytes.",
            "sync": "Wait for kernel quiescence even after cancellation before reusing the range.",
            "release": "Drop the unique buffer once to unpin the same manager and address.",
        },
    },
    "std.sync.Semaphore.new": {
        "file": "std/sync/locks.kova",
        "resource": "scheduler semaphore handle",
        "calls": ("keel_sync_sem_create",),
        "cleanup": ("Semaphore.destroy", "keel_sync_sem_destroy"),
        "manual": {
            "keep_alive": "Keep the owning semaphore live until all waiters and task borrowers finish.",
            "layout": "Preserve the nonzero i64 handle and SemaphoreTag across the ABI.",
            "sync": "Balance permit acquisition and release. Exclude concurrent users before destruction.",
            "release": "Call destroy once on the owner. Imported task handles borrow the resource.",
        },
    },
}


NATIVE = {
    "keel_mem_current": "runtime/native/keel_rt.c",
    "keel_chunk_mgr_alloc_bytes": "runtime/native/rt_mem_caller.c",
    "kova_arena_dma_pin": "runtime/mem/arena_core.kova",
    "kova_arena_dma_unpin": "runtime/mem/arena_core.kova",
    "keel_sync_sem_create": "runtime/sched/resource_abi.kova",
    "keel_sync_sem_destroy": "runtime/sched/resource_abi.kova",
}


def native_location(function):
    file = NATIVE[function]
    marker = f'@export("{function}")' if file.endswith(".kova") else f"void* {function}("
    lines = (ROOT / file).read_text().splitlines()
    matches = [i for i, line in enumerate(lines, 1) if line.startswith(marker)]
    if len(matches) != 1:
        raise ValueError(f"review native binding for {function} in {file}")
    return {"file": file, "line": matches[0], "export": function}


def inspect_api(kova, name):
    review = REVIEWS[name]
    file = review["file"]
    source = (ROOT / file).read_text().splitlines()
    snapshot = json.loads(subprocess.check_output(
        [kova, "inspect", "ai-context", file, "--doc-tags", "--format=json"], cwd=ROOT))
    package = snapshot["package"]
    functions = [s for s in snapshot["symbols"] if s["kind"] == "fn"]
    symbols = {}

    def resolve(identity, prefix):
        matches = [s for s in functions if s["qualified_name"] == identity]
        if len(matches) != 1:
            raise ValueError(f"missing or ambiguous inspect identity {identity}")
        item = matches[0]
        line = item["line"]
        if not source[line - 1].strip().startswith(prefix + item["name"] + "("):
            raise ValueError(f"declaration changed at {file}:{line}")
        symbols[identity] = {k: item[k] for k in ("qualified_name", "signature", "line")}
        return identity

    def evidence(owner, fragment):
        start = symbols[owner]["line"]
        end = min((s["line"] for s in functions if s["line"] > start), default=len(source) + 1)
        for line in range(start, end):
            if fragment in source[line - 1].split("//")[0]:
                return line
        raise ValueError(f"review stale for {owner}, missing {fragment}")

    root = resolve(name, "pub fn ")
    paths = []
    chain = [root]
    if "helper" in review:
        helper = review["helper"]
        evidence(root, helper + "(")
        chain.append(resolve(f"{package}.{helper}", "pub fn "))
    if "manager" in review:
        slot, manager, expression = review["manager"]
        paths.append({"kind": "manager", "via": chain, "slot": slot, "type": manager,
                      "line": evidence(chain[-1], expression)})

    unknown = []
    if not snapshot.get("body_facts_available"):
        unknown.append({"symbol": root, "reason": "inspect body facts unavailable"})

    def external(via, function, phase):
        ffi = resolve(f"{package}.{function}", 'extern "C" fn ')
        paths.append({"kind": "ffi", "phase": phase, "via": via + [ffi],
                      "line": evidence(via[-1], function + "("),
                      "native": native_location(function),
                      "native_resource": review["resource"], "external_summary": "unknown"})
        unknown.append({"symbol": ffi, "reason": "missing external summary"})

    for function in review["calls"]:
        external(chain, function, "construct")
    cleanup, function = review["cleanup"]
    method = resolve(f"{package}.{cleanup}", "fn " if cleanup.endswith(".drop") else "pub fn ")
    external([root, method], function, "release")
    return {"api": root, "file": file, "symbols": symbols, "paths": paths,
            "manual": review["manual"], "unknown": unknown, "status": "incomplete",
            "fully_verified": False, "provenance": "inspect identities, manual paths"}


def readable(api):
    yield f"{api['api']} ({api['file']}, {api['status']}, {api['provenance']})"
    for path in api["paths"]:
        if path["kind"] == "manager":
            end = f"Manager {path['slot']} = {path['type']}"
        else:
            native = path["native"]
            end = f"FFI ({path['phase']}) -> native {path['native_resource']}"
            end += f" ({native['file']} L{native['line']})"
        yield f"  L{path['line']} " + " -> ".join(path["via"] + [end])
    for kind, text in api["manual"].items():
        yield f"  manual {kind} | {text}"
    for item in api["unknown"]:
        yield f"  unknown {item['symbol']} | {item['reason']}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", default="kova")
    parser.add_argument("--api", choices=REVIEWS)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    apis = [inspect_api(args.kova, name) for name in ([args.api] if args.api else REVIEWS)]
    if args.json:
        print(json.dumps({"schema": "kova.trust-manifest.v1", "apis": apis}, indent=2))
    else:
        for api in apis:
            print(*readable(api), sep="\n")


if __name__ == "__main__":
    main()
