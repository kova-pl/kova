"""Run the verifier harness and the public coroutine regression cases."""

import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FIXTURES = ROOT / "tests" / "conformance"


def run(*args, expected=0, env=None, timeout=240):
    result = subprocess.run(args, env=env, text=True, capture_output=True, timeout=timeout)
    if result.returncode != expected:
        tail = "\n".join((result.stdout + result.stderr).splitlines()[-80:])
        raise AssertionError(f"{args} exited with {result.returncode}\n{tail}")
    return result


def harness(compiler, work):
    sources = work / "sources"
    run(sys.executable, ROOT / "tests" / "stage_stage1_test_harness.py", sources, HERE / "harness.keel")
    env = os.environ.copy()
    env.update(KEEL_SOURCE_ROOT=str(sources), KEEL_INSTALLED_ROOT=str(sources),
               KEEL_STD_DIR=str(sources / "std"), KOVA_STD_DIR=str(sources / "std"),
               KEEL_CGU_COUNT="2", KEEL_CGU_JOBS="1")
    exe = work / ("verifier.exe" if os.name == "nt" else "verifier")
    run(compiler, "build", sources / "compiler" / "harness.keel", "--self-link", "--opt=0", "-o", exe,
        env=env, timeout=600)
    run(exe, HERE)


def public(compiler, work, opt):
    env = os.environ.copy()
    env.update(KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"),
               KEEL_CGU_COUNT="1")
    flags = (f"-O{opt}", "--coro-mode=stackless")
    exe = work / ("program.exe" if os.name == "nt" else "program")
    source = FIXTURES / "coro_dual_entry.keel"
    run(compiler, "build", source, *flags, "--verify-llvm", "-o", exe, env=env)
    assert run(exe).stdout.splitlines() == ["cleanup", "cleanup"]
    ir = run(compiler, "check", source, *flags, "--verify-llvm", "--emit-llvm", env=env).stdout
    assert re.search(r"^define .* @keel_fn_shared\(", ir, re.M), "missing native shared entry"
    assert re.search(r"^define .* @keel_fn_shared\.sl\(", ir, re.M), "missing resumable shared entry"
    assert "@keel_fn_leaf.sl" not in ir, "NoSuspend leaf acquired a coroutine entry"
    run(compiler, "build", FIXTURES / "coro_dual_entry_borrow_before.keel",
        *flags, "--verify-llvm", "-o", exe, env=env)
    run(exe)
    for fixture in ("coro_dual_entry_borrow_live.keel", "coro_dual_entry_arena_live.keel",
                    "coro_dual_entry_view_live.keel"):
        source = FIXTURES / fixture
        result = run(compiler, "build", source, *flags, "-o", exe, expected=1, env=env)
        assert "short-lived borrow or Arena view is live across a suspension point" in result.stderr, result.stderr


if __name__ == "__main__":
    command, compiler = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix="keel-coro-verifier-") as directory:
        work = Path(directory)
        if command == "harness":
            harness(compiler, work)
        else:
            public(compiler, work, command)
