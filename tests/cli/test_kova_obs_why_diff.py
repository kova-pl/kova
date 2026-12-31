"""End-to-end CLI/JSON/Agent/Text tests for `kova obs why` & `kova obs diff` (KOV-1888).

Covers all 4 required sample classes on the same wait/stall scenario:
  1. Legacy task hint without a winning event -> candidate
  2. Missing wakeup / broken edge -> distinguishes `candidate` vs `unknown` (never fabricates confirmed causality)
  3. Clock / timestamp drift -> `clock_drift_degraded` (downgraded confidence, explicit drift flag, wait_us withheld)
  4. Incompatible build / schema / registry versions -> `diff` refuses and forbids numeric delta (`delta: null`, non-zero exit)
Plus real compiled runtime post-commit wait-chain capture (`#949` `kova_obs_lock_edge` + `kova_obs_wait_edge`).
"""

import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zlib


KOVA_EXE = "build/kova.exe" if os.name == "nt" else "build/kova"
KOVA_BIN = Path(os.environ.get("KOVA_BIN", Path(__file__).resolve().parents[2] / KOVA_EXE)).resolve()
BUILD_ID_A = bytes(range(1, 17))
BUILD_ID_B = bytes(range(17, 33))


def make_kobs(
    records,
    *,
    build_id=BUILD_ID_A,
    build_id_kind=2,
    abi_major=2,
    abi_minor=0,
    registry_version=2,
    dropped_events=0,
    clock_kind=1,
    flags=1,
    worker_id=7,
    ticks_per_second=10**9,
):
    """Build a deterministic KOBS v2 binary recording.

    Each record tuple is (delta_ticks, kind, flags, task_id, loc_id, arg0, arg1).
    """
    capacity = 64
    data = bytearray(128 + capacity * 32)
    struct.pack_into("<4sBBHHBBI", data, 0, b"KOBS", abi_major, abi_minor, 128, 1, build_id_kind, len(build_id), registry_version)
    data[24:24 + len(build_id)] = build_id
    struct.pack_into("<QQ", data, 56, ticks_per_second, len(records))
    struct.pack_into("<IIQHHI", data, 104, worker_id, capacity, dropped_events, 32, clock_kind, flags)
    for i, (delta, kind, rflags, task_id, loc_id, arg0, arg1) in enumerate(records):
        struct.pack_into("<IHHIIQQ", data, 128 + i * 32, delta, kind, rflags, task_id, loc_id, arg0, arg1)
    return bytes(data)


def typed_wake(*, marker=None, incarnation=9, binding=3, flags=0x417, associated=True):
    """One v3 producer, retained sequence 0..n, dense identity and extension tables."""
    kinds = [0x1003, 0x110a] + ([] if marker is None else [marker]) + [0x110b]
    n = len(kinds)
    data = bytearray(256 + n * 176)
    struct.pack_into("<4sHHHBBI", data, 0, b"KOBS", 3, 256, 1, 2, 16, 3)
    data[24:40] = BUILD_ID_A
    struct.pack_into("<QQQQ", data, 56, 10**9, n, 1000, 100000)
    struct.pack_into("<IIQHHI", data, 104, 7, 256, 0, 32, 1, 1)
    struct.pack_into("<QQQI", data, 128, 0, 1000, 2**64 - 1, 1)
    struct.pack_into("<4Q", data, 160, 1000, 100000, 0, 1)
    struct.pack_into("<5Q4I", data, 192, 41, 1, 1, 0, 100000, 3, n, n, n)
    struct.pack_into("<I", data, 252, zlib.crc32(data[:256]))
    for i, kind in enumerate(kinds):
        token = 0x4000 + i
        runnable = kind == 0x110b
        record_flags = 0x8000 if associated and kind != marker else 0
        struct.pack_into("<IHHIIQQ", data, 256 + 32*i, 1000*i, kind, record_flags,
                         token, 1, int(runnable), 1000*(i+1))
        identity = 256 + 32*n + 64*i
        struct.pack_into("<QQ", data, identity, 101, 11)
        struct.pack_into("<I", data, identity+56, token)
        if kind != marker:
            at = 256 + 96*n + 80*i
            struct.pack_into("<4Q", data, at, 0 if i == 0 else 123, 42,
                             incarnation if runnable else 9, 77)
            if runnable:
                struct.pack_into("<Q", data, at+48, 1)
                struct.pack_into("<II", data, at+64, 7, binding)
            struct.pack_into("<H", data, at+78, flags if runnable else (0x456 if i else 0x414))
    return data


