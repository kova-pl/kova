#!/usr/bin/env python3
"""Run local non-CTest CI gates. Use --list for coverage and --rerun-failed to resume.

verify_cmd: python3 scripts/preflight_ci.py --list --json && actionlint -shellcheck= .github/workflows/ci.yml && uv run --no-project --with pyyaml python3 -m unittest tests/tooling/test_preflight_ci.py tests/tooling/test_win_test_hygiene.py tests.tooling.test_ci_macos_scheduling.CiWorkflowSchedulingTests.test_macos_runner_allocation_keeps_fork_prs_on_hosted_runners tests.tooling.test_ci_workflow_cache.WorkflowCacheTests.test_macos_persistent_cache_paths
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(tempfile.gettempdir()) / "kova-preflight-state.json"
PYTHON = (sys.executable, "-B")


class Skip(Exception):
    """An optional tool or platform is unavailable."""


def compiler(explicit):
    if explicit:
        return Path(explicit).expanduser().resolve()
    if os.getenv("KOVA_BIN"):
        return Path(os.environ["KOVA_BIN"]).expanduser().resolve()
    name = "kova.exe" if os.name == "nt" else "kova"
    build = ROOT / "build"
    candidates = [build / name, *sorted(build.glob(f"*/{name}"))]
    return next((p.resolve() for p in candidates if p.is_file()), candidates[0])


def raise_stack():
    if sys.platform == "darwin":
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
        target = 65520 * 1024
        if hard != resource.RLIM_INFINITY:
            target = min(target, hard)
        if soft != resource.RLIM_INFINITY and soft < target:
            try:
                resource.setrlimit(resource.RLIMIT_STACK, (target, hard))
            except (OSError, ValueError):
                pass


def run(*command, cwd=ROOT, env=None, timeout=300):
    with tempfile.TemporaryFile() as log:
        result = subprocess.run(command, cwd=cwd, env=env, stdout=log,
                                stderr=subprocess.STDOUT, timeout=timeout)
        if result.returncode:
            size = log.tell()
            log.seek(0)
            failures = [line.decode(errors="replace").strip() for line in log
                        if line.startswith((b"FAIL: ", b"ERROR: "))]
            log.seek(max(0, size - 32768))
            tail = log.read().decode(errors="replace").splitlines()[-80:]
            raise RuntimeError(f"{subprocess.list2cmdline(command)} exited {result.returncode}\n"
                               + "\n".join(failures + tail))


def gitattributes_lf(kova, work, profile):
    """Check effective Git attributes and tracked text in the index and checkout."""
    if not (ROOT / ".gitattributes").is_file():
        raise RuntimeError("missing .gitattributes")
    rows = subprocess.check_output(["git", "ls-files", "--eol", "-z"], cwd=ROOT)
    errors = []
    for row in os.fsdecode(rows).split("\0"):
        if not row:
            continue
        fields, path = row.split("\t", 1)
        index, tree, *attrs = fields.split()
        if path.lower().endswith((".cmd", ".bat")) or "attr/-text" in attrs:
            continue
        if "eol=lf" not in attrs or {index, tree} & {"i/crlf", "i/mixed", "w/crlf", "w/mixed"}:
            errors.append(f"{path} ({fields.strip()})")
    if errors:
        raise RuntimeError(f"{len(errors)} LF violations\n" + "\n".join(errors[:20]))


def stage1_boundaries(kova, work, profile):
    for audit in ("scripts/audit_stage1_boundaries.py", "scripts/audit_std_core_boundaries.py"):
        if (ROOT / audit).is_file():
            run(*PYTHON, audit)
    run(*PYTHON, "-m", "unittest", "-v", "tests/tooling/test_stage1_boundaries.py",
        "tests/tooling/test_ci_escalation.py", "tests/tooling/test_std_core_boundaries.py")


def stage1_harness(kova, work, profile):
    root = work / "distribution"
    run(*PYTHON, "tests/stage_stage1_test_harness.py", "--stage1-compiler", kova, root)
    binary = root / "bin" / kova.name
    bridges = {p.name for directory in (kova.parent, kova.parent.parent)
               for pattern in ("libkeel_llvm_bridge*.dylib", "libkeel_llvm_bridge*.so*",
                               "*keel_llvm_bridge*.dll")
               for p in directory.glob(pattern) if p.is_file()}
    for name in bridges:
        library = binary.with_name(name)
        if not library.is_file() or not library.stat().st_size:
            raise RuntimeError(f"missing staged bridge: {name}")
    env = dict(os.environ, KEEL_INSTALLED_ROOT=str(root), KEEL_STD_DIR=str(root / "std"),
               KOVA_STD_DIR=str(root / "std"), KEEL_GLOBAL_CACHE_DIR=str(work / "cache"))
    for key in ("DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH", "LD_LIBRARY_PATH"):
        env.pop(key, None)
    run(binary, "--version", cwd=root, env=env)
    source = root / "hello.kova"
    source.write_text('package hello\npub fn main() -> i64 { return 0 }\n', encoding="utf-8")
    output = root / ("hello.exe" if os.name == "nt" else "hello")
    run(binary, "build", source, "--opt=0", "-o", output, cwd=root, env=env)
    run(output, cwd=root, env=env)
    return ", ".join(sorted(bridges)) or "no shared bridge beside input compiler"


def lsp_stdio(kova, work, profile):
    if not shutil.which("node"):
        raise Skip("node is missing from PATH")
    run("node", "editors/vscode/test_lsp_stdio.mjs", kova)


def smoke(suite):
    def check(kova, work, profile):
        run(*PYTHON, f"benchmarks/{suite}/run.py", "--kova", kova, "--smoke", "--out-dir", work)
        for name in ("results.json", "results.md"):
            output = work / name
            if not output.is_file() or not output.stat().st_size:
                raise RuntimeError(f"{suite}: missing or empty {name}")
    return check


def bench_monorepo(kova, work, profile):
    run(*PYTHON, "scripts/bench_incremental_monorepo.py", "--kova", kova,
        "--packages", "20", "--max-wall-ms", "4500")


def prebuilt_suites(kova, work, profile):
    env = dict(os.environ, KOVA=str(kova), KOVA_BIN=str(kova),
               PATH=str(kova.parent) + os.pathsep + os.environ.get("PATH", ""))
    run(kova, "--version", env=env)
    run(kova, "test", "tests/fv_kova_corpus/verified_algorithms.kova", env=env)
    run(*PYTHON, "-m", "unittest", "-v",
        "tests/coverage/test_c1_region_contract_e2e.py",
        "tests/dev_cache/test_d8_compile_time_ratchet_purity.py",
        "tests/arg_governor/test_kov748_g01_config.py",
        "tests/test_fv_f4_frame_invariants.py",
        "tests/web_kova/test_web_c1_portable_profile.py", env=env)
    return str(kova)


def extras_standalone(kova, work, profile):
    command = (*PYTHON, "scripts/discover_kova_tests.py", "--compiler", kova, "--parallel", "4")
    if profile == "quick":
        run(*command, "--suite", "tests/std_units/core", "--timeout", "300")
        return "tests/std_units/core"
    failures = []
    for shard in ("1/2", "2/2"):
        try:
            run(*command, "--shard", shard, "--timeout", "300", timeout=None)
        except RuntimeError as exc:
            failures.append(str(exc))
    if failures:
        raise RuntimeError("\n".join(failures))


def require_linux_x64():
    import platform
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise Skip("requires Linux x86-64")


def split_dwarf(kova, work, profile):
    require_linux_x64()
    source = work / "dwo.kova"
    functions = "".join(f"fn f{i:02d}() -> i64 {{ return {i} }}\n" for i in range(18))
    source.write_text("package dwo\n" + functions + "pub fn main() -> i64 { return f00() }\n",
                      encoding="utf-8")
    env = dict(os.environ, KEEL_CGU_COUNT="2", KEEL_GLOBAL_CACHE_DIR=str(work / "cache"))
    run(kova, "build", source, "--opt=0", "-o", work / "dwo", env=env)
    if not any(p.stat().st_size for p in work.rglob("*.dwo") if p.is_file()):
        raise RuntimeError("no non-empty Split DWARF sidecar")


def cold_seed(kova, work, profile):
    require_linux_x64()
    llvm = os.getenv("LLVM_ROOT")
    musl = os.getenv("KOVA_MUSL_SYSROOT")
    if not llvm or not musl or not shutil.which("ccache"):
        raise Skip("cold seed needs LLVM_ROOT, KOVA_MUSL_SYSROOT and ccache")
    env = dict(os.environ, KEEL_NO_CACHE="1", KEEL_CACHE_ACCEL="0", KEEL_FRONTEND_CACHE="0",
               KEEL_CGU_CACHE="0", KEEL_CGU_JOBS="1", CCACHE_DIR=str(work / "objects"),
               CCACHE_BASEDIR=str(ROOT), CCACHE_MAXSIZE="512M", CCACHE_COMPILERCHECK="content")
    build = work / "cold"
    run("cmake", "--preset", "linux-x64-release", "-B", build,
        "-DCMAKE_C_COMPILER_LAUNCHER=ccache", "-DCMAKE_CXX_COMPILER_LAUNCHER=ccache",
        "-DKOVA_PREBUILT_COMPILER=", "-DKEEL_PREBUILT_STAGE1_COMPILER=",
        "-DKEEL_PREBUILT_LLVM_BRIDGE=", "-DKEEL_BOOTSTRAP_FROM_SEED=ON",
        "-DKOVA_STATIC_TOOLCHAIN=ON", f"-DKOVA_MUSL_SYSROOT={musl}",
        f"-DLLVM_DIR={llvm}/lib/cmake/llvm", f"-DLLD_DIR={llvm}/lib/cmake/lld", env=env)
    run("bash", "scripts/verify_bootstrap.sh", build, env=env)


CHECKS = {
    "gitattributes_lf": gitattributes_lf,
    "stage1_boundaries": stage1_boundaries,
    "stage1_harness": stage1_harness,
    "lsp_stdio": lsp_stdio,
    "bench_b8_smoke": smoke("b8_c10k_io"),
    "bench_b12_smoke": smoke("b12_err_obs_overhead"),
    "bench_monorepo": bench_monorepo,
    "extras_standalone": extras_standalone,
    "prebuilt_suites": prebuilt_suites,
    "split_dwarf": split_dwarf,
    "cold_seed": cold_seed,
}
FULL_ONLY = {"split_dwarf", "cold_seed"}


def save(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(state, stream, indent=2)
    os.replace(stream.name, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", help="compiler path (defaults to KOVA_BIN or build tree)")
    parser.add_argument("--prebuilt-kova", type=Path,
                        help="SDK compiler pinned by bootstrap.lock for prebuilt_suites (defaults to --kova)")
    parser.add_argument("--profile", choices=("quick", "full"), default="quick")
    parser.add_argument("--only", help="comma-separated check names")
    parser.add_argument("--rerun-failed", action="store_true",
                        help="omit checks already passed in the saved run")
    parser.add_argument("--state-file", type=Path, default=STATE)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    profiles = {name: ["full"] if name in FULL_ONLY else ["quick", "full"] for name in CHECKS}
    if args.list:
        print(json.dumps(profiles) if args.json else "\n".join(
            f"{name}  {', '.join(values)}" for name, values in profiles.items()))
        return 0

    selected = {name for name in CHECKS if args.profile in profiles[name]}
    if args.only is not None:
        requested = {item.strip() for item in args.only.split(",")}
        if not requested <= selected:
            parser.error(f"unknown or unavailable for {args.profile}: {sorted(requested - selected)}")
        selected = requested

    state = {"root": str(ROOT), "profile": args.profile, "checks": {}}
    if args.rerun_failed and args.state_file.exists():
        try:
            previous = json.loads(args.state_file.read_text(encoding="utf-8"))
            if previous["root"] != str(ROOT) or previous["profile"] != args.profile:
                parser.error("state belongs to a different checkout or profile")
            state["checks"] = dict(previous["checks"])
        except (ValueError, KeyError, TypeError, OSError) as exc:
            parser.error(f"cannot load preflight state: {exc}")
    statuses = state["checks"]
    for name in selected:
        statuses.setdefault(name, "pending")
    save(args.state_file, state)
    raise_stack()
    kova = compiler(args.kova)
    results = {}
    for name, check in CHECKS.items():
        if name not in selected or statuses[name] == "pass":
            continue
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(prefix="kova-preflight-",
                                             ignore_cleanup_errors=os.name == "nt") as tmp:
                target = kova
                if name == "prebuilt_suites" and args.prebuilt_kova:
                    target = args.prebuilt_kova.expanduser().resolve()
                detail = check(target, Path(tmp), args.profile) or ""
            status = "pass"
        except Skip as exc:
            status, detail = "skip", str(exc)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            status, detail = "fail", str(exc)
            if name == "prebuilt_suites" and not args.prebuilt_kova:
                detail += ("\nTo use the SDK pinned by bootstrap.lock, retry with "
                           "--rerun-failed --prebuilt-kova <sdk>/bin/kova")
        seconds = round(time.monotonic() - started, 2)
        statuses[name] = status
        save(args.state_file, state)
        results[name] = dict(status=status, seconds=seconds, detail=detail)
        if not args.json:
            print(f"{status.upper():4} {name} ({seconds}s) {detail}", flush=True)
    if args.json:
        print(json.dumps(dict(profile=args.profile, results=results, checks=statuses)))
    elif not results:
        print("All selected checks already passed.")
    return int(any(statuses[name] == "fail" for name in selected))


if __name__ == "__main__":
    sys.exit(main())
