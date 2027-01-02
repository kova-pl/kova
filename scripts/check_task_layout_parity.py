#!/usr/bin/env python3
"""Check task ABI constants, live Kova mirrors and Manager physical charging."""
import json
import re
import sys
from pathlib import Path

import gen_abi_layouts as abi

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "runtime/native"
INCLUDE = ROOT / "runtime/abi/include/kova/runtime"


def main() -> int:
    # Check both generated files, then scope live mirrors to task scheduling.
    if abi.main(["--check", "--skip-mirrors"]):
        return 1
    spec = json.loads(abi.DEFAULT_SPEC.read_text(encoding="utf-8"))
    mirrors = {"runtime/coro/stackless.kova", "runtime/sched/manager.kova"}
    spec["source_mirrors"] = [m for m in spec["source_mirrors"] if m["path"] in mirrors]
    errors = abi.check_source_mirrors(spec, ROOT)
    if {m["path"] for m in spec["source_mirrors"]} != mirrors:
        errors.append("missing scheduler or Manager ABI mirror")

    header = (INCLUDE / "task_layout_consts.h").read_text(encoding="utf-8")
    generated = abi.DEFAULT_C_OUT.read_text(encoding="utf-8")
    kova = abi.DEFAULT_KOVA_OUT.read_text(encoding="utf-8")
    aliases = {
        "KEEL_TASK_CTX_PAYLOAD_BYTES": "KEEL_TASK_CTX_PAYLOAD_BYTES",
        "KEEL_TASK_INLINE_FRAME_BYTES": "KEEL_TASK_INLINE_FRAME_BYTES",
        "KEEL_TASK_VIEW_BYTES": "T_BYTES",
        "KEEL_TASK_PLATFORM_BYTES": "TASK_PLATFORM_BYTES",
        "KEEL_TASK_SLOT_OFFSET": "TASK_PLATFORM_SLAB_NEXT",
        "KEEL_TASK_ALLOC_BYTES": "KEEL_TASK_ALLOC_BYTES",
    }
    for name, symbol in aliases.items():
        target = re.findall(rf"^#define {name}\s+(\w+)$", header, re.M)
        values = [v for key in target for v in
                  re.findall(rf"^#define {key} (\d+)u$", generated, re.M)]
        expected = re.findall(rf"^pub const {symbol}: usize = (\d+)$", kova, re.M)
        if len(expected) != 1 or values != expected:
            errors.append(f"{name}={values} disagrees with {symbol}={expected}")

    # Check the allocation and charge call sites too. A correct layout alone
    # cannot detect a caller charging the unrounded prefix or omitting storage.
    if not re.search(r"^#define KEEL_TASK_ALLOCATION\(n\)\s+"
                     r"\(KEEL_TASK_PLATFORM_OFFSET\(n\) \+ KEEL_TASK_PLATFORM_BYTES\)$",
                     header, re.M):
        errors.append("task charge must include the rounded prefix and platform")
    checks = {
        "rt_stackless_pal.c": ["allocation = KEEL_TASK_ALLOCATION(bytes)",
                               "keel_task_aligned_alloc(allocation)"],
        "rt_async_frame_pal.c": [
            "return KEEL_TASK_ALLOCATION((uintptr_t)ctx - (uintptr_t)ctx->sched_task_view);",
            "kova_task_prepare(g, task_bytes(ctx), &token)",
            ".physical_bytes = bytes}",
            "task_bytes(ctx) != b->bytes",
        ],
    }
    for file, expressions in checks.items():
        source = (NATIVE / file).read_text(encoding="utf-8")
        source = re.sub(r"/\*.*?\*/|//[^\n]*", "", source, flags=re.S)
        source = re.sub(r"\s+", "", source)
        for expression in expressions:
            if re.sub(r"\s+", "", expression) not in source:
                errors.append(f"{file} missing {expression}")
    for error in errors:
        print(f"DRIFT: {error}", file=sys.stderr)
    if errors:
        return 1
    print("PASS task layout and Manager allocation charge")
    return 0


if __name__ == "__main__":
    sys.exit(main())
