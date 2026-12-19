"""One M10 build sequence. Every step starts a fresh compiler process."""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from bench_cgu_count import output_digest
from bench_incremental_monorepo import write_workspace


def environment(root: Path, directory: Path, jobs: int, disabled=False):
    """Exclude user toggles and scope every cache to one toolchain and round."""
    cache = directory / ("off" if disabled else "on")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
    env.update(KEEL_SOURCE_ROOT=str(root), KEEL_INSTALLED_ROOT=str(root),
               KEEL_STD_DIR=str(root / "std"), KOVA_STD_DIR=str(root / "std"),
               KEEL_GLOBAL_CACHE_DIR=str(cache / "global"),
               KEEL_LOCAL_CACHE_DIR=str(cache / "local"),
               KEEL_BRIDGE_WORKER_CACHE_DIR=str(cache / "bridge"),
               KEEL_NO_CACHE=str(int(disabled)), KEEL_NOOP_FASTPATH="0",
               KEEL_CGU_CACHE=str(int(not disabled)), KEEL_FRONTEND_CACHE=str(int(not disabled)),
               KEEL_CGU_COUNT="4", KEEL_CGU_MODE="per-module", KEEL_CGU_JOBS=str(jobs),
               KOVA_CACHE_GC_INTERVAL_SECONDS="disabled")
    return env


def peak_mib(usage):
    # wait4 reports bytes on Darwin and KiB on Linux.
    return usage.ru_maxrss / (1048576 if sys.platform == "darwin" else 1024)


def wait_usage(proc):
    _, status, usage = os.wait4(proc.pid, 0)
    proc.returncode = os.waitstatus_to_exitcode(status)
    return usage


def limit_expired(signum, frame):
    raise TimeoutError("compiler exceeded 240s")


def measure(command, workspace, env):
    """Use wait4 rather than a cumulative RUSAGE_CHILDREN high-water mark."""
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        start = time.perf_counter_ns()
        with subprocess.Popen(command, cwd=workspace, env=env, stdout=stdout, stderr=stderr) as proc:
            previous = signal.signal(signal.SIGALRM, limit_expired)
            signal.alarm(240)
            try:
                usage = wait_usage(proc)
            except BaseException:
                proc.kill()
                raise
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, previous)
        wall_ms = (time.perf_counter_ns() - start) / 1e6
        stdout.seek(0)
        stderr.seek(0)
        output = stdout.read().decode()
        errors = stderr.read().decode()
    if proc.returncode:
        raise RuntimeError(f"{command} exited {proc.returncode}\n{errors[-2000:]}\n{output[:3000]}")
    rows = [json.loads(line) for line in (output + "\n" + errors).splitlines() if line.startswith("{")]
    [phases] = [row for row in rows if "project_resolve_us" in row]
    return dict(wall_ms=wall_ms, peak_rss_mib=peak_mib(usage), timings=phases)


def replace(path, old, new):
    source = path.read_text()
    if source.count(old) != 1:
        raise ValueError(f"expected one {old!r} in {path}")
    path.write_text(source.replace(old, new))


def fixture(workspace, count):
    leaf = write_workspace(workspace, count)[0][-1]
    # Both edits change observable output even at O3. The ABI edit swaps
    # same-typed fields to detect stale caller offsets at the package edge.
    leaf.write_text(leaf.read_text() + f"""
pub struct Probe {{ pub left: i64, pub right: i64 }}
pub fn probe() -> Probe {{ return Probe {{ left: p{count-1:02d}_secret_bias(), right: 19 }} }}
""")
    replace(workspace / "src/main.kova", 'println("bench monorepo ok")',
            'let stamp = probe()\n    println(f"{stamp.left} {stamp.right}")')
    return leaf


def source_hash(workspace):
    digest = hashlib.sha256()
    for path in [workspace / "mod.kova", *sorted((workspace / "src").rglob("*.kova"))]:
        digest.update(path.relative_to(workspace).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def sequence(compiler, root, directory, count, profile, jobs):
    workspace = directory / "project"
    leaf = fixture(workspace, count)
    if profile == "check":
        env = environment(root, directory, jobs)
        rows = {}
        for phase in ("cold", "warm"):
            row = measure([compiler, "check", ".", "--timings", "--format=json"], workspace, env)
            row["source_hash"] = source_hash(workspace)
            rows[phase] = row
        return rows
    options = ["--release"] if profile == "release" else ["--opt=0"]
    exe = directory / "program"
    rows = {}
    expected = "3 19"
    for phase in ("cold", "warm", "private", "export", "relocated", "disabled"):
        if phase == "private":
            replace(leaf, "    return 3\n", "    return 5\n")
            expected = "5 19"
        elif phase == "export":
            replace(leaf, "pub left: i64, pub right: i64", "pub right: i64, pub left: i64")
            replace(leaf, "right: 19", "right: 23")
            expected = "5 23"
        elif phase == "relocated":
            # Regenerate only sources at a different absolute path. Never
            # copy a project's local cache, output or accidental sidecars.
            mirror = directory / "mirror"
            mirrored_leaf = fixture(mirror, count)
            mirrored_leaf.write_bytes(leaf.read_bytes())
            if source_hash(mirror) != source_hash(workspace):
                raise ValueError("relocated sources changed")
            workspace = mirror
        env = environment(root, directory, jobs, disabled=phase == "disabled")
        if phase == "relocated":
            env["KEEL_LOCAL_CACHE_DIR"] = str(directory / "mirror-local")
        exe.unlink(missing_ok=True)
        row = measure([compiler, "build", ".", *options, "--timings", "--format=json",
                       "-o", exe], workspace, env)
        result = subprocess.run([exe], cwd=workspace, env=env, text=True, capture_output=True,
                                check=True, timeout=20)
        if result.stdout.splitlines() != [expected] or result.stderr:
            raise ValueError((profile, phase, expected, result.stdout, result.stderr))
        row.update(source_hash=source_hash(workspace), binary_hash=output_digest(exe), output=expected)
        phases = row["timings"]
        if phase in ("cold", "disabled"):
            hits = [key for key in ("cgu_hits", "frontend_patch_hits", "frontend_package_hits",
                                    "frontend_whole_hits", "check_cache_hits") if phases.get(key)]
            if hits:
                raise ValueError((profile, phase, "unexpected cache hits", hits))
        if phase == "warm" and not (phases["cgu_hits"] == phases["cgu_total"] > 0):
            raise ValueError((profile, "no complete warm CGU reuse", phases))
        rows[phase] = row
    return rows
