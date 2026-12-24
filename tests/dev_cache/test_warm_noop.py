#!/usr/bin/env python3
"""Exercise the whole-build cache with a freshly self-hosted compiler.

Run with `python3 tests/dev_cache/test_warm_noop.py /path/to/kova`.
The compiler's usual stdlib and native runtime lookup must work in the fixture.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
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


def exercise(compiler: Path, root: Path, *, verified_pir: bool = False) -> None:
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
        KEEL_FRONTEND_CACHE="" if verified_pir else "1",
        KEEL_CGU_CACHE="1",
        KEEL_CGU_COUNT="",
        KEEL_NO_CACHE="0",
        KEEL_NOOP_FASTPATH="1",
        KEEL_VERIFY_MIDEND="0",
        KEEL_BENCH_BUILD="0",
        KOVA_BENCH_COUNTERS_OUT="",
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

    def hit(timing: dict, *, restored: bool = False) -> None:
        assert timing.get("noop_fastpath") is True, (timing, last_stderr)
        assert timing["noop_restored"] is restored, timing
        assert all(timing[phase] == 0 for phase in PHASES), timing

    def program(expected: str) -> None:
        assert checked_run([output]).stdout.strip() == expected

    # Force the >= start branch independently of process startup latency.
    # Leave main.kova old enough for both mtime and ctime to be non-racy.
    future = time.time_ns() + 60_000_000_000
    os.utime(source, ns=(source.stat().st_atime_ns, future))
    os.utime(manifest, ns=(manifest.stat().st_atime_ns, future))
    memos = workspace / ".kova-cache" / "noop-builds-v2"

    args = [compiler, "build", ".", "-o", output, "-O0", "--timings", "--format=json"]

    def mutate_after_capture(target: Path, offset: int, value: bytes) -> list[str]:
        with subprocess.Popen(args, cwd=workspace, env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            watchdog = threading.Timer(240, proc.kill)
            watchdog.start()
            try:
                messages = []
                for line in proc.stderr:
                    messages.append(line)
                    if "captured racy no-op input " in line and line.rstrip().endswith("/leaf.kova"):
                        with target.open("r+b") as handle:
                            handle.seek(offset)
                            handle.write(value)
                        os.utime(target, ns=(target.stat().st_atime_ns, future))
                stdout = proc.stdout.read()
                assert proc.wait() == 0, (stdout, messages)
            finally:
                watchdog.cancel()
        assert not list(memos.glob("??/*")), "mutated input seeded a no-op manifest"
        return messages

    # The loader reads B after discovery keyed A. Even if the no-op stamp
    # check catches the edit, a poisoned KIR would survive restoring A.
    original_source = source.read_bytes()
    messages = mutate_after_capture(source, original_source.index(b'"one"') + 1, b"two")
    program("two")
    assert any("no-op cache skipped: source differs from frontend fingerprint" in line
               and "leaf.kova" in line for line in messages), messages
    assert not list(cache.rglob("entries/*/*.json")), "published KIR under stale source digest"
    source.write_bytes(original_source)
    os.utime(source, ns=(source.stat().st_atime_ns, future))

    if verified_pir:
        miss(build())
        hit(build())
        program("one")
        source.write_bytes(original_source.replace(b'"one"', b'"two"'))
        miss(build())
        program("two")
        return

    # mod.kova was captured before project resolution and isn't loader text.
    version_byte = manifest.read_bytes().index(b"0.1.0") + 4
    messages = mutate_after_capture(manifest, version_byte, b"1")
    program("one")
    assert any("racy input changed during build " in line and line.rstrip().endswith("/mod.kova")
               for line in messages), messages
    manifest.write_text(MANIFEST, encoding="utf-8")
    time.sleep(0.05)
    os.utime(source, ns=(source.stat().st_atime_ns, time.time_ns() + 60_000_000_000))

    miss(build())
    memo, = memos.glob("??/*")
    rows = [line.split("\t") for line in memo.read_text(encoding="utf-8").splitlines()[4:]]
    leaf_row, = [row for row in rows if row[1] == "rsrc/leaf/leaf.kova"]
    main_row, = [row for row in rows if row[1] == "rsrc/main.kova"]
    assert leaf_row[0] == "R" and int(leaf_row[4]) == source.stat().st_size, leaf_row
    assert leaf_row[7] == hashlib.sha256(source.read_bytes()).hexdigest(), leaf_row
    assert main_row[0] == "F", main_row
    before = snapshot(root)
    hit(build())
    verified = [line for line in last_stderr.splitlines() if "verifying no-op SHA-256 " in line]
    assert any(line.endswith("/src/leaf/leaf.kova") for line in verified), verified
    if int(main_row[6]) != 0:  # Portable stamps always require byte verification.
        assert not any(line.endswith("/src/main.kova") for line in verified), verified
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
        miss(build())
        assert debug_object.is_file()
        hit(build())

    # POSIX utime cannot restore ctime. First simulate an exact stamp
    # collision by changing only the expected digest and resealing the memo.
    blake3 = runpy.run_path(str(REPO / "tests/cli/test_kpir_binary_protocol.py"))["blake3_256"]
    checksum, body = memo.read_bytes().split(b"\n", 1)
    assert blake3(body).hex().encode() == checksum
    changed = source.read_bytes().replace(b'"one"', b'"onE"')
    row = "\t".join(leaf_row).encode()
    assert body.count(row) == 1
    body = body.replace(row, row[:-64] + hashlib.sha256(changed).hexdigest().encode())
    memo.write_bytes(blake3(body).hex().encode() + b"\n" + body)
    miss(build())
    hit(build())

    # A real same-length edit with restored timestamps must also recompile.
    stat = source.stat()
    source.write_bytes(changed)
    assert source.stat().st_size == stat.st_size
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    restored = source.stat()
    assert (restored.st_atime_ns, restored.st_mtime_ns) == (stat.st_atime_ns, stat.st_mtime_ns)
    miss(build())
    program("onE")
    hit(build())

    # Changed stamps immediately invalidate racy rows, even for a touch.
    # Republish with an old stamp and retain ordinary touch reuse.
    old = time.time_ns() - 5_000_000_000
    os.utime(source, ns=(stat.st_atime_ns, old))
    time.sleep(0.05)
    miss(build())
    hit(build())
    os.utime(source, ns=(stat.st_atime_ns, old - 1_000_000_000))
    hit(build())

    extra = leaf / "extra.kova"
    extra.write_text("package leaf\npub fn extra() -> i64 { return 1 }\n", encoding="utf-8")
    miss(build())
    hit(build())
    extra.unlink()
    miss(build())
    hit(build())

    (workspace / "kova.lock").write_text("# added lockfile\n", encoding="utf-8")
    miss(build())
    hit(build())
    manifest.write_text(MANIFEST.replace("0.1.0", "0.1.1"), encoding="utf-8")
    miss(build())
    hit(build())

    miss(build(changes={"KEEL_NO_CACHE": "1"}))
    miss(build(changes={"KEEL_CACHE_ACCEL": "0"}))
    miss(build(changes={"KEEL_NOOP_FASTPATH": "0"}))
    miss(build(changes={"KEEL_CGU_COUNT": "1"}))
    miss(build(opt="-O2"))
    hit(build(opt="-O2"))
    miss(build())

    kir = root / "program.kir"
    miss(build(f"--emit-cbpir={kir}"))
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
    miss(build())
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
    miss(build())
    program("onE")
    hit(build())

    bundles = list(cache.glob("cas/std-kbm3-*.kbm3"))
    assert bundles, "stdlib input bundle was not created"
    for bundle in bundles:
        bundle.chmod(0o600)
        bundle.write_bytes(b"corrupt")
    miss(build())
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
    with tempfile.TemporaryDirectory(prefix="keel-pir-noop-") as temp:
        exercise(args.compiler.resolve(strict=True), Path(temp).resolve(), verified_pir=True)
    print("whole-build hit, CAS restore, timing schemas and invalidations verified")


if __name__ == "__main__":
    main()
