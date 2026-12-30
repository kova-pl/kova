"""Compare G0 and disabled stackless release objects built with the same compiler."""
import argparse
import re
import subprocess

# sl_dispatch is in the worker thunk. sl_complete, sl_commit_park_locked
# and the M23 poll wrapper can all be inlined into sl_run. Compare the entire
# object so out-of-line callees and additional specializations are covered too.
HOT = (
    "__sl_run", "__sl_dequeued", "__sl_ready_push", "__sl_destroy_idle",
    "__sl_wake_locked", "__sl_promote_due_locked", "__sl_retire_locked",
    "__sl_submit", "__sl_publish_locked", "__cleanup_reserve_admit",
    "__$closure_fn_0.cabi_thunk", "kova_sl_wait_wake", "kova_sl_local_step",
    "keel_sl_sched_wait_idle", "kova_sl_share_admission", "keel_sl_sched_spawn",
    "keel_sl_sched_spawn_frame", "kova_sl_permit_reserve", "kova_sl_permit_resolve",
)
# Only the definitions of the two inert ABI stubs may differ. References
# to them (including tail calls and address materialization) are forbidden.
STUBS = {"kova_sl_spawn_metered", "kova_sl_meter_checkpoint"}
METER = re.compile(r"execution_|meter|sidecar|sl_charge|cleanup_hook|deferred_cleanup|\b_?slots\b")
ADDRESS = re.compile(r"0x[0-9a-f]+ <([^>]+)>")


def instructions(tool, path):
    text = subprocess.check_output([tool, "-dr", "--no-show-raw-insn", path], text=True)
    functions = {}
    relocations = 0
    for line in text.splitlines():
        label = re.fullmatch(r"[0-9a-f]+ <(.+)>:", line)
        if label:
            name = label[1]
            if name in functions:
                raise SystemExit(f"duplicate symbol {name}")
            body = functions[name] = []
            if name.lstrip("_") not in STUBS and METER.search(name):
                raise SystemExit(f"metering definition {name}")
            continue
        op = re.match(r"^\s*([0-9a-f]+):\s+(.+)", line)
        if not op:
            continue
        value = " ".join(op[2].split())
        if re.match(r"(?:\w+_RELOC_|R_|IMAGE_REL_)", value):
            # The disassembler guesses a text symbol for an unlinked
            # displacement. Its relocation supplies the actual target.
            relocations += 1
            body[-1] = ADDRESS.sub("<relocated>", body[-1]) + " | " + value
        else:
            body.append(value)
    if not relocations:
        raise SystemExit(f"no relocation information in {path}")
    for name, body in functions.items():
        for i, op in enumerate(body):
            if METER.search(op):
                raise SystemExit(f"metering reference in {name}: {op}")
            # Preserve local branch destinations as symbol + relative offset.
            body[i] = ADDRESS.sub(r"<\1>", op)
    return {name: body for name, body in functions.items() if name.lstrip("_") not in STUBS}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline")
    parser.add_argument("disabled")
    parser.add_argument("--objdump", default="llvm-objdump")
    args = parser.parse_args()
    base = instructions(args.objdump, args.baseline)
    default = instructions(args.objdump, args.disabled)
    for symbol in HOT:
        if not any(name.endswith(symbol) and body for name, body in base.items()):
            raise SystemExit(f"missing fast path {symbol}")
    if base.keys() != default.keys():
        raise SystemExit(f"changed functions: {sorted(base.keys() ^ default.keys())}")
    for name, body in base.items():
        if body != default[name]:
            raise SystemExit(f"changed instructions or targets in {name}")
    print(f"matched {len(base)} functions including all fast paths")
