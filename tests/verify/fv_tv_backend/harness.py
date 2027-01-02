"""Keep all compiler outputs, caches and diagnostics outside the source tree."""

import os
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def read(path):
    with path.open(encoding="utf-8", newline="\n") as stream:
        return stream.read()


def build(work, source, output, *flags):
    compile_source(work, source, "build", *flags, "-o", output)


def compile_source(work, source, command, *flags):
    compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
    src = work / "probe.kova"
    src.write_text(source, encoding="utf-8", newline="\n")
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))
    direct = "--backend=direct" in flags
    env["KOVA_DEBUG_BACKEND"] = "direct-strict" if direct else ""
    env["KOVA_DIRECT_TRACE"] = "1" if direct else "0"
    cmd = [compiler, command, *flags, "--global-cache-dir", work / "cache", src]
    log = work / "build.log"
    with log.open("wb") as stream:
        result = subprocess.run(cmd, cwd=work, env=env, timeout=270,
                                stdout=stream, stderr=subprocess.STDOUT)
    if direct and not result.returncode:
        trace = read(log)
        if "backend=direct-" not in trace or " fallback " in trace:
            raise AssertionError(f"no confirmed direct emission: {trace[-2000:]}")
    if result.returncode:
        raise AssertionError(f"{cmd} failed\n" + "\n".join(read(log).splitlines()[-80:]))


def emit(source):
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "probe.ll"
        build(Path(tmp), source, output, "--backend=llvm", "--emit-llvm", "--verify-llvm")
        return read(output)


def run(work, exe, cases=()):
    log = work / "run.log"
    with log.open("wb") as stream:
        result = subprocess.run([exe], cwd=work, stdout=stream, stderr=subprocess.STDOUT,
                                timeout=270)
    code = result.returncode
    if code:
        failed = cases[code - 1] if 0 < code <= len(cases) else "abnormal termination"
        raise AssertionError(f"{exe.name} exit {code}: {failed}\n" + read(log)[-2000:])
