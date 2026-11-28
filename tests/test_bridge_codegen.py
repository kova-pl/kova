import os
from pathlib import Path
import subprocess
import sys
import tempfile


compiler, oracle, response = (Path(arg).resolve() for arg in sys.argv[1:])
source = Path(__file__).resolve().parents[1] / "stage1" / "bridge_codegen_oracle_test.keel"
suffix = ".exe" if os.name == "nt" else ""


with tempfile.TemporaryDirectory(prefix="keel-bridge-oracle-") as tmp:
    work = Path(tmp)
    env = dict(os.environ, KEEL_BACKEND_RSP=str(response), KEEL_SCRATCH_DIR=str(work / "scratch"))

    def run(*args):
        result = subprocess.run(args, cwd=work, env=env, text=True, capture_output=True)
        if result.returncode:
            raise AssertionError(f"{args}: exit {result.returncode}\n{result.stdout}{result.stderr}")
        return result.stdout

    generate = work / ("generate" + suffix)
    run(compiler, "build", source, "--self-link", "--opt=0", "--verify-llvm", "-o", generate)
    run(generate)
    whole_module = run(work / ("typed" + suffix))
    shards = run(work / ("sharded" + suffix))
    for opt in ("--opt=0", "--release"):
        legacy = work / ("legacy" + suffix)
        run(oracle, work / "oracle.kir", legacy, opt)
        assert run(legacy) == whole_module == shards == "BCD", (opt, whole_module, shards)
        print(f"PASS typed module, two CGUs, and legacy oracle ({opt})")
