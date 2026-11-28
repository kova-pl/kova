import os
from pathlib import Path
import subprocess
import sys
import tempfile


compiler = Path(sys.argv[1]).resolve()
fixtures = Path(__file__).resolve().parent / "stage1_conformance"
suffix = ".exe" if os.name == "nt" else ""


def run(*args, cwd):
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True)
    if result.returncode:
        raise AssertionError(f"{args}: exit {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout


with tempfile.TemporaryDirectory(prefix="keel-bridge-catch-") as tmp:
    work = Path(tmp)
    for case in ("s1_pos_catch_match_resilience", "s1_pos_catch_match_island"):
        source = fixtures / (case + ".keel")
        expectation = source.with_suffix(".stdout")
        expected = expectation.read_text(encoding="utf-8") if expectation.exists() else ""
        for opt in ("--opt=0", "--release"):
            for linker in ("lld", "stage1"):
                output = work / (linker + suffix)
                run(compiler, "build", source, "-o", output, opt,
                    "--linkage=static", f"--linker={linker}", "--verify-llvm", cwd=work)
                assert run(output, cwd=work) == expected, (case, opt, linker)
            print(f"PASS {case} {opt} (legacy and Stage-1 link)")
