"""Deterministic fake herd7 for KOV-1938 tests."""

import json
import os
from pathlib import Path
import sys
import time


def write(name: str, text: str) -> None:
    Path(os.environ[name]).write_text(text.replace("\\n", "\n"), encoding="utf-8")


mode = os.environ.get("HERD7_SHIM_MODE", "ok")
config = json.loads(os.environ.get("HERD7_SHIM_CONFIG", "{}"))
args = sys.argv[1:]
if os.environ.get("HERD7_SHIM_ARGV"):
    write("HERD7_SHIM_ARGV", json.dumps(args))

if mode == "timeout_version":
    time.sleep(float(os.environ.get("HERD7_SHIM_SLEEP", "5")))
    raise SystemExit(0)

if mode == "timeout" and args != ["-version"]:
    time.sleep(float(os.environ.get("HERD7_SHIM_SLEEP", "5")))
    raise SystemExit(0)

if mode == "version_bad":
    print("7.58, Rev: deadbeef")
    raise SystemExit(0)

if mode == "nonzero" and args != ["-version"]:
    print("herd7: no such cat file", file=sys.stderr)
    raise SystemExit(1)

if mode == "memory_error" and args != ["-version"]:
    print("MemoryError", file=sys.stderr)
    raise SystemExit(1)

if args == ["-version"]:
    print(os.environ.get("HERD7_SHIM_VERSION", "7.59, Rev: 6a13e0317dd86e475fbda7ace20e49509e2060c3"))
    raise SystemExit(0)

if mode == "garbage":
    print("this is not herd output")
    raise SystemExit(0)

litmus = Path(args[args.index("-cat") + 2]).read_text(encoding="utf-8") if "-cat" in args else ""
if mode == "allowed":
    print("Witnesses")
    print("Positive: 1 Negative: 0")
    print("Observation SB Sometimes 1 0")
    print("States 1")
    print("0:X0=1;")
    print("No")
    raise SystemExit(0)

if mode == "partial":
    print("States 3")
    print("Observation SB Sometimes 1 0")
    raise SystemExit(0)

if mode == "forbid_negated":
    print("Witnesses")
    print("Positive: 3 Negative: 0")
    print("Observation SB Never 0 3")
    print("States 3")
    print("0:X0=0;")
    print("No")
    raise SystemExit(0)

if "forall" in litmus:
    print("Witnesses")
    print("Positive: 1 Negative: 0")
    print("Observation SB Sometimes 1 0")
    print("States 1")
    print("0:X0=1;")
    print("No")
    raise SystemExit(0)

print("Witnesses")
print("Positive: 0 Negative: 3")
print("Observation SB Never 0 3")
print("States 3")
print("0:X0=0;")
print("No")
raise SystemExit(0)
