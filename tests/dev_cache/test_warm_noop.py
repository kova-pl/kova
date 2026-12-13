#!/usr/bin/env python3
"""Exercise the whole-build cache with a freshly self-hosted compiler.

Run with `python3 tests/dev_cache/test_warm_noop.py /path/to/kova`.
The compiler's usual stdlib and native runtime lookup must work in the fixture.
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


REPO = Path(__file__).resolve().parents[2]
PHASES = (
    "project_resolve_us",
    "load_lex_us",
    "parse_collect_us",
    "comptime_us",
    "sema_emit_kir_us",
    "kir_deserialize_us",
    "llvm_lower_us",
    "llvm_codegen_us",
    "lld_link_us",
    "cgu_total",
)
MANIFEST = 'Mod {name: "warm_noop", version: "0.1.0", keel: "0.2.0", paths: ["src", "mod.kova"]}\n'


def snapshot(root: Path) -> dict[Path, tuple[int, int, int]]:
    return {
        path.relative_to(root): (info.st_ino, info.st_size, info.st_mtime_ns)
        for path in root.rglob("*") if path.is_file()
        for info in (path.stat(),)
    }


def checked_run(args: list[str | Path], **kwargs) -> subprocess.CompletedProcess[str]:
    run = subprocess.run(args, capture_output=True, text=True, timeout=120, **kwargs)
    assert run.returncode == 0, (args, run.stdout, run.stderr)
    return run


def exercise(compiler: Path, root: Path) -> None:
    workspace = root / "workspace"
    sources = workspace / "src"
    leaf = sources / "leaf"
    leaf.mkdir(parents=True)
    manifest = workspace / "mod.kova"
    manifest.write_text(MANIFEST, encoding="utf-8")
    (sources / "main.kova").write_text(
        'package warm_noop\nimport leaf\n@io\npub fn main() -> i64 { message(); return 0 }\n',
        encoding="utf-8",
    )
    source = leaf / "leaf.kova"
    source.write_text('package leaf\n@io\npub fn message() { println("one") }\n', encoding="utf-8")
    output = workspace / ("program.exe" if os.name == "nt" else "program")
    cache = root / "cache"
    env = dict(
        os.environ,
        KEEL_CACHE_DIR=str(cache),
        KEEL_GLOBAL_CACHE_DIR=str(cache),
        KEEL_LOCAL_CACHE_DIR="",
        KOVA_LOCAL_CACHE_DIR="",
        KEEL_SOURCE_ROOT=str(REPO),
        KEEL_CACHE_ACCEL="1",
        KEEL_FRONTEND_CACHE="1",
        KEEL_CGU_CACHE="1",
        KEEL_CGU_COUNT="",
        KEEL_NO_CACHE="0",
        KEEL_NOOP_FASTPATH="1",
        KEEL_VERIFY_MIDEND="0",
        KEEL_BENCH_BUILD="0",
        KEEL_BENCH_COUNTERS_OUT="",
        KEEL_CRASH_OUT="",
        KEEL_DEBUG_FRONTEND="1",
        KOVA_CACHE_GC_INTERVAL_SECONDS="3600",
    )
    # Finish initial cache maintenance before comparing filesystem snapshots.
    cache.mkdir()
    checked_run([compiler, "cache", "gc"], cwd=workspace, env=env)

    last_stderr = ""

    def build(*extra: str, opt: str = "-O0", changes: dict[str, str] | None = None,
              timing_options: tuple[str, ...] = ("--timings", "--format=json")) -> dict:
        nonlocal last_stderr
        run = checked_run(
            [compiler, "build", ".", "-o", output, opt, *timing_options, *extra],
            cwd=workspace, env={**env, **(changes or {})},
        )
        last_stderr = run.stderr
        try:
            return json.loads(run.stdout.splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as error:
            raise AssertionError((run.stdout, run.stderr)) from error

    def miss(timing: dict) -> None:
        assert not timing.get("noop_fastpath"), (timing, last_stderr)
        assert timing["project_resolve_us"] > 0, (timing, last_stderr)

    def miss_after_mutation() -> None:
        # Let Windows advance past the write's FILETIME tick. The compiler
        # skips manifest publication for inputs as new as the capture start.
        if os.name == "nt":
            time.sleep(0.025)
        miss(build())

    def hit(timing: dict, *, restored: bool = False) -> None:
        assert timing.get("noop_fastpath") is True, (timing, last_stderr)
        assert timing["noop_restored"] is restored, timing
        assert all(timing[phase] == 0 for phase in PHASES), timing

    def program(expected: str) -> None:
        assert checked_run([output]).stdout.strip() == expected

    miss_after_mutation()
    before = snapshot(root)
    hit(build())
    assert snapshot(root) == before, "intact hit rewrote cache or output files"
    program("one")

    original = output.read_bytes()
    output.unlink()
    hit(build(), restored=True)
    assert output.read_bytes() == original
    hit(build())
    program("one")

    debug_object = output.with_name(output.name + ".o")
    if debug_object.exists():
        debug_object.unlink()
        miss_after_mutation()
        assert debug_object.is_file()
        hit(build())

    # Size alone must never qualify a source for a hit.
    stat = source.stat()
    source.write_bytes(source.read_bytes().replace(b'"one"', b'"onE"'))
    assert source.stat().st_size == stat.st_size
    if os.name == "nt" or (sys.platform == "darwin" and os.uname().machine == "arm64"):
        # Check change time by restoring the recorded modification time.
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    miss_after_mutation()
    program("onE")
    hit(build())

    stat = source.stat()
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns - 1_000_000_000))
    hit(build())

    extra = leaf / "extra.kova"
    extra.write_text("package leaf\npub fn extra() -> i64 { return 1 }\n", encoding="utf-8")
    miss_after_mutation()
    hit(build())
    extra.unlink()
    miss_after_mutation()
    hit(build())

    (workspace / "kova.lock").write_text("# added lockfile\n", encoding="utf-8")
    miss_after_mutation()
    hit(build())
    manifest.write_text(MANIFEST.replace("0.1.0", "0.1.1"), encoding="utf-8")
    miss_after_mutation()
    hit(build())

    miss(build(changes={"KEEL_NO_CACHE": "1"}))
    miss(build(changes={"KEEL_CACHE_ACCEL": "0"}))
    miss(build(changes={"KEEL_NOOP_FASTPATH": "0"}))
    miss(build(changes={"KEEL_CGU_COUNT": "1"}))
    miss(build(opt="-O2"))
    hit(build(opt="-O2"))
    miss(build())

    kir = root / "program.kir"
    miss(build(f"--emit-kir={kir}"))
    assert kir.stat().st_size > 0
    # Timing flags are keyed and the two existing JSON formats remain valid.
    schema = build(timing_options=("--timings", "--json"))
    assert schema["schema"] == "keel.build-timings.v1", schema
    timing = build(timing_options=("--timings", "--json"))
    assert timing["schema"] == schema["schema"]
    assert timing["spans"] == [] and timing["cgu_total"] == 0, timing
    assert timing["baseline"] == {
        "schema_version": 1, "trajectory": "hot_noop", "reason": "HIT_VERIFIED",
        "wall_ns": timing["total_wall_us"] * 1000,
    }, timing

    # Refresh the original memo if the other timing invocation changed the output stamp.
    build()
    hit(build())
    executable = output.read_bytes()
    stat = output.stat()
    output.write_bytes(bytes([executable[0] ^ 1]) + executable[1:])
    if os.name == "nt" or (sys.platform == "darwin" and os.uname().machine == "arm64"):
        os.utime(output, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    miss_after_mutation()
    program("onE")
    hit(build())

    # Corrupt the actual binary blob, leaving the manifest intact.
    executable = output.read_bytes()
    blobs = [blob for blob in cache.glob("cas/??/*")
             if blob.stat().st_size == len(executable) and blob.read_bytes() == executable]
    assert blobs, "linked executable was not published to the CAS"
    for blob in blobs:
        blob.chmod(0o600)
        blob.write_bytes(b"corrupt")
    output.unlink()
    miss_after_mutation()
    program("onE")
    hit(build())

    bundles = list(cache.glob("cas/std-kbm3-*.kbm3"))
    assert bundles, "stdlib input bundle was not created"
    for bundle in bundles:
        bundle.chmod(0o600)
        bundle.write_bytes(b"corrupt")
    miss_after_mutation()
    hit(build())

    # Exercise a native dependency reported by the linker on hosts with cc.
    cc = shutil.which("cc")
    if os.name != "nt" and cc is not None:
        native = root / "native.c"
        native_object = root / "native.o"
        native.write_text("long native_marker(void) { return 1; }\n", encoding="utf-8")
        checked_run([cc, "-c", native, "-o", native_object])
        (sources / "main.kova").write_text(
            'package warm_noop\nextern "C" fn native_marker() -> i64\n'
            '@io\npub fn main() -> i64 { return unsafe { native_marker() } - 1 }\n',
            encoding="utf-8",
        )
        # One linker argument per option, as in the regular driver.
        link = f"--link-lib={native_object}"
        miss(build(link))
        hit(build(link))
        checked_run([output])
        native.write_text("long native_marker(void) { return 2; }\n", encoding="utf-8")
        checked_run([cc, "-c", native, "-o", native_object])
        miss(build(link))
        assert subprocess.run([output], timeout=30).returncode == 1
        hit(build(link))

    if os.name == "nt" and shutil.which("cl") and shutil.which("lib"):
        native = root / "marker.c"
        native_object = root / "marker.obj"
        library = root / "marker.lib"
        (sources / "main.kova").write_text(
            'package warm_noop\nextern "C" fn native_marker() -> i64\n'
            '@io\npub fn main() -> i64 { return unsafe { native_marker() } - 1 }\n',
            encoding="utf-8",
        )

        def archive(marker: int) -> None:
            native.write_text(f"long long native_marker(void) {{ return {marker}; }}\n", encoding="utf-8")
            checked_run(["cl", "/nologo", "/c", f"/Fo{native_object}", native], cwd=root)
            # Build from scratch so the library's contents contain one object.
            library.unlink(missing_ok=True)
            checked_run(["lib", "/nologo", f"/OUT:{library}", native_object], cwd=root)

        link = f"--link-lib={library.as_posix()}"
        closed = {"KEEL_NOOP_FASTPATH": "0"}
        archive(1)
        miss(build(link, changes=closed))
        initial_binary = output.read_bytes()
        output.unlink()
        miss(build(link, changes=closed))
        assert "closed link action hit" in last_stderr, last_stderr
        assert output.read_bytes() == initial_binary

        stamp = library.stat()
        archive(2)
        assert library.stat().st_size == stamp.st_size
        os.utime(library, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        miss(build(link, changes=closed))
        assert "closed link action hit" not in last_stderr, last_stderr
        assert subprocess.run([output], timeout=30).returncode == 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="keel-warm-noop-") as temp:
        exercise(args.compiler.resolve(strict=True), Path(temp).resolve())
    print("whole-build hit, CAS restore, timing schemas and invalidations verified")


if __name__ == "__main__":
    main()
