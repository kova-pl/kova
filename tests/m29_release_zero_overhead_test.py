"""Compare against an unmodified compiler, then run the hot service under verify_e2e.

Set M29_BASELINE_KOVA to a compiler built at 18399e8dc with matching runtime
archives. The default is build/kova-m29-baseline. Use a lazy LLVM bridge for
the current compiler so the process-level library load check is meaningful.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "examples/web_sqlite_service"
KOVA = Path(os.getenv("KOVA_BIN", ROOT / "build/kova")).resolve()
BASE = Path(os.getenv("M29_BASELINE_KOVA", ROOT / "build/kova-m29-baseline")).resolve()


def run(*args, reject=False, **env):
    with tempfile.TemporaryFile(mode="w+") as log:
        proc = subprocess.run(args, cwd=ROOT, env={**os.environ, "KOVA_NO_CACHE": "1", **env},
                              stdout=log, stderr=subprocess.STDOUT, timeout=240)
        log.seek(0)
        output = log.read()
    if (proc.returncode != 0) != reject:
        raise AssertionError(f"{args} exited {proc.returncode}\n" + "\n".join(output.splitlines()[-80:]))
    return output


def check():
    if not BASE.is_file() or BASE.samefile(KOVA) or BASE.read_bytes() == KOVA.read_bytes():
        raise AssertionError("Supply a distinct pre-change M29_BASELINE_KOVA")
    for flags in (("--release", "--hot-reload"), ("--hot-reload", "--release", "-O0")):
        error = run(KOVA, "build", SERVICE, *flags, reject=True)
        if "--hot-reload cannot be combined with --release" not in error:
            raise AssertionError(error[-1000:])
    print("PASS release conflict in both flag orders")

    with tempfile.TemporaryDirectory(prefix="m29-") as folder:
        tmp = Path(folder)
        exe = tmp / "service"
        build = ("build", SERVICE, "--link-lib=-lsqlite3", "-o", exe)
        # Same output basename and path for Mach-O UUID and code signature.
        run(BASE, *build, "--release")
        before = exe.read_bytes()
        exe.unlink()
        run(KOVA, *build, "--release")
        after = exe.read_bytes()
        if before != after:
            raise AssertionError(f"release bytes differ ({len(before)} -> {len(after)})")
        if re.search(r"hotpatch|kova_hp_|keel_hp_|\$impl\b", run("nm", exe)):
            raise AssertionError("release contains hotpatch symbols")
        print(f"PASS {len(after)} bytes, +0 B, zero hotpatch symbols, sha256={hashlib.sha256(after).hexdigest()}")

        # Inject the flags into verify_e2e's own build so the live checks use
        # exactly the executable whose shard and library traces we count.
        wrapper = tmp / "kova"
        wrapper.write_text(f'#!/bin/sh\nexport DYLD_PRINT_LIBRARIES=1\nexec {shlex.quote(str(KOVA))} "$@" --backend=direct-strict --hot-reload\n')
        wrapper.chmod(0o700)
        trace = run(sys.executable, SERVICE / "verify_e2e.py", KOVA_BIN=str(wrapper), KOVA_DIRECT_TRACE="1")
        count = len(re.findall(r"kova cgu emit pkg=\S+ backend=direct-aarch64\b", trace))
        if count != 89 or "ALL 27 E2E CHECKS PASSED!" not in trace:
            raise AssertionError(f"{count}/89 direct shards\n" + "\n".join(trace.splitlines()[-80:]))
        if "dyld[" not in trace or re.search(r"(?i)dyld\[.*lib(?:LLVM|lld|kova_llvm_bridge|keel_llvm_bridge)", trace):
            raise AssertionError("Missing dyld trace or LLVM/LLD loaded during hot build")
        print("PASS direct-strict 89/89, no LLVM/LLD loaded, verify_e2e.py 27/27")


if __name__ == "__main__":
    check()
