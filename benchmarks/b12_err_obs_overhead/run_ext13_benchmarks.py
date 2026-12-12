#!/usr/bin/env python3
"""KOV-1329: End-to-end Linux hardware benchmark, objdump fast-path audit,
KOV-1322 3-budget gate, and Wave A.5 cross-process PROT_READ postmortem runner.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import resource
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from typing import Any, Dict, List

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _pick_exec_dir() -> pathlib.Path:
    for base in ("/var/tmp", "/tmp"):
        cand = pathlib.Path(tempfile.mkdtemp(prefix="kova-ext13-", dir=base))
        probe = cand / "exec_probe.sh"
        probe.write_text("#!/bin/sh\nexit 0\n")
        probe.chmod(0o755)
        rc = subprocess.run([str(probe)], capture_output=True).returncode
        probe.unlink(missing_ok=True)
        if rc == 0:
            return cand
        shutil.rmtree(cand, ignore_errors=True)
    raise RuntimeError("No executable temporary directory found")


def _extract_fn_insns(objdump_text: str, symbol: str) -> List[str]:
    pat = re.compile(rf"^[0-9a-fA-F]+ <{re.escape(symbol)}>:\n(.*?)(?:\n\n|\Z)", re.M | re.S)
    m = pat.search(objdump_text)
    if not m:
        raise AssertionError(f"Symbol {symbol} not found in objdump output")
    insns: List[str] = []
    for line in m.group(1).splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            op = parts[2].strip()
            if not op.startswith("nop") and not op.startswith("cs nop") and not op.startswith("xchg   %ax,%ax"):
                insns.append(op)
    return insns


def _new_process_flight(directory: pathlib.Path, previous: set[pathlib.Path]) -> pathlib.Path:
    paths = set(directory.glob("flight-*.shm")) - previous
    assert len(paths) == 1, (directory, paths)
    return paths.pop()


def _limit_boot_descriptors() -> None:
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, hard))


def _check_shm_versions(inspect_bin: pathlib.Path, v2_file: pathlib.Path, v2: dict) -> None:
    assert v2["wire_version"] == 2 and v2["boot_contract"]["present"] is True, v2
    assert v2["primary_site_id"] == 0x132577, v2

    # Frozen little-endian v1 prefix and FatalPacketV1 at byte 232.
    legacy_file = v2_file.with_name("legacy-v1.shm")
    fixture = bytearray(304)
    struct.pack_into("<QIIII", fixture, 0, 0x4B4F5653484D3031, 1, 37, 1, 4096)
    struct.pack_into("<IIII", fixture, 232, 1, 102, 0x132577, 37)
    with legacy_file.open("wb") as stream:
        stream.write(fixture)
        stream.truncate(4 * 1024 * 1024)
    legacy = json.loads(subprocess.check_output([str(inspect_bin), str(legacy_file)], text=True))
    assert legacy["wire_version"] == 1 and legacy["boot_contract"]["present"] is False, legacy
    assert legacy["restart_gen"] == 37, legacy
    for field in ("verdict", "primary_site_id"):
        assert legacy[field] == v2[field], (legacy, v2)

    # Early boot-prefixed writers also stamped v1 at byte 520.
    prefixed_file = v2_file.with_name("boot-prefixed-v1.shm")
    shutil.copyfile(v2_file, prefixed_file)
    with prefixed_file.open("r+b") as stream:
        stream.seek(520)
        stream.write(struct.pack("<I", 1))
    prefixed = json.loads(subprocess.check_output([str(inspect_bin), str(prefixed_file)], text=True))
    assert prefixed["wire_version"] == 1, prefixed
    for field in ("boot_contract", "verdict", "primary_site_id"):
        assert prefixed[field] == v2[field], (prefixed, v2)


def run_all_benchmarks_and_slices(*, postmortem_only: bool = False) -> Dict[str, Any]:
    work = _pick_exec_dir()
    xdg_dir = work / "xdg"
    xdg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(xdg_dir, 0o700)
    env = dict(os.environ)
    env["XDG_RUNTIME_DIR"] = str(xdg_dir)

    try:
        inc_flags = [f"-I{ROOT / 'runtime/abi/include'}", f"-I{ROOT / 'runtime/native'}"]
        common_cflags = ["-std=c11", "-pthread", "-D_GNU_SOURCE", "-Wall", "-Wextra", "-Werror"]
        build_dir = pathlib.Path(os.environ.get("KOVA_TEST_BUILD_DIR", ROOT / "build"))
        runtime_archives = [build_dir / name for name in
                            ("libkova_rt_core.a", "libkeel_rt.a", "libkeel_crypto_rt.a")]
        for archive in runtime_archives:
            if not archive.is_file():
                raise FileNotFoundError(f"Build the kova target in {build_dir} to provide {archive.name}")
        runtime_link = ["-Wl,--start-group", *(str(archive) for archive in runtime_archives),
                        "-Wl,--end-group", "-ldl", "-lm"]

        objs_o2 = {}
        for src_name in ("rt_obs_stub.c", "rt_io.c", "rt_net_public.c",
                         "rt_carrier.c", "rt_debug.c", "rt_types_core.c"):
            obj = work / f"{src_name[:-2]}_o2.o"
            subprocess.run(
                ["gcc", *common_cflags, "-O2", "-ffunction-sections", "-fdata-sections", *inc_flags,
                 "-c", str(ROOT / "runtime/native" / src_name), "-o", str(obj)],
                check=True,
            )
            objs_o2[src_name] = str(obj)

        bench_src = ROOT / "benchmarks/b12_err_obs_overhead/ext13_real_linux_bench.c"
        bench_obj = work / "ext13_bench.o"
        subprocess.run(
            ["gcc", *common_cflags, "-O2", *inc_flags, "-c", str(bench_src), "-o", str(bench_obj)],
            check=True,
        )

        bench_bin = work / "ext13_real_linux_bench"
        subprocess.run(
            ["gcc", *common_cflags, "-O2", "-ffunction-sections", "-fdata-sections", *inc_flags,
             str(bench_src), *objs_o2.values(), *runtime_link, "-Wl,--gc-sections", "-o", str(bench_bin)],
            check=True,
        )

        # Build the production recorder at -O0 for the boot diagnostic.
        obs_o0 = work / "rt_carrier_o0.o"
        subprocess.run(
            ["gcc", *common_cflags, "-O0", "-ffunction-sections", "-fdata-sections", *inc_flags,
             "-c", str(ROOT / "runtime/native/rt_carrier.c"), "-o", str(obs_o0)],
            check=True,
        )
        bench_o0_bin = work / "ext13_real_linux_bench_o0"
        subprocess.run(
            ["gcc", *common_cflags, "-O0", "-ffunction-sections", "-fdata-sections", *inc_flags,
             str(bench_src), *{**objs_o2, "rt_carrier.c": str(obs_o0)}.values(),
             *runtime_link, "-Wl,--gc-sections", "-o", str(bench_o0_bin)],
            check=True,
        )

        # Build external PROT_READ postmortem CLI (`kova_inspect`)
        inspect_bin = work / "kova_inspect"
        subprocess.run(
            ["gcc", *common_cflags, "-O2", f"-I{ROOT / 'runtime/abi/include'}",
             str(ROOT / "cmd/kova_inspect/kova_inspect_linux.c"), "-o", str(inspect_bin)],
            check=True,
        )

        # Execute Wave A.5 Cross-Process PROT_READ Postmortem Slices
        kova_uid_dir = xdg_dir / "kova" / str(os.geteuid())

        production_env = dict(env, KEEL_OBS_FLIGHT_RECORDER="1")
        previous = set(kova_uid_dir.glob("flight-*.shm"))
        # Slice 1: Inspect the production recorder while two holders are contended.
        with subprocess.Popen(
            [str(bench_bin), "--mode", "child-deadlock"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=production_env,
        ) as dl_proc:
            try:
                ready = dl_proc.stdout.readline().strip()
                assert ready == "READY_DEADLOCK", ready
                dl_shm = _new_process_flight(kova_uid_dir, previous)
                dl_digest = json.loads(subprocess.check_output([str(inspect_bin), str(dl_shm)], text=True))
                dl_proc.communicate(input="\n", timeout=5)
                assert dl_proc.returncode == 0
                released = json.loads(subprocess.check_output([str(inspect_bin), str(dl_shm)], text=True))
                assert released["completeness_contract"]["has_lock_owner_table"] is False
            finally:
                if dl_proc.poll() is None:
                    dl_proc.kill()
                    dl_proc.wait(timeout=5)

        # Slice 2: Live < 5ms empty-spin livelock child
        ll_shm = kova_uid_dir / "slice_livelock.shm"
        ll_proc = subprocess.Popen(
            [str(bench_bin), "--mode", "child-livelock", str(kova_uid_dir), str(ll_shm)],
            stdout=subprocess.PIPE, text=True, env=env,
        )
        try:
            ready = ll_proc.stdout.readline().strip() if ll_proc.stdout else ""
            assert ready == "READY_LIVELOCK", f"Unexpected child livelock ready line: {ready}"
            ll_digest = json.loads(subprocess.check_output([str(inspect_bin), str(ll_shm)], text=True))
        finally:
            if ll_proc.stdout:
                ll_proc.stdout.close()
            ll_proc.send_signal(signal.SIGKILL)
            ll_proc.wait(timeout=5)

        previous = set(kova_uid_dir.glob("flight-*.shm"))
        # Slice 3: @invariant DST FatalPacketV1 crash child
        inv_proc = subprocess.Popen([str(bench_bin), "--mode", "child-invariant"], env=production_env)
        assert inv_proc.wait(timeout=5) == 134
        inv_shm = _new_process_flight(kova_uid_dir, previous)
        inv_digest = json.loads(subprocess.check_output([str(inspect_bin), str(inv_shm)], text=True))
        _check_shm_versions(inspect_bin, inv_shm, inv_digest)

        # Slice 4: Torn odd SeqLock anti-hallucination child
        torn_shm = kova_uid_dir / "slice_torn.shm"
        torn_rc = subprocess.run(
            [str(bench_bin), "--mode", "child-torn-seqlock", str(kova_uid_dir), str(torn_shm)],
            env=env,
        ).returncode
        assert torn_rc == 137
        torn_digest = json.loads(subprocess.check_output([str(inspect_bin), str(torn_shm)], text=True))

        previous = set(kova_uid_dir.glob("flight-*.shm"))
        # Slice 5: The runtime constructor writes genuine -O0 boot evidence.
        o0_proc = subprocess.Popen(
            [str(bench_o0_bin), "--mode", "child-boot-check"], env=production_env,
            preexec_fn=_limit_boot_descriptors,
        )
        assert o0_proc.wait(timeout=5) == 0
        o0_shm = _new_process_flight(kova_uid_dir, previous)
        o0_digest = json.loads(subprocess.check_output([str(inspect_bin), str(o0_shm)], text=True))
        assert o0_digest["pid"] == int(o0_shm.name.split("-")[1])

        slices = {
            "deadlock_abba": dl_digest,
            "sub_5ms_livelock": ll_digest,
            "invariant_fatal": inv_digest,
            "torn_seqlock_negative": torn_digest,
            "boot_o0_and_quota_inversion": o0_digest,
        }

        assert dl_digest["verdict"] == "deadlock_cycle_detected"
        assert dl_digest["deadlock_cycle_len"] == 2
        assert dl_digest["completeness_contract"]["attribution_permitted"] is True
        assert ll_digest["verdict"] == "sub_5ms_empty_spin_livelock"
        assert ll_digest["completeness_contract"]["attribution_permitted"] is True
        assert inv_digest["verdict"] == "invariant_fatal_violation"
        assert inv_digest["fatal_chaos_seed"] == 0xC0FFEE42D57
        assert inv_digest["fatal_transcript_hash"] == 0x7A1B2C3D4E5F6071
        assert torn_digest["verdict"] == "unknown"
        assert torn_digest["completeness_contract"]["seqlock_consistent"] is False
        assert torn_digest["completeness_contract"]["attribution_permitted"] is False
        assert o0_digest["boot_contract"]["degraded_o0"] is True
        assert o0_digest["boot_contract"]["quota_inversion"] is True

        if postmortem_only:
            return slices

        # Build Wasm Minimal object for KOV-1322 <= 8 KiB budget verification
        wasm_min_obj = work / "rt_obs_stub_wasm_min.o"
        subprocess.run(
            ["gcc", "-std=c11", "-Os", "-DKEEL_WASM_MINIMAL", "-ffunction-sections", "-fdata-sections",
             "-Wall", "-Wextra", "-Werror", *inc_flags,
             "-c", str(ROOT / "runtime/native/rt_obs_stub.c"), "-o", str(wasm_min_obj)],
            check=True,
        )
        size_out = subprocess.check_output(["size", str(wasm_min_obj)], text=True)
        size_lines = [ln.strip() for ln in size_out.strip().splitlines() if ln.strip()]
        wasm_dec_bytes = int(size_lines[-1].split()[3])

        # Inspect objdump -d for KOV-1322 zero fast-path instruction delta & Trap 2/3 assembly proof
        objdump_obj = subprocess.check_output(["objdump", "-d", str(bench_obj)], text=True)
        objdump_bin = subprocess.check_output(["objdump", "-d", str(bench_bin)], text=True)

        ok_base_insns = _extract_fn_insns(objdump_obj, "fastpath_ok_baseline")
        ok_werr_insns = _extract_fn_insns(objdump_obj, "fastpath_ok_with_w_err")
        fast_path_extra_insns = len(ok_werr_insns) - len(ok_base_insns)

        rspin_trap_insns = _extract_fn_insns(objdump_bin, "rspin_trap_64b_atomic_fetch_add")
        rspin_landed_insns = _extract_fn_insns(objdump_bin, "rspin_landed_128b_single_writer")
        rspin_trap_locks = sum(1 for i in rspin_trap_insns if i.startswith("lock "))
        rspin_landed_locks = sum(1 for i in rspin_landed_insns if i.startswith("lock "))

        rholder_trap_insns = _extract_fn_insns(objdump_bin, "rholder_trap_2line_precas_lock")
        rholder_landed_insns = _extract_fn_insns(objdump_bin, "keel_mutex_holder64_try_or_contend")

        # Run full C11 Linux performance benchmarks
        bench_stdout = subprocess.check_output([str(bench_bin)], env=env, text=True)
        bench_json = json.loads(bench_stdout)

        report = {
            "benchmarks": bench_json,
            "objdump_audit": {
                "ok_baseline_insns": len(ok_base_insns),
                "ok_with_w_err_insns": len(ok_werr_insns),
                "fast_path_extra_insns": fast_path_extra_insns,
                "rspin_trap_lock_prefix_count": rspin_trap_locks,
                "rspin_landed_lock_prefix_count": rspin_landed_locks,
                "rholder_trap_fastpath_insns": len(rholder_trap_insns),
                "rholder_landed_fastpath_insns": len(rholder_landed_insns),
            },
            "wasm_minimal_budget": {
                "rt_obs_stub_wasm_min_bytes": wasm_dec_bytes,
                "budget_max_bytes": 8192,
                "within_budget": wasm_dec_bytes <= 8192,
            },
            "wave_a5_slices": slices,
        }

        # Enforce hard assertions
        assert fast_path_extra_insns == 0, f"Expected 0 extra fast-path insns, got {fast_path_extra_insns}"
        assert rspin_trap_locks >= 2 and rspin_landed_locks == 0
        assert len(rholder_landed_insns) < len(rholder_trap_insns)
        assert wasm_dec_bytes <= 8192
        assert bench_json["kov1322_budgets"]["always_on_overhead_pct"] < 2.0

        return report
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    rep = run_all_benchmarks_and_slices(postmortem_only=sys.argv[1:] == ["--postmortem-only"])
    json.dump(rep, sys.stdout, indent=2)
    sys.stdout.write("\n")
