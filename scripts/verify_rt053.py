#!/usr/bin/env python3
"""Run the native RT053 release and sanitizer matrix with a prebuilt compiler."""
import argparse
from contextlib import nullcontext
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run(log, *cmd, allowed=(0,)):
    with log.open("w") as stream:
        result = subprocess.run(cmd, cwd=ROOT, timeout=270, stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode not in allowed:
        print("\n".join(log.read_text(errors="replace").splitlines()[-80:]), file=sys.stderr)
        raise SystemExit(f"Failed {cmd[0]} (exit {result.returncode})")
    return result.returncode


def configure(base, compiler, mode, sanitizer=None, hooks=True):
    flags = ["-DCMAKE_BUILD_TYPE=Release", "-DKOVA_RT053_TESTS=ON",
             f"-DKOVA_RT053_TEST_HOOKS={'ON' if hooks else 'OFF'}",
             f"-DKEEL_PREBUILT_STAGE1_COMPILER={compiler}"]
    for package in ("LLVM", "LLD"):
        path = Path(f"/opt/homebrew/opt/{package.lower()}@23/lib/cmake/{package.lower()}")
        if path.is_dir():
            flags.append(f"-D{package}_DIR={path}")
    if mode != "normal" and (base / "normal").is_dir():
        flags.append(f"-DKEEL_PREBUILT_RUNTIME_CORE_DIR={base / 'normal'}")
    if sanitizer:
        flags.extend([f"-DCMAKE_PROJECT_kova_INCLUDE={ROOT}/cmake/sanitizers/runtime.cmake",
                      f"-DKEEL_RUNTIME_SANITIZER={sanitizer}"])
    run(base / f"{mode}.cfg", "cmake", "-S", ROOT, "-B", base / mode, "-G", "Ninja", *flags)


def verify(base, args):
    base.mkdir(parents=True, exist_ok=True)
    for mode, sanitizer in [("normal", None), ("asan", "address,undefined"), ("tsan", "thread")]:
        build = base / mode
        configure(base, args.compiler, mode, sanitizer)
        run(base / f"{mode}.build", "cmake", "--build", build, "-j", "6", "--target",
            "rt053_all", *([] if sanitizer else ["kova_rt_sys"]))
        if sanitizer:
            manifest = (build / "rt053-coverage-Release.txt").read_text().splitlines()
            for provider in ["rt_latency", "rt_sched_precise", "rt_completion", "rt_sched_fair",
                             "rt_completion_inbox", "rt_stackless_pal"]:
                if not any(line.startswith(f"native:{sanitizer} ") and
                           line.endswith(f"/{provider}.c.o") for line in manifest):
                    raise SystemExit(f"{mode} lacks native coverage of {provider}")
            print(mode, manifest[0])
        log = base / f"{mode}.test"
        run(log, "ctest", "--test-dir", build, "-L", "^rt053$", "--no-tests=error",
            "--output-on-failure")
        report = log.read_text()
        count = re.search(r"100% tests passed, 0 tests failed out of (\d+)", report)
        if not count or int(count[1]) < 31 or "Not Run" in report or "Skipped" in report:
            raise SystemExit(f"Incomplete {mode} suite in {log}")
        print(f"{mode} {count[1]}/{count[1]} passed", flush=True)
    log = base / "herd.log"
    status = run(log, sys.executable, "-B", ROOT / "tests/herd7/rt053/run.py", "--all",
                 "--require-positive-controls", *(["--require-herd7"] if args.require_herd7 else []),
                 allowed=(0, 77))
    print(log.read_text().strip())
    if status == 77:
        print("INCOMPLETE acceptance. Herd7 skipped.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, help="keep logs and builds outside the checkout")
    parser.add_argument("--compiler", type=Path,
                        default=os.getenv("KOVA_STAGE1_COMPILER") or shutil.which("kova"))
    parser.add_argument("--require-herd7", action="store_true")
    args = parser.parse_args()
    if not args.compiler or not args.compiler.is_file():
        parser.error("supply a prebuilt Stage-1 compiler via --compiler or KOVA_STAGE1_COMPILER")
    args.compiler = args.compiler.resolve()
    os.environ.setdefault("KOVA_CGU_JOBS", "2")
    with (nullcontext(args.build_dir) if args.build_dir else tempfile.TemporaryDirectory()) as tmp:
        base = Path(tmp).resolve()
        if ROOT == base or ROOT in base.parents:
            parser.error("choose an out-of-tree build directory")
        verify(base, args)


if __name__ == "__main__":
    main()
