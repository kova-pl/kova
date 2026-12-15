"""Run the verifier harness and the public coroutine regression cases."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FIXTURES = ROOT / "tests" / "conformance"


def run(*args, expected=0, env=None, cwd=None, timeout=240):
    result = subprocess.run(args, env=env, cwd=cwd, text=True, capture_output=True, timeout=timeout)
    if result.returncode != expected:
        tail = "\n".join((result.stdout + result.stderr).splitlines()[-80:])
        raise AssertionError(f"{args} exited with {result.returncode}\n{tail}")
    return result


def harness(compiler, work, opt):
    launch = ()
    if os.name == "posix":
        import resource

        # The O0 compiler needs extra stack while lowering the staged sources.
        soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
        stack = 32 * 1024 * 1024
        if hard != resource.RLIM_INFINITY:
            stack = min(stack, hard)
        if soft != resource.RLIM_INFINITY and soft < stack:
            launch = ("/bin/sh", "-c", 'ulimit -S -s "$1" || exit\nshift\nexec "$@"',
                      "sh", str(stack // 1024))
    sources = work / "sources"
    compiler = Path(compiler)
    run(sys.executable, ROOT / "tests" / "stage_stage1_test_harness.py",
        "--stage1-compiler", compiler, sources, HERE / "harness.kova")
    env = os.environ.copy()
    staged_compiler = sources / "bin" / compiler.name
    env.update(KEEL_SOURCE_ROOT=str(sources), KEEL_INSTALLED_ROOT=str(sources),
               KEEL_STD_DIR=str(sources / "std"), KOVA_STD_DIR=str(sources / "std"))
    # Keep the low-memory defaults unless the runner supplies its own budget.
    env.setdefault("KEEL_CGU_COUNT", "2")
    env.setdefault("KEEL_CGU_JOBS", "1")
    exe = work / ("verifier.exe" if os.name == "nt" else "verifier")
    run(*launch, staged_compiler, "build", sources / "compiler" / "harness.kova", "--self-link", f"-O{opt}", "-o", exe,
        env=env, timeout=1100)
    run(exe, HERE)


def noop_verifier_gate(compiler, work, env, opt):
    project = work / "noop"
    leaf = project / "src" / "leaf"
    leaf.mkdir(parents=True)
    (leaf / "leaf.kova").write_text("package leaf\npub fn value() -> i64 { return 0 }\n", encoding="utf-8")
    (project / "mod.kova").write_text(
        'Mod {name: "noop_gate", version: "0.1.0", keel: "0.2.0", paths: ["src", "mod.kova"]}\n',
        encoding="utf-8")
    (project / "src" / "main.kova").write_text(
        "package noop_gate\nimport leaf\npub fn main() -> i64 { return value() }\n", encoding="utf-8")
    # Keep background GC from taking the exclusive cache lock between builds.
    cache = str(work / "cas")
    env = dict(env, KEEL_CACHE_ACCEL="1", KEEL_FRONTEND_CACHE="1", KEEL_NOOP_FASTPATH="1",
               KEEL_CGU_CACHE="1", KEEL_CGU_COUNT="", KEEL_NO_CACHE="0", KEEL_CACHE_DIR=cache,
               KOVA_CACHE_DIR=cache, KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
               KEEL_GLOBAL_CACHE_DIR=cache, KEEL_LOCAL_CACHE_DIR="", KOVA_LOCAL_CACHE_DIR="",
               KEEL_DEBUG_FRONTEND="1", CI="")
    exe = project / ("program.exe" if os.name == "nt" else "program")
    args = (compiler, "build", ".", f"-O{opt}", "--timings", "--format=json", "-o", exe)

    def timings(setting, ci=""):
        if os.name == "nt":
            # hno_track_file refuses to publish a memo for inputs changed on
            # the same GetSystemTimeAsFileTime tick as the build started.
            time.sleep(0.025)
        result = run(*args, cwd=project, env=dict(env, KEEL_VERIFY_MIDEND=setting, CI=ci))
        return json.loads(result.stdout.splitlines()[-1]), result.stderr

    timings("0")
    hit, diagnostics = timings("0")
    assert hit.get("noop_fastpath") is True, (hit, diagnostics)
    verified, diagnostics = timings("1")
    assert not verified.get("noop_fastpath"), "explicit verifier request used the no-op cache"
    assert "whole-program frontend cache hit" in diagnostics, diagnostics
    assert not timings("", "true")[0].get("noop_fastpath"), "CI verifier used the no-op cache"
    if opt == "0":
        assert not timings("")[0].get("noop_fastpath"), "debug verifier used the no-op cache"


def cached_callee(compiler, work, env, opt, scalar_view):
    work = work / ("cached-view" if scalar_view else "cached-slice")
    project = work / "incremental"
    (project / "src" / "leaf").mkdir(parents=True)
    (project / "mod.kova").write_text('Mod { name: "borrow_cache", }\n', encoding="utf-8")
    if scalar_view:
        main = ("import std.mem.{ByteSize, ArenaMgr}\nstruct Window { value: i64 }\n@io\nfn main() -> i64 {\n"
                "    let arena = ArenaMgr.create(ByteSize.b(4096))\n    defer arena.destroy()\n"
                "    with (mem: arena) {\n        let view = new Window { value: 41 }\n"
                "        step()\n        return view.value\n    }\n}\n")
    else:
        main = ("@io\nfn main() -> i64 {\n    let data: [2]i64 = [41, 42]\n"
                "    let view = data[0..2]\n    step()\n    return view[0]\n}\n")
    (project / "src" / "main.kova").write_text("package borrow_cache\nimport leaf\n" + main, encoding="utf-8")
    leaf = project / "src" / "leaf" / "leaf.kova"
    prefix = 'package leaf\nextern "C" fn keel_coro_yield()\n@io\npub fn step() '
    leaf.write_text(prefix + "{}\n", encoding="utf-8")
    env = dict(env, KEEL_CACHE_ACCEL="1", KEEL_FRONTEND_CACHE="1", KEEL_NOOP_FASTPATH="0",
               KEEL_NO_CACHE="0", KEEL_VERIFY_MIDEND="0", KEEL_DEBUG_FRONTEND="1",
               KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
               KEEL_GLOBAL_CACHE_DIR=str(work / "frontend-cache"))
    exe = work / ("cached.exe" if os.name == "nt" else "cached")
    args = (compiler, "build", project, f"-O{opt}", "-o", exe)
    run(*args, cwd=project, env=env)
    leaf.write_text(prefix + "{ unsafe { keel_coro_yield() } }\n", encoding="utf-8")
    # std.mem brings in generic trait impls, so the arena case requires a
    # full reload. A failed reload leaves the last successful entry intact.
    fallback = "previous entry cannot patch @project/src/leaf/leaf.kova"
    events = (fallback, fallback) if scalar_view else (
        "package patch candidate: leaf", "whole-program frontend cache hit",
    )
    for event in events:
        result = run(*args, cwd=project, env=env, expected=1)
        assert event in result.stderr, result.stderr
        assert "[E0912]" in result.stderr, result.stderr
        assert "short-lived borrow or Arena view is live across a suspension point" in result.stderr, result.stderr
    if scalar_view:
        leaf.write_text(prefix + "{}\n", encoding="utf-8")
        result = run(*args, cwd=project, env=env)
        assert "whole-program frontend cache hit" in result.stderr, result.stderr


def public(compiler, work, opt):
    env = os.environ.copy()
    env.update(KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"),
               KEEL_CGU_COUNT="1")
    noop_verifier_gate(compiler, work, env, opt)
    flags = (f"-O{opt}", "--coro-mode=stackless")
    exe = work / ("program.exe" if os.name == "nt" else "program")
    source = FIXTURES / "coro_dual_entry.kova"
    run(compiler, "build", source, *flags, "--verify-llvm", "-o", exe, env=env)
    assert run(exe).stdout.splitlines() == ["cleanup", "cleanup"]
    # Verify both emitted entry points before optimization may inline them.
    ir = run(compiler, "check", source, "-O0", "--coro-mode=stackless",
             "--verify-llvm", "--emit-llvm", env=env).stdout
    assert re.search(r"^define .* @keel_fn_shared\(", ir, re.M), "missing native shared entry"
    assert re.search(r"^define .* @keel_fn_shared\.sl\(", ir, re.M), "missing resumable shared entry"
    assert "@keel_fn_leaf.sl" not in ir, "NoSuspend leaf acquired a coroutine entry"
    run(compiler, "build", FIXTURES / "coro_dual_entry_borrow_before.kova",
        *flags, "--verify-llvm", "-o", exe, env=env)
    run(exe)
    run(compiler, "build", FIXTURES / "coro_borrow_sync_closure_loop.kova",
        *flags, "--verify-llvm", "-o", exe, env=env)
    run(exe)
    for fixture in ("coro_dual_entry_borrow_live.kova", "coro_dual_entry_arena_live.kova",
                    "coro_dual_entry_view_live.kova", "coro_borrow_ifexpr.kova",
                    "coro_borrow_catch_return.kova", "coro_borrow_indirect.kova",
                    "coro_borrow_yielding_closure.kova",
                    "coro_borrow_channel_reserve.kova"):
        source = FIXTURES / fixture
        result = run(compiler, "build", source, *flags, "-o", exe, expected=1, env=env)
        assert "[E0912]" in result.stderr, result.stderr
        assert "short-lived borrow or Arena view is live across a suspension point" in result.stderr, result.stderr
    reassigned = work / "reassigned.kova"
    reassigned.write_text((FIXTURES / "coro_borrow_yielding_closure.kova").read_text(encoding="utf-8")
                          .replace("let callback: fn() = || { pause() }",
                                   "let mut callback: fn() = || {}\n    callback = || { pause() }"),
                          encoding="utf-8")
    result = run(compiler, "build", reassigned, *flags, "-o", exe, expected=1, env=env)
    assert "[E0912]" in result.stderr, result.stderr
    result = run(compiler, "check", FIXTURES / "coro_borrow_ifexpr.kova",
                 FIXTURES / "coro_dual_entry_borrow_before.kova", *flags, "--verify-llvm",
                 "--format=json", expected=1, env=env)
    assert "E0912" in result.stdout, result.stdout
    source = FIXTURES / "coro_borrow_ifexpr.kova"
    checked = run(compiler, "check", source, *flags, "--timings",
                  "--format=json", expected=1, env=env)
    materialized = run(compiler, "check", source, *flags, "--timings",
                       "--format=json", f"--emit-kir={work / 'borrow.kir'}", expected=1, env=env)
    diagnostic, timing = map(json.loads, checked.stdout.splitlines())
    assert diagnostic["diagnostics"][0]["code"] == "E0912", diagnostic
    materialized_diagnostic = json.loads(materialized.stdout.splitlines()[0])
    assert diagnostic == materialized_diagnostic, (diagnostic, materialized_diagnostic)
    assert timing["kir_materialization_skipped"] is True, timing
    indirect = work / "no_suspend.kova"
    indirect.write_text((FIXTURES / "coro_borrow_indirect.kova").read_text(encoding="utf-8")
                        .replace("callback: fn()", "callback: @no_suspend fn()"), encoding="utf-8")
    run(compiler, "build", indirect, *flags, "--verify-llvm", "-o", exe, env=env)
    run(exe)
    cached_callee(compiler, work, env, opt, scalar_view=False)
    cached_callee(compiler, work, env, opt, scalar_view=True)


if __name__ == "__main__":
    command, compiler = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix="keel-coro-verifier-", ignore_cleanup_errors=os.name == "nt") as directory:
        work = Path(directory)
        if command == "harness" or command == "harness_2":
            harness(compiler, work, "2" if command == "harness_2" else "0")
        else:
            public(compiler, work, command)
