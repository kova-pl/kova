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

    def run(*args, environment=env):
        result = subprocess.run(args, cwd=work, env=environment, text=True, capture_output=True)
        if result.returncode:
            raise AssertionError(f"{args}: exit {result.returncode}\n{result.stdout}{result.stderr}")
        return result.stdout

    generate = work / ("generate" + suffix)
    run(compiler, "build", source, "--self-link", "--opt=0", "--verify-llvm", "-o", generate)
    empty_path = work / "empty-path"
    empty_path.mkdir()
    worker = work / ("keel-llvm-compile-worker" + suffix)
    worker.write_bytes(b"invalid executable\n")
    worker.chmod(0o755)
    run(generate, environment=dict(env, PATH=str(empty_path)))
    whole_module = run(work / ("typed" + suffix))
    shards = run(work / ("sharded" + suffix))
    seed = (work / "portable.ll").read_text(encoding="utf-8")
    assert seed.startswith('source_filename = "stage1_seed.kova"\n')
    assert not any(marker in seed for marker in ("target triple", "target datalayout", "/bootstrap/host-only/"))
    assert 'declare i64 @"kovar_argc"()' in seed
    assert 'define i32 @"main"()' in seed
    portable = run(work / ("portable" + suffix))
    for opt in ("--opt=0", "--release"):
        legacy = work / ("legacy" + suffix)
        run(oracle, work / "oracle.kir", legacy, opt)
        assert run(legacy) == whole_module == shards == portable == "BCD", (opt, whole_module, shards, portable)
        print(f"PASS typed module, two CGUs, portable IR, and legacy oracle ({opt})")
