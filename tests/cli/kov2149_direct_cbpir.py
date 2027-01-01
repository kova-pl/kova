"""Verify the O2 entry module is byte-identical to the one run by Direct.

The CLI restricts direct-strict to O0. Plain direct at O2 falls back to LLVM.
"""

from pathlib import Path
import subprocess
import sys
import tempfile


def main(compiler):
    source = Path(__file__).resolve().parents[1] / "stage1_conformance" / "kov2149_argument_order.kova"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for backend, level in (("llvm", 2), ("direct-strict", 0)):
            exe = root / backend
            subprocess.run([
                compiler, "build", f"--backend={backend}", f"--opt={level}",
                "--emit-cbpir", str(exe.with_suffix(".pir")), str(source), "-o", str(exe),
            ], check=True)
            subprocess.run([str(exe)], check=True)
        direct = (root / "direct-strict.pir").read_bytes()
        if not direct or direct != (root / "llvm.pir").read_bytes():
            raise SystemExit("O2 CBPIR differs from the entry module exercised by Direct")


if __name__ == "__main__":
    main(sys.argv[1])
