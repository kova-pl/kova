"""Run the native standard-library gate with the just-built Stage-1 compiler."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SUITES = Path(__file__).resolve().parents[1] / "tests/std_units"


def run_suite(source):
    relative = source.relative_to(SUITES)
    expected = len(re.findall(r"^\s*@test\(", source.read_text(encoding="utf-8"), re.M))
    if not expected:
        raise ValueError(f"No tests declared in {relative}")
    with tempfile.TemporaryDirectory() as tmp:
        command = [str(Path(sys.argv[1]).resolve()), "test", str(source)]
        if relative.as_posix() == "signal/signal_test.kova":
            fixture = str(source.with_name("process_signals.c"))
            if os.name == "nt":
                obj = str(Path(tmp) / "signals.obj")
                compile_cmd = ["cl", "/nologo", "/c", fixture, "/Fo" + obj]
            else:
                obj = str(Path(tmp) / "signals.o")
                compile_cmd = [os.environ.get("CC", "cc"), "-std=c11", "-c", fixture, "-o", obj]
            subprocess.run(compile_cmd, check=True, timeout=240)
            command.append("--link-lib=" + obj)
        env = dict(os.environ, KOVA_TEST_PYTHON=sys.executable, TMPDIR=tmp, TEMP=tmp, TMP=tmp)
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=env, encoding="utf-8", errors="replace", timeout=300)
    passed = len(re.findall(r"^\[PASS\] ", result.stdout, re.M))
    print(f"{relative} {passed}/{expected} passed", flush=True)
    if result.returncode or passed != expected or re.search(r"^\[SKIP", result.stdout, re.M):
        print(result.stdout, file=sys.stderr, flush=True)
        return False
    return True


if __name__ == "__main__":
    sources = sorted(SUITES.rglob("*.kova"))
    if not sources:
        sys.exit("No std_units suites found")
    with ThreadPoolExecutor(max_workers=3) as workers:
        results = list(workers.map(run_suite, sources))
    sys.exit(0 if all(results) else 1)
