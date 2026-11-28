import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


compiler = Path(sys.argv[1]).resolve()
response = Path(sys.argv[2]).resolve()
source = Path(__file__).resolve().parents[1] / "stage1" / "build_bridge_test.keel"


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
        "KOVAR_SHARED_ARCHIVE_DIR": str(root / "shared"),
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
    standalone = root / "isolated" / compiler.name
    standalone.parent.mkdir()
    shutil.copy2(compiler, standalone)
    isolated_env = dict(env)
    isolated_env["PATH"] = os.pathsep.join(
        path for path in env.get("PATH", os.defpath).split(os.pathsep)
        if not shutil.which("keelc", path=path)
    )
    assert not shutil.which("keelc", path=isolated_env["PATH"])
    assert run(standalone, "run", project, cwd=root, env=isolated_env) == "first"
    program = root / ("sample.exe" if os.name == "nt" else "sample")
    run(standalone, "build", project, "-o", program, cwd=root, env=isolated_env)
    assert run(program, cwd=root, env=isolated_env) == "first"
    suite = project / "tests"
    suite.mkdir()
    (suite / "standalone_test.kova").write_text(
        'package sample\ntest "standalone" { assert_eq(2 + 2, 4) }\n', encoding="utf-8",
    )
    assert "standalone" in run(standalone, "test", project, cwd=root, env=isolated_env)
    legacy = root / "legacy"
    (legacy / "src").mkdir(parents=True)
    (legacy / "keel.mod").write_text('{ name: "legacy", version: "0.2.0" }\n', encoding="utf-8")
    (legacy / "src" / "main.keel").write_text('fn main() { println("legacy") }\n', encoding="utf-8")
    assert run(standalone, "run", legacy, cwd=root, env=isolated_env) == "legacy"

    output = project / "kovar-out" / "bin" / ("sample.exe" if os.name == "nt" else "sample")
    build = (standalone, "build", project, "--stage1-build")
    assert "0 hit(s), 1 miss(es)" in run(*build, cwd=root, env=isolated_env)
    assert run(output, cwd=root, env=env) == "first"
    output.unlink()
    assert "1 hit(s), 0 miss(es)" in run(*build, cwd=root, env=isolated_env)
    assert run(output, cwd=root, env=env) == "first"

    dependency.write_text('package sample\nfn message() -> String { return "second" }\n', encoding="utf-8")
    assert "0 hit(s), 1 miss(es)" in run(*build, cwd=root, env=isolated_env)
    assert run(output, cwd=root, env=env) == "second"

    # Exercise the build libraries against the action cache populated above.
    dependency = root / "dependency"
    dependency.mkdir()
    (dependency / "kovar.mod").write_text('.{ name: "dependency" }\n', encoding="utf-8")
    suffix = ".exe" if os.name == "nt" else ""
    companion = compiler.with_name("keelc" + suffix)
    build_test = root / ("build-modules" + suffix)
    build_env = dict(env, KEEL_BACKEND_RSP=str(response))
    run(companion, "build", source, "--opt=0", "--self-link", "-o", build_test, cwd=root, env=build_env)
    run(build_test, cwd=root, env=env)
