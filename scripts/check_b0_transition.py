"""G-B0 transition gate. Run before publishing a transition seed.

Supply independently built stage compilers and put the matching LLVM tools
and Alive2's alive-tv on PATH. This check never modifies bootstrap artifacts.
"""

import argparse
import filecmp
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PROBE = "kova_fn_affine_drop_probe"


def run(*args, env=None):
    result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True,
                            text=True, timeout=295)
    if result.returncode:
        raise RuntimeError("\n".join((result.stdout + result.stderr).splitlines()[-80:]))
    return result.stdout


def check_stage(compiler, output):
    env = dict(os.environ, KOVA=str(compiler), KEEL_FRONTEND_CACHE="0",
               KEEL_CGU_JOBS="2")
    run(sys.executable, "-m", "unittest", "tests.migrated_l3.test_affine_drop", env=env)
    run(compiler, "check", "compiler/kova_s1.kova", f"--emit-cbpir={output}", env=env)
    with output.open("rb") as stream:
        if stream.read(4) != b"KIR ":
            raise RuntimeError(f"{compiler} did not emit compiler KIR")


def check_drop_ir(compiler, work):
    ir = run(compiler, "check", "tests/fixtures/affine_drop_gate.kova", "--emit-llvm", "-O0")
    source = work / "probe.ll"
    source.write_text(ir)
    optimized = work / "optimized.ll"
    run("opt", "-S", "-passes=default<O2>", source, "-o", optimized)
    target = work / "target.ll"
    run("llvm-extract", "-S", f"--func={PROBE}", optimized, "-o", target)

    # The specification is independent of the compiler's live flags and loop
    # lowering. On a move the left owner is consumed before scope exit.
    reference = work / "reference.ll"
    layout = "\n".join(line for line in ir.splitlines() if line.startswith("target "))
    reference.write_text(layout + f"""
declare void @observe_drop(i64)
define void @{PROBE}(i64 %left, i64 %right, i1 %take) nounwind {{
  %a = select i1 %take, i64 %left, i64 %right
  %b = select i1 %take, i64 %right, i64 %left
  call void @observe_drop(i64 %a) nounwind
  call void @observe_drop(i64 %b) nounwind
  ret void
}}
""")
    report = run("alive-tv", reference, target)
    if not re.search(r"\b1 correct transformations?\b", report) or re.search(
        r"\b[1-9]\d* (?:incorrect transformations?|failed-to-prove|Alive2 errors?)", report
    ):
        raise RuntimeError(f"missing or unsuccessful Alive2 proof\n{report}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage1", required=True, type=Path)
    parser.add_argument("--stage2", required=True, type=Path)
    args = parser.parse_args()
    first, second = args.stage1.resolve(), args.stage2.resolve()
    if first.samefile(second):
        raise RuntimeError("supply distinct Stage 1 and Stage 2 executables")
    for tool in ("opt", "llvm-extract", "alive-tv"):
        if not shutil.which(tool):
            raise RuntimeError(f"missing {tool} on PATH")
    with tempfile.TemporaryDirectory(prefix="g-b0-") as directory:
        work = Path(directory)
        stage1, stage2 = work / "stage1.kir", work / "stage2.kir"
        check_stage(first, stage1)
        check_stage(second, stage2)
        if not filecmp.cmp(stage1, stage2, shallow=False):
            raise RuntimeError("Stage 1 and Stage 2 emitted different compiler KIR")
        check_drop_ir(second, work)
    print("G-B0 passed (affine cleanup, compiler KIR parity, Alive2)")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        sys.exit(f"G-B0 blocked by {error}")
