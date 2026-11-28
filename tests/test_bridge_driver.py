import os
from pathlib import Path
import subprocess
import sys
import tempfile


compiler = Path(sys.argv[1]).resolve()


def run(*args, cwd, env):
    result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True)
    if result.returncode:
        raise AssertionError(f"{args}: exit {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout.strip()


with tempfile.TemporaryDirectory(prefix="kovar-bridge-test-") as tmp:
    root = Path(tmp).resolve()
    env = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("KOVAR_", "KEEL_"))
    }
    env.update({
        "KOVAR_LOCAL_CACHE_DIR": str(root / "local"),
        "KOVAR_HOT_CACHE_DIR": str(root / "hot"),
        "KOVAR_SCRATCH_DIR": str(root / "scratch"),
    })
    project = root / "project with spaces"
    src = project / "src"
    src.mkdir(parents=True)
    (project / "kovar.mod").write_text('.{ name: "sample" }\n', encoding="utf-8")
    (src / "main.kova").write_text(
        'package sample\nimport dep\nfn main() -> i64 { println(message()); return 0 }\n',
        encoding="utf-8",
    )
    dependency = src / "dep.keel"
    dependency.write_text('package sample\nfn message() -> String { return "first" }\n', encoding="utf-8")
    assert run(compiler, "run", project, cwd=root, env=env) == "first"

    output = project / "kovar-out" / "bin" / ("sample.exe" if os.name == "nt" else "sample")
    build = (compiler, "build", project, "--stage1-build")
    assert "0 hit(s), 1 miss(es)" in run(*build, cwd=root, env=env)
    assert run(output, cwd=root, env=env) == "first"
    output.unlink()
    assert "1 hit(s), 0 miss(es)" in run(*build, cwd=root, env=env)
    assert run(output, cwd=root, env=env) == "first"

    dependency.write_text('package sample\nfn message() -> String { return "second" }\n', encoding="utf-8")
    assert "0 hit(s), 1 miss(es)" in run(*build, cwd=root, env=env)
    assert run(output, cwd=root, env=env) == "second"
