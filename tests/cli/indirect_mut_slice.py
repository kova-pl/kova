"""Check the LLVM signature even on hosts that pass both forms in registers."""

from pathlib import Path
import re
import subprocess
import sys


compiler = sys.argv[1]
source = Path(__file__).resolve().parents[1] / "stage1_conformance/indirect_mut_slice.kova"
subprocess.run([compiler, "run", "--backend=llvm", "--opt=0", source], check=True)
ir = subprocess.check_output(
    [compiler, "check", "--emit-llvm", "--opt=0", source], text=True)
aggregate = r"\{ ptr, i(?:32|64) \}"
if not re.search(r"define .*void @\w*__update\(" + aggregate, ir):
    raise SystemExit("public update must receive an aggregate slice")
if not re.search(r"call void %\S+\(" + aggregate, ir):
    raise SystemExit("indirect call must pass an aggregate slice")
