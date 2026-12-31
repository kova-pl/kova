#!/usr/bin/env python3
"""Cross-OS bit-identity verifier for the DS-1 deterministic simulation torture suite.

Builds `tests/sim/det_sched_torture.kova` once into a temporary directory, runs it across
5 canonical seeds with 2 fresh-process repeats per seed, independently verifies the `KST1`
binary framing, rolling SHA-256 chain (`H0`, `Hi`), `KSS1` state digest, real runtime &
DS-1 guard return codes, and byte-for-byte repeatability.

By default, compares against the committed golden receipt
`tests/sim/golden/ds1_parity_golden.json` and exits non-zero if missing or mismatched.
Use `--write-golden` to regenerate the receipt or `--repeats-only` for local-only checks.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from typing import Any

DEFAULT_SEEDS: tuple[int, ...] = (
    0,
    42,
    0x5555555555555555,
    0x0000000000001001,
    0xFFFFFFFFFFFFFFFF,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = REPO_ROOT / "tests" / "sim" / "det_sched_torture.kova"
DEFAULT_GOLDEN = REPO_ROOT / "tests" / "sim" / "golden" / "ds1_parity_golden.json"
DEFAULT_KOVA = Path("/tmp/kova-052-fresh/kova")


def _read_u32_be(buf: bytes, off: int) -> tuple[int, int]:
    return struct.unpack_from(">I", buf, off)[0], off + 4


def _read_u64_be(buf: bytes, off: int) -> tuple[int, int]:
    return struct.unpack_from(">Q", buf, off)[0], off + 8


def _read_len_str(buf: bytes, off: int) -> tuple[str, int]:
    n, off = _read_u32_be(buf, off)
    raw = buf[off : off + n]
    if len(raw) != n:
        raise ValueError(f"truncated length-prefixed string at offset {off}")
    return raw.decode("utf-8"), off + n


def verify_kst1_and_kss1(
    trace_bytes: bytes,
    state_bytes: bytes,
    expected_seed: int,
) -> dict[str, Any]:
    """Independently parse KST1 v3 trace & KSS1 v3 state and recompute rolling SHA-256."""
    if len(trace_bytes) < 4 or trace_bytes[:4] != b"KST1":
        raise ValueError("missing KST1 magic header")
    if len(state_bytes) < 4 or state_bytes[:4] != b"KSS1":
        raise ValueError("missing KSS1 magic header")

    off = 4
    version = struct.unpack_from(">H", trace_bytes, off)[0]
    off += 2
    if version != 3:
        raise ValueError(f"unsupported KST1 version: {version}")

    contract, off = _read_len_str(trace_bytes, off)
    workload, off = _read_len_str(trace_bytes, off)
    scenario, off = _read_len_str(trace_bytes, off)
    if (contract, workload, scenario) != ("ds1", "det_sched_torture", "full_matrix_v3"):
        raise ValueError(f"unexpected header identity: {(contract, workload, scenario)}")

    root_seed = trace_bytes[off : off + 32]
    off += 32
    expected_root_seed = b"\x00" * 24 + struct.pack(">Q", expected_seed)
    if root_seed != expected_root_seed:
        raise ValueError(f"root seed mismatch for seed={expected_seed}")

    policy = trace_bytes[off]
    off += 1
    if policy != 1:
        raise ValueError(f"unexpected scheduler policy: {policy}")

    max_microturns, off = _read_u64_be(trace_bytes, off)
    max_events, off = _read_u64_be(trace_bytes, off)

    rolling = hashlib.sha256(trace_bytes[:off]).digest()
    event_count = 0
    saw_terminal = False
    terminal_state_sha = b""
    terminal_codes: tuple[int, int, int, int, int] = (0, 0, 0, 0, 0)
    last_vt = 0

    while off < len(trace_bytes):
        rec_len, off = _read_u32_be(trace_bytes, off)
        rec = trace_bytes[off : off + rec_len]
        if len(rec) != rec_len:
            raise ValueError(f"truncated KST1 record at offset {off}")
        off += rec_len

        h = hashlib.sha256()
        h.update(rolling)
        h.update(struct.pack(">I", rec_len))
        h.update(rec)
        rolling = h.digest()

        if saw_terminal:
            raise ValueError("unexpected trailing record after KST1 terminal record")

        if rec_len > 0 and rec[0] == 0xFF and rec_len == 69:
            t_events = struct.unpack_from(">Q", rec, 1)[0]
            _t_vt = struct.unpack_from(">Q", rec, 9)[0]
            terminal_codes = struct.unpack_from(">IIIII", rec, 17)
            terminal_state_sha = rec[37:69]
            if t_events != event_count:
                raise ValueError(f"terminal event_count mismatch: {t_events} != {event_count}")
            saw_terminal = True
        else:
            if rec_len < 54:
                raise ValueError(f"event record too short: {rec_len}")
            ev_idx, vt_ns, _mt, _tid, _seq = struct.unpack_from(">QQQQQ", rec, 0)
            if ev_idx != event_count:
                raise ValueError(f"non-contiguous event_index: {ev_idx} != {event_count}")
            if vt_ns < last_vt:
                raise ValueError(f"virtual clock regression at event {ev_idx}: {vt_ns} < {last_vt}")
            last_vt = vt_ns
            _kind = struct.unpack_from(">H", rec, 40)[0]
            _res_id = struct.unpack_from(">Q", rec, 42)[0]
            payload_len = struct.unpack_from(">I", rec, 50)[0]
            if 54 + payload_len != rec_len:
                raise ValueError(f"event payload length mismatch at event {ev_idx}")
            event_count += 1

    if not saw_terminal:
        raise ValueError("missing KST1 terminal record")

    state_sha = hashlib.sha256(state_bytes).digest()
    if state_sha != terminal_state_sha:
        raise ValueError("KST1 terminal state_sha256 does not match KSS1 bytes")

    # Exact real runtime guard outcomes:
    # (sim_cap_active_ok, sim_cap_restored_ok, SpawnErr.Canceled, SimUniverse cap=256, TaskMgr.pump(-1)=0xFFFFFFFF)
    if terminal_codes != (1, 1, 4, 256, 0xFFFFFFFF):
        raise ValueError(f"unexpected real runtime guard return codes: {terminal_codes}")

    return {
        "contract_version": contract,
        "workload_id": workload,
        "scenario_id": scenario,
        "events": event_count,
        "trace_bytes": len(trace_bytes),
        "state_bytes": len(state_bytes),
        "max_microturns": max_microturns,
        "max_events": max_events,
        "guard_codes": list(terminal_codes),
        "trace_sha256": rolling.hex(),
        "state_sha256": state_sha.hex(),
        "file_sha256": hashlib.sha256(trace_bytes).hexdigest(),
    }


def parse_summary_line(stdout: str) -> dict[str, str]:
    for line in reversed(stdout.strip().splitlines()):
        if line.startswith("SEED="):
            out: dict[str, str] = {}
            for tok in line.split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    out[k] = v
            return out
    raise ValueError(f"no SEED=... summary line in output:\n{stdout}")


def compile_harness(kova: Path, source: Path, out_bin: Path, std_dir: Path, source_root: Path) -> None:
    env = os.environ.copy()
    env.pop("KOVA_TEST_SEED", None)
    env["KOVA_STD_DIR"] = str(std_dir)
    env["KOVA_SOURCE_ROOT"] = str(source_root)
    cmd = [str(kova), "build", str(source), "-o", str(out_bin)]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(
            f"failed to compile {source} (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )


def run_once(binary: Path, seed: int, trace_path: Path, state_path: Path) -> tuple[dict[str, str], bytes, bytes]:
    env = os.environ.copy()
    env.pop("KOVA_TEST_SEED", None)
    cmd = [
        str(binary),
        "--seed",
        str(seed),
        "--trace-out",
        str(trace_path),
        "--state-out",
        str(state_path),
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(
            f"harness failed for seed={seed} (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    summary = parse_summary_line(proc.stdout)
    return summary, trace_path.read_bytes(), state_path.read_bytes()


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify DS-1 cross-OS deterministic simulation parity")
    parser.add_argument("--kova", type=Path, default=DEFAULT_KOVA, help="Path to kova compiler")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="Path to det_sched_torture.kova")
    parser.add_argument("--std-dir", type=Path, default=REPO_ROOT / "std", help="KOVA_STD_DIR path")
    parser.add_argument("--source-root", type=Path, default=REPO_ROOT, help="KOVA_SOURCE_ROOT path")
    parser.add_argument("--binary", type=Path, default=None, help="Use an already-built binary instead of compiling")
    parser.add_argument("--seeds", type=str, default=None, help="Comma-separated uint64 seeds")
    parser.add_argument("--repeats", type=int, default=2, help="Fresh-process repeats per seed (default: 2)")
    parser.add_argument("--write-golden", type=Path, default=None, help="Write canonical JSON golden receipt")
    parser.add_argument("--compare-golden", type=Path, default=None, help="Override golden JSON path to compare against")
    parser.add_argument("--repeats-only", action="store_true", help="Skip default golden comparison (host repeatability only)")
    args = parser.parse_args()

    if args.repeats < 2:
        print("ERROR: --repeats must be >= 2 to verify host repeatability", file=sys.stderr)
        return 2
    if args.repeats_only and args.compare_golden is not None:
        print("ERROR: --repeats-only cannot be combined with --compare-golden", file=sys.stderr)
        return 2

    # Default ON: compare against the committed golden receipt unless explicitly writing or --repeats-only.
    compare_path: Path | None
    if args.compare_golden is not None:
        compare_path = args.compare_golden
    elif args.repeats_only or args.write_golden is not None:
        compare_path = None
    else:
        compare_path = DEFAULT_GOLDEN

    if compare_path is not None and not compare_path.is_file():
        print(f"FAIL: required golden receipt missing: {compare_path}", file=sys.stderr)
        return 2

    if args.seeds:
        seeds = tuple(int(s.strip(), 0) for s in args.seeds.split(",") if s.strip())
    else:
        seeds = DEFAULT_SEEDS

    with tempfile.TemporaryDirectory(prefix="kova-ds1-parity-") as tmp:
        tmp_dir = Path(tmp)
        if args.binary is not None:
            binary = args.binary
        else:
            suffix = ".exe" if os.name == "nt" else ""
            binary = tmp_dir / f"det_sched_torture{suffix}"
            compile_harness(args.kova, args.source, binary, args.std_dir, args.source_root)

        entries: list[dict[str, Any]] = []
        for seed in seeds:
            ref_summary: dict[str, str] | None = None
            ref_trace: bytes | None = None
            ref_state: bytes | None = None
            ref_verified: dict[str, Any] | None = None

            for rep in range(args.repeats):
                trace_path = tmp_dir / f"s{seed}_r{rep}.kst"
                state_path = tmp_dir / f"s{seed}_r{rep}.kss"
                summary, trace_bytes, state_bytes = run_once(binary, seed, trace_path, state_path)
                verified = verify_kst1_and_kss1(trace_bytes, state_bytes, seed)

                if summary.get("SEED") != str(seed):
                    print(f"FAIL seed={seed} rep={rep}: printed SEED mismatch {summary.get('SEED')}", file=sys.stderr)
                    return 1
                if int(summary["EVENTS"]) != verified["events"]:
                    print(f"FAIL seed={seed} rep={rep}: EVENTS mismatch", file=sys.stderr)
                    return 1
                if summary["TRACE_SHA256"] != verified["trace_sha256"]:
                    print(f"FAIL seed={seed} rep={rep}: TRACE_SHA256 mismatch vs independent KST1 chain", file=sys.stderr)
                    return 1
                if summary["STATE_SHA256"] != verified["state_sha256"]:
                    print(f"FAIL seed={seed} rep={rep}: STATE_SHA256 mismatch vs KSS1 bytes", file=sys.stderr)
                    return 1
                if summary["FILE_SHA256"] != verified["file_sha256"]:
                    print(f"FAIL seed={seed} rep={rep}: FILE_SHA256 mismatch vs trace bytes", file=sys.stderr)
                    return 1

                if ref_trace is None:
                    ref_summary = summary
                    ref_trace = trace_bytes
                    ref_state = state_bytes
                    ref_verified = verified
                else:
                    if trace_bytes != ref_trace:
                        print(f"FAIL seed={seed} rep={rep}: non-deterministic KST1 bytes across repeat!", file=sys.stderr)
                        return 1
                    if state_bytes != ref_state:
                        print(f"FAIL seed={seed} rep={rep}: non-deterministic KSS1 bytes across repeat!", file=sys.stderr)
                        return 1
                    if summary != ref_summary:
                        print(f"FAIL seed={seed} rep={rep}: non-deterministic summary line across repeat!", file=sys.stderr)
                        return 1

            assert ref_verified is not None
            entries.append({
                "seed": str(seed),
                "events": ref_verified["events"],
                "trace_bytes": ref_verified["trace_bytes"],
                "state_bytes": ref_verified["state_bytes"],
                "guard_codes": ref_verified["guard_codes"],
                "trace_sha256": ref_verified["trace_sha256"],
                "state_sha256": ref_verified["state_sha256"],
                "file_sha256": ref_verified["file_sha256"],
            })
            print(
                f"SEED={seed} EVENTS={ref_verified['events']} "
                f"TRACE_SHA256={ref_verified['trace_sha256']} "
                f"STATE_SHA256={ref_verified['state_sha256']} "
                f"FILE_SHA256={ref_verified['file_sha256']} "
                f"REPEATS={args.repeats} OK"
            )

    receipt = {
        "schema": "kova.sim.ds1.golden.v3",
        "contract_version": "ds1",
        "workload_id": "det_sched_torture",
        "scenario_id": "full_matrix_v3",
        "seed_count": len(entries),
        "seeds": entries,
    }

    if args.write_golden is not None:
        args.write_golden.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(receipt, indent=2, sort_keys=False) + "\n"
        args.write_golden.write_bytes(payload.encode("utf-8"))
        print(f"WROTE_GOLDEN={args.write_golden}")

    if compare_path is not None:
        expected = json.loads(compare_path.read_text(encoding="utf-8"))
        if expected != receipt:
            print(f"FAIL: golden parity mismatch against {compare_path}", file=sys.stderr)
            exp_map = {e["seed"]: e for e in expected.get("seeds", [])}
            got_map = {e["seed"]: e for e in receipt["seeds"]}
            for seed_key in sorted(set(exp_map) | set(got_map), key=lambda x: int(x)):
                if exp_map.get(seed_key) != got_map.get(seed_key):
                    print(f"  DIFF seed={seed_key}:", file=sys.stderr)
                    print(f"    expected={exp_map.get(seed_key)}", file=sys.stderr)
                    print(f"    actual  ={got_map.get(seed_key)}", file=sys.stderr)
            return 1
        print(f"GOLDEN_PARITY_OK={compare_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
