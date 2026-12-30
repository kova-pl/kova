"""Compare G0 and default release stackless objects built with the same compiler."""
import argparse
import re
import subprocess

HOT = ("__sl_run", "__sl_dequeued", "__sl_ready_push", "__sl_destroy_idle",
       "kova_sl_local_step", "__$closure_fn_0.cabi_thunk")


def instructions(tool, path):
    text = subprocess.check_output([tool, "-d", "--no-show-raw-insn", path], text=True)
    functions = {}
    body = []
    for line in text.splitlines():
        label = re.match(r"^[0-9a-f]+ <(.+)>:$", line)
        if label:
            body = []
            for name in HOT:
                if label[1].endswith(name):
                    functions[name] = body
        op = re.match(r"^\s*[0-9a-f]+:\s+(\S+)", line)
        if op:
            body.append(op[1])
    return functions


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline")
    parser.add_argument("disabled")
    parser.add_argument("--objdump", default="llvm-objdump")
    args = parser.parse_args()
    base = instructions(args.objdump, args.baseline)
    default = instructions(args.objdump, args.disabled)
    for symbol in HOT:
        if not base.get(symbol) or base[symbol] != default.get(symbol):
            raise SystemExit(f"missing or changed instruction sequence in {symbol}")
        print(symbol, len(base[symbol]))
