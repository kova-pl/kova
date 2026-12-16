"""macOS exit-time malloc audit for the native compiler, not emitted programs.

Run (ulimit -s 32768; python3 tests/tooling/probe_cli_leaks.py build/kova --report build/leaks)
and add --self-link to include a full compiler build. This measures allocations
unreachable at process exit. It does not measure persistent LSP growth, peak
RSS, reachable caches, or allocations in other processes (including workers).
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
LEAKS = Path("/usr/bin/leaks")
TOTALS = re.compile(r"^Process \d+: (\d+) leaks? for (\d+) total leaked bytes\.$", re.M)


def probe(compiler, report, work, name, args, *, cache=False, output=None):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("KOVA_", "KEEL_", "MallocStackLogging"))}
    env.update(KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
               KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"),
               KEEL_GLOBAL_CACHE_DIR=str(work / "global"),
               KEEL_LOCAL_CACHE_DIR=str(work / "local"),
               KEEL_NO_CACHE=str(int(not cache)), KEEL_NOOP_FASTPATH="0",
               KEEL_CGU_CACHE=str(int(cache)), KEEL_FRONTEND_CACHE=str(int(cache)),
               KEEL_CGU_COUNT="4", KEEL_CGU_JOBS="1", KOVA_STAGE_MEM_TRACE="1")
    # The full compiler build has a large transient allocation volume. Keep
    # stack logging for the smaller reproductions where we need call sites.
    if "--self-link" not in args:
        env["MallocStackLogging"] = "1"
    command = [LEAKS, "--noContent", "-q", "--atExit", "--", compiler, *args]
    if output is not None:
        command.extend(["-o", output])
    log = report / f"{name}.log"
    with log.open("wb") as fd:
        result = subprocess.run(command, cwd=ROOT, env=env, stdout=fd,
                                stderr=subprocess.STDOUT, timeout=1800)
    text = log.read_text(errors="replace")
    totals = TOTALS.findall(text)
    if len(totals) != 1 or result.returncode not in (0, 1):
        raise RuntimeError(f"{name}: missing or failed leaks scan, see {log}")
    count, size = map(int, totals[0])
    records = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
    # --atExit returns the detector status, even for an unsuccessful
    # compiler command. Check actual compiler records, not just exit codes.
    if name == "rejected-check":
        ok = any(row.get("failed") == 1 and diag["code"] == "E0912"
                 for row in records for target in row.get("targets", [])
                 for diag in target["diagnostics"])
    elif args[0] == "test":
        ok = all(f"[PASS] test_case{i}" in text for i in (1, 2)) and "[FAIL]" not in text
    elif args[0] == "check":
        ok = any(row.get("command") == "check" and row.get("passed") == 1
                 and row.get("failed") == 0 for row in records)
    elif args[0] == "build":
        ok = output.is_file() and any(row.get("error_count") == 0 for row in records)
    else:
        ok = "stage1 self-hosted" in text
    if not ok or result.returncode != int(count > 0):
        raise RuntimeError(f"{name}: compiler or detector failed, see {log}")
    if "--self-link" in args:
        linked = subprocess.check_output([output, "--version"], env=env, text=True, timeout=30)
        if "stage1 self-hosted" not in linked:
            raise RuntimeError(f"{name}: invalid self-linked executable")
    print(f"{name}: {count} leaks, {size} bytes", flush=True)
    return dict(name=name, leaks=count, bytes=size, log=log.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--self-link", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin" or not LEAKS.is_file():
        parser.error("requires macOS /usr/bin/leaks")
    compiler = args.compiler.resolve(strict=True)
    args.report.mkdir(parents=True, exist_ok=True)
    summary = args.report / "summary.json"
    rows = []
    data = dict(compiler=str(compiler), sha256=hashlib.sha256(compiler.read_bytes()).hexdigest(),
                complete=False, cases=rows)

    def save():
        summary.write_text(json.dumps(data, indent=2) + "\n")

    save()
    with tempfile.TemporaryDirectory(prefix="kova-leaks-") as workdir:
        work = Path(workdir)

        def audit(name, command, cache=False):
            output = work / name if command[0] == "build" else None
            rows.append(probe(compiler, args.report, work, name, command,
                              cache=cache, output=output))
            save()

        audit("version", ["--version"])
        audit("rejected-check", ["check", "tests/conformance/coro_borrow_ifexpr.kova",
                                 "--format=json"])
        for name, source, cache in (("hello", "examples/hello.kova", False),
                                    ("worker", "tests/v051_owner/worker.kova", False),
                                    ("cache-first", "examples/hello.kova", True),
                                    ("cache-repeat", "examples/hello.kova", True)):
            audit(name + "-check", ["check", source, "--format=json"], cache)
            audit(name + "-build", ["build", source, "--format=json", "--opt=0"], cache)
        # Two input files exercise host_test_batch_sources, including the
        # successful read path that used to leak a C allocation per file.
        project = work / "batch"
        (project / "tests").mkdir(parents=True)
        (project / "mod.kova").write_text('Mod {name: "probe", version: "0.1.0"}\n')
        for i in (1, 2):
            (project / "tests" / f"c{i}_test.kova").write_text(
                f"package probe{i}\n@test\nfn test_case{i}() {{ assert(true) }}\n")
        audit("batch-test", ["test", project])
        if args.self_link:
            audit("self-link", ["build", "compiler/kova_s1.kova", "--format=json",
                                "--opt=0", "--self-link", "--timings"])
    data["complete"] = True
    save()
    return int(any(row["leaks"] for row in rows))


if __name__ == "__main__":
    sys.exit(main())
