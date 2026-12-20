"""Native gates for scripts/model-ui-owner, verify-ui-owner-race and verify-ui-reentry."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OWNER = ROOT / "x/ui/owner/owner.kova"
PASS = {
    "cancel": [],
    "owner": [],
    "binding": ["stale", "first", "invalidated", "closing", "second"],
    "local": [],
    "reject": [],
    "worker": ["remounted", "worker cleanup", "retired 20", "retired 44", "retired 43"],
    "reentry": ["retained nested write"],
}
FAIL = {
    "disconnect": r"E0729.*disconnect",
    "invalid": r"E0(?:905|210).*Send",
    "lent": r"E0(?:912|712|707).*(?:borrow|view|escape|manager)",
}


def run(args, cwd, env, status=0):
    result = subprocess.run(args, cwd=cwd, env=env, timeout=150, text=True, capture_output=True)
    if result.returncode != status:
        raise RuntimeError(f"{args} exited {result.returncode}, expected {status}\n"
                           f"{result.stdout[:1400]}\n{result.stderr[:1400]}")
    return result.stdout, result.stderr


def reject(cli, source, expected, work, env):
    evidence = {}
    for phase in ("check", "build"):
        args = [cli, phase, source, "--format=json"]
        if phase == "build":
            args += ["--opt=0", "--backend=llvm", "-o", work / "unexpected"]
        stdout, stderr = run(args, work, env, 1)
        data = json.loads(stdout or stderr)
        diagnostics = data["targets"][0]["diagnostics"] if phase == "check" else data["diagnostics"]
        errors = [d for d in diagnostics if d["severity"] == "error"]
        if not errors or any(d["code"].startswith("E01") for d in errors):
            raise AssertionError(errors)
        hits = [d for d in errors if re.search(expected, d["code"] + " " + d["message"], re.I)
                and Path(d["file"]).name in (source.name, OWNER.name)]
        if not hits:
            raise AssertionError(errors)
        evidence[phase] = [{k: d[k] for k in ("code", "line", "col")} for d in hits]
    return evidence


def stress_workers(cli, work, env):
    binary = work / "worker-o2"
    run([cli, "build", HERE / "worker.kova", "--opt=2", "--backend=llvm", "-o", binary], work, env)
    for index in range(100):
        stdout, stderr = run([binary], work, env)
        if stdout.splitlines() != PASS["worker"] or stderr:
            raise AssertionError((index, stdout, stderr))
    return {"runs": 100, "opt": 2, "binary": hashlib.sha256(binary.read_bytes()).hexdigest(),
            "stdout": PASS["worker"]}


def mutate(cli, work, env):
    # Compile the control and mutation under identical local import resolution.
    # No changes to the source tree or globally installed compiler.
    source = work / "main.kova"
    source.write_text((HERE / "reentry.kova").read_text())
    module = work / OWNER.relative_to(ROOT)
    module.parent.mkdir(parents=True)
    for tree in ("std", "core", "runtime"):
        shutil.copytree(ROOT / tree, work / tree)
    env = dict(env, KEEL_SOURCE_ROOT=str(work), KEEL_INSTALLED_ROOT=str(work),
               KEEL_STD_DIR=str(work / "std"), KOVA_STD_DIR=str(work / "std"))
    build = work / "build"
    build.mkdir()
    for filename in ("libkeel_rt.a", "libkova_rt_core.a", "libkeel_crypto_rt.a", "keel_backend_libs.rsp",
                     "libkeel_llvm_bridge.dylib", "libkeel_llvm_bridge.so", "keel_llvm_bridge.dll"):
        library = cli.with_name(filename)
        if library.exists():
            shutil.copy2(library, build / filename)
    cli = Path(shutil.copy2(cli, build / cli.name))
    template = OWNER.read_text()
    validation = "slot[0].version == frame.version && "
    if template.count(validation) != 1:
        raise AssertionError("expected one post-callback version check")
    trace = {}
    for name, text, code, expected in (
        ("control", template, 0, "retained nested write"),
        ("mutant", template.replace(validation, ""), 9, "stale overwrite"),
    ):
        module.write_text(text)
        binary = work / name
        run([cli, "build", source, "--opt=0", "--backend=llvm", "-o", binary], work, env)
        stdout, stderr = run([binary], work, env, code)
        if stdout.splitlines() != [expected] or stderr:
            raise AssertionError((name, stdout, stderr))
        trace[name] = {"exit": code, "stdout": stdout.strip()}
    return trace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    cli = args.compiler.resolve(strict=True)
    report = {"compiler": hashlib.sha256(cli.read_bytes()).hexdigest(),
              "owner": hashlib.sha256(OWNER.read_bytes()).hexdigest(), "results": {}}
    with tempfile.TemporaryDirectory(prefix="kova-owner-") as name:
        work = Path(name)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
        env.update(KEEL_INSTALLED_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                   KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
                   KEEL_GLOBAL_CACHE_DIR=str(work / "cache"), KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0")
        for key, expected in PASS.items():
            source = HERE / f"{key}.kova"
            run([cli, "check", source, "--format=json"], work, env)
            stdout, stderr = run([cli, "run", source, "--sanitize=mem"], work, env)
            if stdout.splitlines() != expected or stderr:
                raise AssertionError((key, stdout, stderr))
            report["results"][key] = {"check": 0, "run_mem": 0, "stdout": expected}
            print("PASS", key, flush=True)
        for key, expected in FAIL.items():
            report["results"][key] = reject(cli, HERE / f"{key}.kova", expected, work, env)
            print("PASS rejection", key, flush=True)
        report["results"]["worker_o2"] = stress_workers(cli, work, env)
        print("PASS 100 optimized worker runs", flush=True)
        report["results"]["mutation"] = mutate(cli, work, env)
        print("PASS reentry mutation", flush=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
