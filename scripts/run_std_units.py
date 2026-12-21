"""Run the native standard-library gate with the just-built Stage-1 compiler."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SUITES = Path(__file__).resolve().parents[1] / "tests/std_units"
TEST_PATTERN = re.compile(r"^\s*@test(?:\s|\(|$)", re.M)
PACKAGE_PATTERN = re.compile(r"^\s*package\s+([^\s]+)", re.M)
MAIN_PATTERN = re.compile(r"^\s*fn\s+main\s*\(", re.M)


def source_info(source):
    text = source.read_text(encoding="utf-8")
    return len(TEST_PATTERN.findall(text)), PACKAGE_PATTERN.search(text), bool(MAIN_PATTERN.search(text))


def suite_jobs():
    grouped = {}
    jobs = []
    for source in sorted(SUITES.rglob("*.kova")):
        expected, package_match, has_main = source_info(source)
        if expected:
            if package_match:
                key = (source.parent, package_match.group(1))
                if key in grouped:
                    grouped[key][1] += expected
                else:
                    job = [source, expected, "test"]
                    grouped[key] = job
                    jobs.append(job)
            else:
                jobs.append([source, expected, "test"])
        elif has_main:
            jobs.append([source, 0, "run"])
    return jobs


def run_suite(job):
    source, expected, mode = job
    relative = source.relative_to(SUITES)
    with tempfile.TemporaryDirectory() as tmp:
        command = [str(Path(sys.argv[1]).resolve()), mode, str(source)]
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
        env = dict(os.environ, KOVA_TEST_PYTHON=sys.executable, KEEL_NO_CACHE="1",
                   TMPDIR=tmp, TEMP=tmp, TMP=tmp)
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=env, encoding="utf-8", errors="replace", timeout=300)
    passed = len(re.findall(r"^\[PASS\] ", result.stdout, re.M)) if mode == "test" else int(result.returncode == 0)
    label = f"{relative} {passed}/{expected} passed" if mode == "test" else f"{relative} {'passed' if passed else 'failed'}"
    print(label, flush=True)
    if result.returncode or (mode == "test" and passed != expected) or re.search(r"^\[SKIP", result.stdout, re.M):
        print(result.stdout, file=sys.stderr, flush=True)
        return False
    return True


def check_closed_pipe(compiler):
    source = SUITES.parent / "fixtures/stdio/closed_pipe.kova"
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "closed_pipe"
        subprocess.run([compiler, "build", source, "-o", binary], check=True, timeout=300)
        # Close the only reader before spawn. Popen restores SIGPIPE to default.
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
            subprocess.run([binary], stdout=pipe, stderr=pipe, check=True, timeout=10)
    print("stdio/closed_pipe 1/1 passed", flush=True)


if __name__ == "__main__":
    jobs = suite_jobs()
    if not jobs:
        sys.exit("No std_units suites found")
    with ThreadPoolExecutor(max_workers=3) as workers:
        results = list(workers.map(run_suite, jobs))
    if os.name == "posix":
        check_closed_pipe(sys.argv[1])
    sys.exit(0 if all(results) else 1)
