"""Require stackless timer cancellation followed by a real suspended cleanup."""
import argparse
import json
import os
from pathlib import Path
import re
import tempfile

from run import MODES, analyze, compile_case, digest, execute, require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    compiler = args.compiler.resolve(strict=True)
    args.report.mkdir(exist_ok=True, parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
    late_report = args.report / "late"
    late_report.mkdir(exist_ok=True)
    summary = dict(compiler=digest(compiler), runs=[], complete=False)
    report = args.report / "cleanup.json"
    report.write_text(json.dumps(summary))
    with tempfile.TemporaryDirectory(prefix="kova-cleanup-") as name:
        folder = Path(name)
        env.update(KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0", KEEL_GLOBAL_CACHE_DIR=str(folder / "cache"))
        for opt in (0, 2):
            binary = compile_case(compiler, "cleanup", opt, folder, env)
            for mode in MODES:
                result = execute(binary, env, mode, args.report, trace=True)
                match = re.fullmatch(
                    r"owner ([1-9][0-9]*)\ncancel requested\ncanceled\ncleaning\ncleaned\n"
                    r"last read\nvoid canceled\nparent cleaned\ndrained\n", result.stdout)
                require(match, (mode, result.stdout))
                run = analyze(result.stderr, int(match[1]), mode, tasks=1, cancel=True, cleanup=True)
                summary["runs"].append(dict(opt=opt, mode=mode, binary=digest(binary), **run))
                late = execute(binary, dict(env, KOVA_TEST_LATE="1"), mode, late_report, trace=True)
                match = re.fullmatch(
                    r"owner ([1-9][0-9]*)\ncleaning\ncancel requested\ncleaned\ndrained\n", late.stdout)
                require(match, (mode, late.stdout))
                late_run = analyze(late.stderr, int(match[1]), mode, tasks=1, cancel=True)
                summary["runs"][-1]["late"] = late_run
                print("PASS", opt, mode, run["resumes"], late_run["resumes"], flush=True)
    summary["complete"] = True
    report.write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