def make_symbols(build_id=BUILD_ID_A):
    name, path = b"orders::acquire_book", b"/home/private/orders.kova"
    header = struct.pack("<8sHHBBH32s5I12x", b"KOVSYM01", 1, 1, 2, len(build_id), 0, build_id,
                         2, 0, 1, 1, len(name + path))
    locations = b"".join(struct.pack("<5I", 0, 0, line, 7, 0) for line in (42, 88))
    return header + locations + struct.pack("<4I", 0, len(name), len(name), len(path)) + name + path


REAL_WAIT_CHAIN_FIXTURE = """
extern "C" fn kova_obs_ring_acquire_worker(id: u32) -> usize
extern "C" fn kova_obs_lock_edge(kind: u16, task: u32, loc: u32, lock: usize, gen: u64)
extern "C" fn kova_obs_wait_edge(task: u32, arg: u64, gen: u64, waking: bool, reason: u8)
extern "C" fn kova_obs_ring_freeze(kind: u32, task: u64, out: usize) -> bool
extern "C" fn kova_obs_ring_shutdown()

fn main() -> i64 {
    if unsafe { kova_obs_ring_acquire_worker(3) } == 0 { return 1 }
    defer { unsafe { kova_obs_ring_shutdown() } }
    let lock_addr: usize = 0x9001
    // Real post-commit wait-chain sequence matching #949 rt_sched.c / sync/obs.kova:
    // Holder task 202 acquires lock -> waiter task 101 contends & parks (gen=7) -> holder releases & wakes waiter (gen=7).
    unsafe {
        kova_obs_lock_edge(0x100a, 202, 0, lock_addr, 7)
        kova_obs_lock_edge(0x1009, 101, 0, lock_addr, 7)
        kova_obs_wait_edge(101, lock_addr as u64, 7, false, 2)
        kova_obs_lock_edge(0x100b, 202, 0, lock_addr, 7)
        kova_obs_wait_edge(101, 202, 7, true, 2)
    }
    if !unsafe { kova_obs_ring_freeze(0x1004, 101, 0) } { return 2 }
    return 0
}
"""


class KovaObsWhyDiffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kova_obs_why_diff_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = dict(os.environ, KOVA_DAEMON="0", KOVA_OBS_SYMBOL_INDEX=str(self.root / "index.json"))
        self.sym_a = self.root / "build_a.kova_sym"
        self.sym_a.write_bytes(make_symbols(BUILD_ID_A))

    def run_obs(self, *args, expect_rc=0):
        res = subprocess.run([KOVA_BIN, "obs", *args], env=self.env, capture_output=True, text=True, timeout=240)
        self.assertEqual(res.returncode, expect_rc, (args, res.returncode, res.stdout, res.stderr))
        return res

    def assert_all_traceable(self, payload, expected_bundle, expected_build_hex):
        exps = payload.get("explanations", [])
        self.assertGreater(len(exps), 0, payload)
        for item in exps:
            ref = item.get("evidence_ref")
            self.assertIsInstance(ref, dict, item)
            self.assertEqual(ref.get("bundle"), expected_bundle, item)
            self.assertEqual(ref.get("build_id"), expected_build_hex, item)
            self.assertIn("kind", ref)
            if ref["kind"] != "bundle_slice":
                self.assertIn("seq", ref)
                self.assertIn("event_id", ref)
                self.assertIn("task_id", ref)
                self.assertIn("resource_id", ref)
                self.assertIn("wait_gen", ref)

    def test_typed_wake_index_and_why(self):
        cap = self.root / "typed.kobs"
        cap.write_bytes(typed_wake())
        result = json.loads(self.run_obs("why", cap, "--stuck", "--format", "json").stdout)
        self.assertEqual(result["classification"], "confirmed_causal", result)
        self.assertEqual(result["confirmed_wake_origin"],
                         {"producer": str((3 << 32) | 7), "sequence": "1"})
        self.assertEqual(result["confirmed_wait_duration"], 2000)
        self.assertEqual(result["root_blocker_task_id"], "0")
        ref = result["explanations"][0]["evidence_ref"]
        self.assertEqual((ref["wait_gen"], ref["resource_id"]), ("77", "42"))
        for fault in (dict(incarnation=8), dict(binding=4), dict(flags=0x415),
                      dict(associated=False), dict(marker=0x111b), dict(marker=0x111c)):
            with self.subTest(fault=fault):
                cap.write_bytes(typed_wake(**fault))
                bad = json.loads(self.run_obs("why", cap, "--stuck", "--format", "json").stdout)
                self.assertNotEqual(bad["classification"], "confirmed_causal")
                self.assertIsNone(bad["confirmed_wake_origin"])
                if fault.get("marker") == 0x111b:
                    self.assertEqual(bad["classification"], "clock_drift_degraded")
                if fault.get("marker") == 0x111c:
                    self.assertEqual(bad["coverage"], "partial")
                if "marker" in fault:
                    self.assertIsNone(bad["confirmed_wait_duration"])

    def test_typed_markers_in_legacy_recordings(self):
        cap = self.root / "unsupported.kobs"
        for kind in (0x111b, 0x111c, 0x110a):
            cap.write_bytes(make_kobs([(0, 0x1003, 0, 101, 1, 55, 7),
                                       (1, kind, 0, 101, 1, 0, 7),
                                       (2, 0x1004, 0, 101, 1, 88, 7)]))
            result = json.loads(self.run_obs("why", cap, "--stuck", "--format", "json").stdout)
            self.assertIsNone(result["confirmed_wait_duration"])
            self.assertIsNone(result["confirmed_wake_origin"])
            self.assertEqual(result["clock_drift_detected"], kind == 0x111b)

    def test_class1_legacy_waker_is_only_a_hint(self):
        # Complete post-commit lock + wait + release + wake chain on lock 0x9001, wait_gen=7.
        records = [
            (100_000, 0x100a, 0, 202, 2, 0x9001, 7),      # lock_acquire by holder 202
            (200_000, 0x1009, 0, 101, 2, 0x9001, 7),      # lock_contended by waiter 101
            (250_000, 0x1003, 2, 101, 2, 0xaaaa, 7),      # park (hashed target; linked via wait_gen=7 to lock_contended!)
            (1_700_000, 0x100b, 0, 202, 2, 0x9001, 7),    # lock_release by holder 202
            (1_750_000, 0x1004, 2, 101, 2, 202, 7),       # unpark woken=101, waker=202, wait_gen=7
        ]
        cap = self.root / "complete.kobs"
        cap.write_bytes(make_kobs(records))

        for fmt in ("json", "agent"):
            res = self.run_obs("why", cap, "--stuck", "--symbols", self.sym_a, "--format", fmt)
            self.assertNotIn("/home/", res.stdout)
            data = json.loads(res.stdout)
            self.assertEqual(data["kind"], "obs_why")
            self.assertEqual(data["classification"], "candidate")
            self.assertEqual(data["confidence"], "medium")
            self.assertEqual(data["coverage"], "complete")
            self.assertEqual(data["target_task_id"], "101")
            self.assertEqual(data["root_blocker_task_id"], "202")
            self.assertEqual(data["wait_us"], 1500)
            self.assertEqual(data["confirmed_wait_duration"], 1500000)
            self.assertEqual(data["observed_resource_holder"]["task_id64"], "202")
            self.assertIsNone(data["confirmed_wake_origin"])
            self.assertEqual(data["duration_grade"], "confirmed")
            self.assertEqual(data["holder_grade"], "observed")
            self.assertEqual(data["wake_grade"], "candidate")
            self.assertIn("wake_provenance_missing", data["reasons"])
            self.assertFalse(data["missing_wakeup"])
            self.assertFalse(data["clock_drift_detected"])
            self.assert_all_traceable(data, "complete.kobs", BUILD_ID_A.hex())
            roles = {it["role"] for it in data["explanations"]}
            self.assertTrue({"wait_begin", "lock_holder", "wake_edge"}.issubset(roles), roles)
            self.assertEqual(data["explanations"][0]["evidence_ref"]["loc"], "orders.kova:88:7")
            self.assertEqual(data["explanations"][0]["evidence_ref"]["fn"], "orders::acquire_book")

        # Text format & tight agent budget enforcement.
        txt = self.run_obs("why", "--capture", f"file:{cap}", "--format", "text").stdout
        self.assertIn("classification=candidate", txt)
        self.assertIn("confidence=medium", txt)
        tight = self.run_obs("why", cap, "--format=agent", "--budget", "120").stdout
        self.assertLessEqual(len(tight.encode("utf-8")), 480)
        tight_data = json.loads(tight)
        self.assertEqual(tight_data["classification"], "candidate")
        self.assertTrue(tight_data["truncated"])

    def test_class2_missing_wakeup_candidate_vs_unknown(self):
        # 2a. Candidate: holder acquired lock + waiter parked (gen=7), wake is MISSING (only mismatched gen=99 unpark!).
        cand_records = [
            (100_000, 0x100a, 0, 202, 2, 0x9001, 7),
            (200_000, 0x1009, 0, 101, 2, 0x9001, 7),
            (250_000, 0x1003, 2, 101, 2, 0xaaaa, 7),
            (900_000, 0x1004, 2, 101, 2, 202, 99),        # wrong wait_gen -> MUST NOT close gen=7!
        ]
        cand_cap = self.root / "missing_wake_candidate.kobs"
        cand_cap.write_bytes(make_kobs(cand_records))
        cand_data = json.loads(self.run_obs("why", cand_cap, "--json").stdout)
        self.assertEqual(cand_data["classification"], "candidate")
        self.assertEqual(cand_data["confidence"], "medium")
        self.assertEqual(cand_data["coverage"], "partial")
        self.assertTrue(cand_data["missing_wakeup"])
        self.assertEqual(cand_data["observed_resource_holder"]["task_id64"], "202")
        self.assertIsNone(cand_data["confirmed_wake_origin"])
        self.assertIsNone(cand_data["confirmed_wait_duration"])
        self.assertEqual(cand_data["root_blocker_task_id"], "0")
        self.assertNotEqual(cand_data["classification"], "confirmed_causal")
        self.assert_all_traceable(cand_data, "missing_wake_candidate.kobs", BUILD_ID_A.hex())
        cand_roles = {it["role"] for it in cand_data["explanations"]}
        self.assertIn("candidate_blocker", cand_roles)
        self.assertIn("missing_wakeup", cand_roles)

        # 2b. UNKNOWN: park with no holder & missing wake + dropped events.
        unk_records = [
            (250_000, 0x1003, 3, 101, 2, 0x7777, 11),
        ]
        unk_cap = self.root / "missing_wake_unknown.kobs"
        unk_cap.write_bytes(make_kobs(unk_records, dropped_events=5))
        unk_data = json.loads(self.run_obs("why", unk_cap, "--json").stdout)
        self.assertEqual(unk_data["classification"], "unknown")
        self.assertEqual(unk_data["confidence"], "low")
        self.assertEqual(unk_data["coverage"], "partial")
        self.assertTrue(unk_data["missing_wakeup"])
        self.assertEqual(unk_data["root_blocker_task_id"], "0")
        self.assert_all_traceable(unk_data, "missing_wake_unknown.kobs", BUILD_ID_A.hex())
        self.assertIn("missing_wakeup", {it["role"] for it in unk_data["explanations"]})

        # 2c. UNKNOWN: orphan unpark with missing park (broken edge).
        orphan_cap = self.root / "orphan_unpark.kobs"
        orphan_cap.write_bytes(make_kobs([(500_000, 0x1004, 2, 101, 2, 202, 7)]))
        orphan_data = json.loads(self.run_obs("why", orphan_cap, "--json").stdout)
        self.assertEqual(orphan_data["classification"], "unknown")
        self.assertIn("missing_wait_begin", {it["role"] for it in orphan_data["explanations"]})
        self.assert_all_traceable(orphan_data, "orphan_unpark.kobs", BUILD_ID_A.hex())

        # 2d. Released prior holder (task 500 acquired & released before task 101 parked) MUST NOT be blamed as candidate!
        released_holder_records = [
            (100_000, 0x100a, 0, 500, 2, 0x9001, 1),
            (150_000, 0x100b, 0, 500, 2, 0x9001, 1),      # released prior to wait!
            (200_000, 0x1009, 0, 101, 2, 0x9001, 2),
            (250_000, 0x1003, 2, 101, 2, 0x9001, 2),      # missing wake; no active holder!
        ]
        rel_cap = self.root / "released_holder.kobs"
        rel_cap.write_bytes(make_kobs(released_holder_records))
        rel_data = json.loads(self.run_obs("why", rel_cap, "--json").stdout)
        self.assertEqual(rel_data["classification"], "unknown")
        self.assertEqual(rel_data["root_blocker_task_id"], "0")
        self.assertTrue(rel_data["missing_wakeup"])

        # 2e. Earlier completed wait (gen=1) MUST NOT hide subsequent stuck wait (gen=2)!
        active_stall_records = [
            (100_000, 0x1003, 2, 101, 2, 0x9001, 1),
            (200_000, 0x1004, 2, 101, 2, 202, 1),         # gen=1 completed cleanly
            (300_000, 0x1003, 2, 101, 2, 0x9001, 2),      # gen=2 stuck (missing wake)
        ]
        stall_cap = self.root / "completed_then_stuck.kobs"
        stall_cap.write_bytes(make_kobs(active_stall_records))
        stall_data = json.loads(self.run_obs("why", stall_cap, "--json").stdout)
        self.assertEqual(stall_data["classification"], "unknown")
        self.assertTrue(stall_data["missing_wakeup"])
        self.assertEqual(stall_data["explanations"][0]["evidence_ref"]["wait_gen"], "2")

    def test_holder_never_supplies_wake_provenance(self):
        cap = self.root / "holder.kobs"
        lock = 9007199254741003
        rows = [(1, 0x100a, 0, 202, 2, lock, 7),
                (2, 0x1003, 0, 101, 2, lock, 8),
                (3, 0x1004, 0, 101, 2, 0, 8),
                (4, 0x1003, 0, 103, 2, lock, 9),
                (5, 0x100b, 0, 202, 2, lock, 7),
                (6, 0x100a, 0, 303, 2, lock, 8),
                (7, 0x1004, 0, 103, 2, 0, 9)]
        for count in (3, 7):
            cap.write_bytes(make_kobs(rows[:count]))
            data = json.loads(self.run_obs("why", cap, "--format=agent").stdout)
            self.assertEqual(data["root_blocker_task_id"], "0")
            self.assertEqual(data["observed_resource_holder"]["task_id64"], "202")
            self.assertEqual(data["explanations"][0]["evidence_ref"]["resource_id"], str(lock))
            self.assertIsNone(data["confirmed_wake_origin"])
            self.assertEqual(data["wake_grade"], "unknown")
        cap.write_bytes(make_kobs(rows + [rows[-1]]))
        bad = json.loads(self.run_obs("why", cap, "--json").stdout)
        self.assertIsNone(bad["confirmed_wait_duration"])
        self.assertIn("ambiguous_wait", bad["reasons"])
        cap.write_bytes(make_kobs(rows[:3], dropped_events=1))
        lost = json.loads(self.run_obs("why", cap, "--json").stdout)
        self.assertIsNone(lost["observed_resource_holder"])
        self.assertIsNone(lost["confirmed_wait_duration"])

    def test_class3_clock_timestamp_drift(self):
        # Same wait/stall chain, except unpark tick regresses BEFORE park tick (200_000 < 500_000 -> -300_000ns drift!).
        drifted_records = [
            (100_000, 0x100a, 0, 202, 2, 0x9001, 7),
            (450_000, 0x1009, 0, 101, 2, 0x9001, 7),
            (500_000, 0x1003, 2, 101, 2, 0x9001, 7),
            (200_000, 0x1004, 2, 101, 2, 202, 7),         # backward timestamp!
        ]
        drift_cap = self.root / "clock_drift.kobs"
        drift_cap.write_bytes(make_kobs(drifted_records))
        data = json.loads(self.run_obs("why", drift_cap, "--json").stdout)
        self.assertEqual(data["classification"], "clock_drift_degraded")
        self.assertEqual(data["confidence"], "low")
        self.assertTrue(data["clock_drift_detected"])
        self.assertEqual(data["clock_drift_ns"], -300_000)
        self.assertIsNone(data["wait_us"])
        self.assert_all_traceable(data, "clock_drift.kobs", BUILD_ID_A.hex())
        drift_items = [it for it in data["explanations"] if it["role"] == "clock_drift"]
        self.assertEqual(len(drift_items), 1)
        self.assertEqual(drift_items[0]["evidence_ref"]["seq"], "3")

        # Header unreliable clock_kind=0 also downgrades even with monotonic ticks.
        hdr_drift_cap = self.root / "clock_unreliable_hdr.kobs"
        hdr_drift_cap.write_bytes(make_kobs([
            (100_000, 0x1003, 2, 101, 2, 0x9001, 7),
            (400_000, 0x1004, 2, 101, 2, 202, 7),
        ], clock_kind=0))
        hdr_data = json.loads(self.run_obs("why", hdr_drift_cap, "--json").stdout)
        self.assertEqual(hdr_data["classification"], "clock_drift_degraded")
        self.assertEqual(hdr_data["confidence"], "low")
        self.assertTrue(hdr_data["clock_drift_detected"])
        self.assertIsNone(hdr_data["wait_us"])

    def test_class4_diff_compatible_and_incompatible_versions(self):
        base_cap = self.root / "base.kobs"
        head_cap = self.root / "head.kobs"
        head_other_build = self.root / "head_other_build.kobs"
        head_v3_schema = self.root / "head_v3_schema.kobs"
        head_v3_registry = self.root / "head_v3_registry.kobs"
        head_drifted = self.root / "head_drifted.kobs"

        base_records = [
            (100_000, 0x100a, 0, 202, 2, 0x9001, 1),
            (200_000, 0x1009, 0, 101, 2, 0x9001, 1),
            (250_000, 0x1003, 2, 101, 2, 0x9001, 1),
            (750_000, 0x1004, 2, 101, 2, 202, 1),
        ]
        head_records = [
            (100_000, 0x100a, 0, 202, 2, 0x9001, 1),
            (200_000, 0x1009, 0, 101, 2, 0x9001, 1),
            (250_000, 0x1003, 2, 101, 2, 0x9001, 1),
            (1_750_000, 0x1004, 2, 101, 2, 202, 1),
            (2_000_000, 0x1009, 0, 101, 2, 0x9001, 2),
            (2_050_000, 0x1003, 2, 101, 2, 0x9001, 2),
            (2_550_000, 0x1004, 2, 101, 2, 202, 2),
        ]
        drifted_head_records = [
            (500_000, 0x1003, 2, 101, 2, 0x9001, 1),
            (200_000, 0x1004, 2, 101, 2, 202, 1),
        ]

        base_cap.write_bytes(make_kobs(base_records, build_id=BUILD_ID_A))
        head_cap.write_bytes(make_kobs(head_records, build_id=BUILD_ID_A))
        head_other_build.write_bytes(make_kobs(head_records, build_id=BUILD_ID_B))
        head_v3_schema.write_bytes(make_kobs(head_records, build_id=BUILD_ID_A, abi_major=3))
        head_v3_registry.write_bytes(make_kobs(head_records, build_id=BUILD_ID_A, registry_version=3))
        head_drifted.write_bytes(make_kobs(drifted_head_records, build_id=BUILD_ID_A))

        # 4a. Compatible diff (same build, same schema v2, same registry v2) -> exit 0 + deterministic delta.
        ok_res = self.run_obs("diff", base_cap, head_cap, "--format", "json", "--symbols", self.sym_a, expect_rc=0)
        ok_data = json.loads(ok_res.stdout)
        self.assertTrue(ok_data["compatible"])
        self.assertFalse(ok_data["refused"])
        self.assertTrue(ok_data["numeric_delta_emitted"])
        self.assertEqual(ok_data["classification"], "candidate")
        self.assertEqual(ok_data["confidence"], "medium")
        self.assertEqual(ok_data["delta"]["wait_count"], 1)
        self.assertEqual(ok_data["delta"]["lock_contentions"], 1)
        self.assertEqual(ok_data["delta"]["wait_us"], 1500)
        self.assertEqual(len(ok_data["explanations"]), 2)
        self.assertEqual(ok_data["explanations"][0]["evidence_ref"]["bundle"], "base.kobs")
        self.assertEqual(ok_data["explanations"][1]["evidence_ref"]["bundle"], "head.kobs")
        self.assertEqual(ok_data["explanations"][0]["evidence_ref"]["fn"], "orders::acquire_book")

        # 4b. Incompatible DIFFERENT BUILD -> exit 1, refused=True, numeric_delta_emitted=False, delta=None!
        bad_build = self.run_obs("diff", base_cap, head_other_build, "--json", expect_rc=1)
        bb_data = json.loads(bad_build.stdout)
        self.assertFalse(bb_data["compatible"])
        self.assertTrue(bb_data["refused"])
        self.assertFalse(bb_data["numeric_delta_emitted"])
        self.assertTrue(bb_data["numeric_delta_forbidden"])
        self.assertIsNone(bb_data["delta"])
        self.assertEqual(bb_data["reason"], "incompatible_build_version")
        self.assertEqual(bb_data["classification"], "incompatible")
        self.assertEqual(bb_data["confidence"], "none")
        self.assertEqual(bb_data["base"]["build_id"], BUILD_ID_A.hex())
        self.assertEqual(bb_data["head"]["build_id"], BUILD_ID_B.hex())

        # 4c. Incompatible SCHEMA VERSION (v2 vs v3) -> exit 1, refused=True, delta=None!
        bad_schema = self.run_obs("diff", "--base", base_cap, "--head", head_v3_schema, "--format=agent", expect_rc=1)
        bs_data = json.loads(bad_schema.stdout)
        self.assertFalse(bs_data["compatible"])
        self.assertTrue(bs_data["refused"])
        self.assertIsNone(bs_data["delta"])
        self.assertEqual(bs_data["reason"], "incompatible_schema_version")
        self.assertEqual(bs_data["head"]["schema_version"], "3.0")

        # 4d. Incompatible REGISTRY VERSION (v2 vs v3) -> exit 1, refused=True, delta=None!
        bad_reg = self.run_obs("diff", base_cap, head_v3_registry, "--json", expect_rc=1)
        br_data = json.loads(bad_reg.stdout)
        self.assertFalse(br_data["compatible"])
        self.assertTrue(br_data["refused"])
        self.assertIsNone(br_data["delta"])
        self.assertEqual(br_data["reason"], "incompatible_registry_version")

        # 4e. Compatible build/schema but drifted head -> exit 0, timing delta withheld (wait_us=None), low confidence.
        drifted_res = self.run_obs("diff", base_cap, head_drifted, "--json", expect_rc=0)
        dr_data = json.loads(drifted_res.stdout)
        self.assertTrue(dr_data["compatible"])
        self.assertTrue(dr_data["clock_drift_detected"])
        self.assertEqual(dr_data["classification"], "clock_drift_degraded")
        self.assertEqual(dr_data["confidence"], "low")
        self.assertIsNone(dr_data["delta"]["wait_us"])

        # 4f. Sensitive filenames redacted in `diff --format=text` (both compatible & incompatible)
        #     and strict `--budget=10` enforcement across text/JSON/refusal paths.
        sec_base = self.root / "my_api_key_PLAINTEXT_base.kobs"
        sec_head_ok = self.root / "my_secret_PLAINTEXT_head.kobs"
        sec_head_bad = self.root / "my_token_PLAINTEXT_bad.kobs"
        sec_base.write_bytes(make_kobs(base_records, build_id=BUILD_ID_A))
        sec_head_ok.write_bytes(make_kobs(head_records, build_id=BUILD_ID_A))
        sec_head_bad.write_bytes(make_kobs(head_records, build_id=BUILD_ID_B))
        ok_txt = self.run_obs("diff", sec_base, sec_head_ok, "--format=text", expect_rc=0).stdout
        self.assertNotIn("PLAINTEXT", ok_txt)
        self.assertIn("[REDACTED]", ok_txt)
        bad_txt = self.run_obs("diff", sec_base, sec_head_bad, "--format=text", expect_rc=1).stdout
        self.assertNotIn("PLAINTEXT", bad_txt)
        self.assertIn("[REDACTED]", bad_txt)
        for cmd in (
            ("why", base_cap, "--format=text", "--budget=10"),
            ("diff", base_cap, head_cap, "--json", "--budget=10"),
            ("diff", base_cap, head_other_build, "--json", "--budget=10"),
            ("diff", base_cap, head_cap, "--format=text", "--budget=10"),
            ("diff", base_cap, head_other_build, "--format=text", "--budget=10"),
        ):
            r = self.run_obs(*cmd, expect_rc=2)
            self.assertIn("cannot fit", r.stderr, cmd)
        # Explicit missing --symbols on diff must fail instead of silently succeeding.
        missing_sym = self.run_obs("diff", base_cap, head_cap, "--symbols", str(self.root / "nope.kova_sym"), "--json", expect_rc=2)
        self.assertTrue(len(missing_sym.stderr) > 0)

    def test_real_runtime_post_commit_wait_chain_e2e(self):
        # Compile and run a real Kova binary emitting #949 post-commit lock & wait/wake records into .kobs,
        # then feed the real frozen .kobs into `kova obs why` and `kova obs diff`.
        src = self.root / "real_wait_chain.kova"
        exe = self.root / ("real_wait_chain.exe" if os.name == "nt" else "real_wait_chain")
        src.write_text(REAL_WAIT_CHAIN_FIXTURE, encoding="utf-8")
        subprocess.run([KOVA_BIN, "build", "-O2", src, "-o", exe], env=self.env, check=True, timeout=240)
        dir_a = self.root / "run_a"
        dir_b = self.root / "run_b"
        dir_a.mkdir()
        dir_b.mkdir()
        subprocess.run([exe], check=True, timeout=120,
                       env=dict(self.env, KOVA_OBS_RING_DIR=str(dir_a), KOVA_OBS_RING_SLOTS="4096"))
        subprocess.run([exe], check=True, timeout=120,
                       env=dict(self.env, KOVA_OBS_RING_DIR=str(dir_b), KOVA_OBS_RING_SLOTS="4096"))
        kobs_a, = dir_a.glob("kova_obs_*.kobs*")
        kobs_b, = dir_b.glob("kova_obs_*.kobs*")

        why_out = json.loads(self.run_obs("why", kobs_a, "--stuck", "--json").stdout)
        self.assertEqual(why_out["classification"], "candidate")
        self.assertEqual(why_out["confidence"], "medium")
        self.assertEqual(why_out["target_task_id"], "101")
        self.assertEqual(why_out["root_blocker_task_id"], "202")
        self.assertFalse(why_out["missing_wakeup"])
        self.assertFalse(why_out["clock_drift_detected"])
        self.assertIsNone(why_out["confirmed_wake_origin"])
        self.assertEqual(why_out["observed_resource_holder"]["task_id64"], "202")
        self.assertGreaterEqual(len(why_out["explanations"]), 3)
        self.assertEqual(why_out["explanations"][0]["evidence_ref"]["wait_gen"], "7")

        if why_out["build_id"]:
            diff_out = json.loads(self.run_obs("diff", kobs_a, kobs_b, "--json", expect_rc=0).stdout)
            self.assertTrue(diff_out["compatible"])
            self.assertFalse(diff_out["refused"])
            self.assertEqual(diff_out["classification"], "candidate")
            self.assertEqual(diff_out["delta"]["wait_count"], 0)
            self.assertEqual(diff_out["delta"]["lock_contentions"], 0)
        else:
            # Windows PE builds without /DEBUG emit empty build_id; diff must honestly refuse.
            refused = json.loads(self.run_obs("diff", kobs_a, kobs_b, "--json", expect_rc=1).stdout)
            self.assertFalse(refused["compatible"])
            self.assertTrue(refused["refused"])
            self.assertEqual(refused["reason"], "missing_build_identity")
            self.assertIsNone(refused["delta"])

    def test_cli_negative_and_legacy_compat(self):
        # Legacy single-capture `kova obs diff --json` still enforces --operation.
        res = self.run_obs("diff", "--json", expect_rc=2)
        self.assertIn("requires --operation", res.stderr)
        # Invalid why format rejected cleanly.
        bad_fmt = self.run_obs("why", "--format", "yaml", expect_rc=2)
        self.assertIn("expected --format", bad_fmt.stderr)
        # Help mentions both `why` and two-capture `diff`.
        help_out = self.run_obs("why", "--help", expect_rc=0).stdout
        self.assertIn("why", help_out)
        self.assertIn("<base.kobs> <head.kobs>", help_out)


if __name__ == "__main__":
    unittest.main()
