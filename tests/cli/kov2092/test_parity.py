"""Compare verified entry CBPIR and exact event traces across native backends."""

from difflib import unified_diff
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
           KOVA_CLEANUP_VERIFY="1", KOVA_NO_CACHE="1", KEEL_NO_CACHE="1")


def run(*args, reject=False):
    proc = subprocess.run(args, cwd=ROOT, env=ENV, text=True, capture_output=True,
                          timeout=180)
    if reject:
        if proc.returncode <= 0 or "[E0208]" not in proc.stderr or "`file`" not in proc.stderr:
            raise AssertionError(f"expected moved file rejection: {proc}")
    elif proc.returncode:
        raise AssertionError(f"{args}: exit {proc.returncode}\n{proc.stdout}{proc.stderr}")
    return proc.stdout.splitlines()


def verify(compiler, case, tmp):
    # Stage sources separately so package discovery cannot combine main
    # declarations or let one negative fixture satisfy the other.
    def stage(name):
        path = tmp / name / "main.kova"
        path.parent.mkdir()
        path.write_bytes((HERE / (name + ".kova")).read_bytes())
        return path

    src = stage(case)
    negatives = [stage("reuse"), stage("reuse_fail")] if case == "transfer" else []
    expected = (HERE / (case + ".trace")).read_text().splitlines()
    pir = tmp / "entry.cbpir"
    modes = [("llvm", 0), ("llvm", 2)]
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        modes.append(("direct-strict", 0))
    else:
        print("Direct skipped outside macOS arm64")
    print("Wasm skipped (no Wasm runner in this native matrix)")
    reference = None
    for backend, opt in modes:
        flags = [f"--backend={backend}", f"--opt={opt}"]
        for negative in negatives:
            run(compiler, "check", *flags, negative, reject=True)
        exe = tmp / f"{backend}-{opt}"
        for action in ("check", "build"):
            pir.unlink(missing_ok=True)
            output = ["-o", exe] if action == "build" else []
            run(compiler, action, *flags, "--emit-cbpir", pir, src, *output)
            blob = pir.read_bytes()
            if reference is None:
                reference = blob
            if not blob.startswith(b"CBPR") or blob != reference:
                raise AssertionError(f"{case} {action} {flags}: CBPIR mismatch")
        actual = run(exe)
        if actual != expected:
            raise AssertionError("\n".join(unified_diff(expected, actual, "expected",
                                                       str(exe), lineterm="")))
        print(case, *flags, "verified", len(actual), "events")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="kov2092-") as directory:
        verify(sys.argv[1], sys.argv[2], Path(directory))
