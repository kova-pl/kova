"""Regression tests for Flat CAS LRU timestamp refresh on hits (R38 PR-08)."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
CAS = ROOT / "compiler" / "daemon_flat_cas.kova"
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


HARNESS_SOURCE = r"""package kova_stage1

import stage1.daemon_flat_cas.{
    FlatCasStats,
    FlatCasStore,
    flat_cas_new,
    flat_cas_store_clear,
    flat_cas_store_contains,
    flat_cas_store_get,
    flat_cas_store_put,
    flat_cas_store_stats,
}
import stage1.runtime_abi.{i64_text}
import stage1.storage.bytes.{DomainBytes}
import std.mem.{ArenaMgr, ByteSize}

fn make_blob(size: i64, tag: u8) -> DomainBytes {
    let buf = DomainBytes.owned_with_capacity(size) catch {
        assert_msg(false, "failed to allocate test blob")
        return DomainBytes.new()
    }
    let mut i: i64 = 0
    while i < size {
        let _ = buf.push_byte(tag)
        i += 1
    }
    return buf
}

fn emit_stats(label: String, stats: FlatCasStats) {
    println(
        "STATS:" + label + "=" +
        i64_text(stats.entries) + "," +
        i64_text(stats.bytes_used) + "," +
        i64_text(stats.bytes_limit) + "," +
        i64_text(stats.hits) + "," +
        i64_text(stats.misses) + "," +
        i64_text(stats.puts) + "," +
        i64_text(stats.evictions)
    )
}

fn emit_bool(label: String, value: bool) {
    println("BOOL:" + label + "=" + (if value { "1" } else { "0" }))
}

fn emit_i64(label: String, value: i64) {
    println("I64:" + label + "=" + i64_text(value))
}

fn put_sized(store: FlatCasStore, key: String, size: i64, tag: u8) -> bool {
    let blob = make_blob(size, tag)
    let ok = flat_cas_store_put(store, key, blob)
    blob.drop()
    return ok
}

fn test_get_refreshes_lru() {
    let store = flat_cas_new()
    let quarter: i64 = 262144
    emit_bool("get_put_k1", put_sized(store, "k1", quarter, 11))
    emit_bool("get_put_k2", put_sized(store, "k2", quarter, 22))
    emit_bool("get_put_k3", put_sized(store, "k3", quarter, 33))
    emit_bool("get_put_k4", put_sized(store, "k4", quarter, 44))
    emit_stats("get_before_hit", flat_cas_store_stats(store))

    // Hit k1 via flat_cas_store_get -> refreshes k1's LRU timestamp past k2/k3/k4.
    let got = flat_cas_store_get(store, "k1")
    match got {
        Some(move blob) => {
            emit_bool("get_k1_hit", true)
            emit_i64("get_k1_len", blob.len())
            let first = blob.at(0) ?? { 0 }
            emit_i64("get_k1_first", builtin.to[i64](first))
            blob.drop()
        },
        None => {
            emit_bool("get_k1_hit", false)
        },
    }

    // Inserting k5 must evict k2 (oldest untouched), NOT k1.
    emit_bool("get_put_k5", put_sized(store, "k5", quarter, 55))
    emit_stats("get_after_evict", flat_cas_store_stats(store))

    emit_bool("get_has_k2", flat_cas_store_contains(store, "k2"))
    emit_bool("get_has_k1", flat_cas_store_contains(store, "k1"))
    emit_bool("get_has_k3", flat_cas_store_contains(store, "k3"))
    emit_bool("get_has_k4", flat_cas_store_contains(store, "k4"))
    emit_bool("get_has_k5", flat_cas_store_contains(store, "k5"))
    emit_stats("get_final", flat_cas_store_stats(store))
    flat_cas_store_clear(store)
}

fn test_contains_refreshes_lru() {
    let store = flat_cas_new()
    let quarter: i64 = 262144
    let _ = put_sized(store, "c1", quarter, 1)
    let _ = put_sized(store, "c2", quarter, 2)
    let _ = put_sized(store, "c3", quarter, 3)
    let _ = put_sized(store, "c4", quarter, 4)

    // Refresh c1 and c2 via flat_cas_store_contains -> order becomes c3, c4, c1, c2.
    emit_bool("contains_hit_c1", flat_cas_store_contains(store, "c1"))
    emit_bool("contains_hit_c2", flat_cas_store_contains(store, "c2"))

    // Inserting c5 evicts c3; inserting c6 evicts c4.
    emit_bool("contains_put_c5", put_sized(store, "c5", quarter, 5))
    emit_bool("contains_put_c6", put_sized(store, "c6", quarter, 6))
    emit_stats("contains_after_evict", flat_cas_store_stats(store))

    emit_bool("contains_has_c3", flat_cas_store_contains(store, "c3"))
    emit_bool("contains_has_c4", flat_cas_store_contains(store, "c4"))
    emit_bool("contains_has_c1", flat_cas_store_contains(store, "c1"))
    emit_bool("contains_has_c2", flat_cas_store_contains(store, "c2"))
    emit_bool("contains_has_c5", flat_cas_store_contains(store, "c5"))
    emit_bool("contains_has_c6", flat_cas_store_contains(store, "c6"))
    emit_stats("contains_final", flat_cas_store_stats(store))
    flat_cas_store_clear(store)
}

fn test_mixed_hits_misses_and_overwrite() {
    let store = flat_cas_new()
    let quarter: i64 = 262144
    let _ = put_sized(store, "m1", quarter, 1)
    let _ = put_sized(store, "m2", quarter, 2)
    let _ = put_sized(store, "m3", quarter, 3)
    let _ = put_sized(store, "m4", quarter, 4)

    // Misses must not alter LRU order, only increment misses.
    let miss_get = flat_cas_store_get(store, "missing_get")
    match miss_get {
        Some(move b) => {
            b.drop()
            emit_bool("mixed_miss_get_none", false)
        },
        None => {
            emit_bool("mixed_miss_get_none", true)
        },
    }
    emit_bool("mixed_miss_contains", flat_cas_store_contains(store, "missing_contains"))

    // Touch m1 via contains, m2 via get, m3 via overwrite put -> order: m4, m1, m2, m3.
    emit_bool("mixed_touch_m1", flat_cas_store_contains(store, "m1"))
    let hit_m2 = flat_cas_store_get(store, "m2")
    match hit_m2 {
        Some(move b) => {
            b.drop()
            emit_bool("mixed_touch_m2", true)
        },
        None => {
            emit_bool("mixed_touch_m2", false)
        },
    }
    emit_bool("mixed_overwrite_m3", put_sized(store, "m3", quarter, 30))

    // Next two puts must evict m4 then m1.
    emit_bool("mixed_put_m5", put_sized(store, "m5", quarter, 5))
    emit_bool("mixed_put_m6", put_sized(store, "m6", quarter, 6))
    emit_stats("mixed_after_evict", flat_cas_store_stats(store))

    emit_bool("mixed_has_m4", flat_cas_store_contains(store, "m4"))
    emit_bool("mixed_has_m1", flat_cas_store_contains(store, "m1"))
    emit_bool("mixed_has_m2", flat_cas_store_contains(store, "m2"))
    emit_bool("mixed_has_m3", flat_cas_store_contains(store, "m3"))
    emit_bool("mixed_has_m5", flat_cas_store_contains(store, "m5"))
    emit_bool("mixed_has_m6", flat_cas_store_contains(store, "m6"))
    flat_cas_store_clear(store)
}

fn test_owned_copy_and_capacity_limits() {
    let store = flat_cas_new()
    let quarter: i64 = 262144

    // Oversized blob (> bytes_limit / 4) is rejected without eviction or bytes_used change.
    emit_bool("cap_reject_oversized_empty", put_sized(store, "too_big", quarter + 1, 9))
    emit_stats("cap_after_oversized_empty", flat_cas_store_stats(store))

    // Store a small blob, verify returned blob is an independent owned copy.
    emit_bool("owned_put", put_sized(store, "o1", 16, 65))
    let first_get = flat_cas_store_get(store, "o1")
    match first_get {
        Some(move copy1) => {
            emit_bool("owned_copy_not_arena", !copy1.is_arena_backed())
            let _ = copy1.set(0, 90)
            copy1.drop()
        },
        None => {
            emit_bool("owned_copy_not_arena", false)
        },
    }
    let second_get = flat_cas_store_get(store, "o1")
    match second_get {
        Some(move copy2) => {
            let b0 = copy2.at(0) ?? { 0 }
            emit_i64("owned_second_first_byte", builtin.to[i64](b0))
            emit_i64("owned_second_len", copy2.len())
            copy2.drop()
        },
        None => {
            emit_i64("owned_second_first_byte", -1)
            emit_i64("owned_second_len", -1)
        },
    }

    // Oversized blob when store is non-empty must still be rejected and preserve o1.
    emit_bool("cap_reject_oversized_nonempty", put_sized(store, "too_big2", quarter + 1, 8))
    emit_bool("owned_still_present", flat_cas_store_contains(store, "o1"))
    emit_stats("owned_before_clear", flat_cas_store_stats(store))

    flat_cas_store_clear(store)
    emit_stats("owned_after_clear", flat_cas_store_stats(store))
    emit_bool("owned_after_clear_contains", flat_cas_store_contains(store, "o1"))
}

fn test_overwrite_larger_blob_enforces_limit() {
    let store = flat_cas_new()
    // 16 entries * 65536 bytes == 1048576 bytes (exact bytes_limit).
    let small: i64 = 65536
    let quarter: i64 = 262144
    let mut i: i64 = 0
    while i < 16 {
        let key = "ow_" + i64_text(i)
        let ok = put_sized(store, key, small, builtin.lossy_to[u8](i + 1))
        if !ok { emit_bool("ow_fill_ok", false) }
        i += 1
    }
    emit_bool("ow_fill_ok", true)
    emit_stats("ow_before", flat_cas_store_stats(store))

    // Overwrite existing key ow_2 with a larger blob (quarter = 262144 bytes).
    // Must evict 3 oldest remaining entries (ow_0, ow_1, ow_3) to stay <= bytes_limit.
    emit_bool("ow_put_larger", put_sized(store, "ow_2", quarter, 77))
    emit_stats("ow_after", flat_cas_store_stats(store))

    emit_bool("ow_has_0", flat_cas_store_contains(store, "ow_0"))
    emit_bool("ow_has_1", flat_cas_store_contains(store, "ow_1"))
    emit_bool("ow_has_3", flat_cas_store_contains(store, "ow_3"))
    emit_bool("ow_has_4", flat_cas_store_contains(store, "ow_4"))
    emit_bool("ow_has_15", flat_cas_store_contains(store, "ow_15"))

    let got = flat_cas_store_get(store, "ow_2")
    match got {
        Some(move blob) => {
            emit_bool("ow_2_hit", true)
            emit_i64("ow_2_len", blob.len())
            let first = blob.at(0) ?? { 0 }
            let last = blob.at(blob.len() - 1) ?? { 0 }
            emit_i64("ow_2_first", builtin.to[i64](first))
            emit_i64("ow_2_last", builtin.to[i64](last))
            blob.drop()
        },
        None => {
            emit_bool("ow_2_hit", false)
        },
    }
    flat_cas_store_clear(store)
}

fn run_cases() -> i64 {
    test_get_refreshes_lru()
    test_contains_refreshes_lru()
    test_mixed_hits_misses_and_overwrite()
    test_owned_copy_and_capacity_limits()
    test_overwrite_larger_blob_enforces_limit()
    return 0
}

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(4194304))
    defer arena.destroy()
    with (mem: arena) { return run_cases() }
}
"""


def _extract_fn(source: str, name: str) -> str:
    match = re.search(rf"pub fn {re.escape(name)}\b[\s\S]*?\n\}}\n", source)
    assert match is not None, f"function {name} not found in {CAS}"
    return match.group(0)


def _parse_output(
    stdout: str,
) -> tuple[dict[str, tuple[int, ...]], dict[str, bool], dict[str, int]]:
    stats: dict[str, tuple[int, ...]] = {}
    bools: dict[str, bool] = {}
    ints: dict[str, int] = {}
    for line in stdout.splitlines():
        if line.startswith("STATS:"):
            key, val = line[len("STATS:") :].split("=", 1)
            stats[key] = tuple(int(part) for part in val.split(","))
        elif line.startswith("BOOL:"):
            key, val = line[len("BOOL:") :].split("=", 1)
            bools[key] = val == "1"
        elif line.startswith("I64:"):
            key, val = line[len("I64:") :].split("=", 1)
            ints[key] = int(val)
    return stats, bools, ints


class FlatCasLruSourceContractTests(unittest.TestCase):
    def test_get_and_contains_increment_stamp_and_write_back_slot_on_hit(self) -> None:
        source = CAS.read_text(encoding="utf-8")
        get_fn = _extract_fn(source, "flat_cas_store_get")
        contains_fn = _extract_fn(source, "flat_cas_store_contains")

        for fn_name, body in (
            ("flat_cas_store_get", get_fn),
            ("flat_cas_store_contains", contains_fn),
        ):
            self.assertIn("counts.stamp += 1", body, f"{fn_name} must increment counts.stamp on hit")
            self.assertIn("counts.hits += 1", body, f"{fn_name} must increment counts.hits on hit")
            self.assertTrue(
                "flat_cas_touch(" in body or "index_set(" in body,
                f"{fn_name} must write updated timestamp back to the hit slot",
            )
            # Miss branch must return before bumping counts.stamp.
            miss_idx = body.find("if index < 0")
            stamp_idx = body.find("counts.stamp += 1")
            self.assertGreater(stamp_idx, miss_idx, f"{fn_name} must only bump stamp after miss guard")

        # In flat_cas_store_get, slice_owned failure is a miss and must happen before stamp bump.
        catch_idx = get_fn.find("slice_owned(0, entry.blob.len()) catch")
        self.assertNotEqual(catch_idx, -1)
        self.assertGreater(
            get_fn.find("counts.stamp += 1"),
            catch_idx,
            "flat_cas_store_get must only refresh LRU timestamp after slice_owned succeeds",
        )
        self.assertIn("return Some(cloned)", get_fn)

    def test_touch_helper_updates_last_used_in_place(self) -> None:
        source = CAS.read_text(encoding="utf-8")
        self.assertIn("entry.last_used = stamp", source)
        self.assertIn("slots.index_set(index, entry)", source)


class FlatCasLruRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not COMPILER.is_file():
            raise unittest.SkipTest(f"built kova binary is unavailable ({COMPILER})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="kova-r38-flat-cas-lru-")
        cls.build_root = Path(cls._build_dir.name).resolve()
        cls.build_env = dict(
            os.environ,
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
            KOVA_DAEMON_MEM_CAS_MB="1",
        )
        build_dir = COMPILER.parent
        rsp = build_dir / "keel_backend_libs.rsp"
        link_args: list[str] = []
        if rsp.is_file():
            cls.build_env["KEEL_BACKEND_RSP"] = str(rsp)
            for line in rsp.read_text(encoding="utf-8").splitlines():
                entry = line.strip()
                if entry:
                    link_args.append(f"--link-lib={entry}")
        obs_stub = build_dir / "libkova_rt_obs_stub.a"
        if obs_stub.is_file():
            link_args.append(f"--link-lib={obs_stub}")

        src = cls.build_root / "r38_flat_cas_lru_harness.kova"
        src.write_text(HARNESS_SOURCE, encoding="utf-8")
        cls.harness = cls.build_root / f"r38_flat_cas_lru_harness{EXE}"
        result = subprocess.run(
            [str(COMPILER), "build", str(src), "-o", str(cls.harness), "-O0", *link_args],
            cwd=cls.build_root,
            env=cls.build_env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        if result.returncode != 0 or not cls.harness.is_file():
            raise AssertionError(
                f"Failed to build R38 flat CAS LRU harness:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        run = subprocess.run(
            [str(cls.harness)],
            cwd=cls.build_root,
            env=cls.build_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"R38 flat CAS LRU harness failed (rc={run.returncode}):\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}"
            )
        cls.stats, cls.bools, cls.ints = _parse_output(run.stdout)

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_build_dir"):
            cls._build_dir.cleanup()

    def test_get_hit_refreshes_lru_order_and_stats(self) -> None:
        self.assertTrue(self.bools["get_put_k1"])
        self.assertTrue(self.bools["get_put_k2"])
        self.assertTrue(self.bools["get_put_k3"])
        self.assertTrue(self.bools["get_put_k4"])
        self.assertEqual(self.stats["get_before_hit"], (4, 1048576, 1048576, 0, 0, 4, 0))

        self.assertTrue(self.bools["get_k1_hit"])
        self.assertEqual(self.ints["get_k1_len"], 262144)
        self.assertEqual(self.ints["get_k1_first"], 11)
        self.assertTrue(self.bools["get_put_k5"])

        # After 1 hit on k1 and 1 eviction triggered by k5.
        self.assertEqual(self.stats["get_after_evict"], (4, 1048576, 1048576, 1, 0, 5, 1))
        # k2 must be evicted while refreshed k1 survives alongside k3, k4, k5.
        self.assertFalse(self.bools["get_has_k2"])
        self.assertTrue(self.bools["get_has_k1"])
        self.assertTrue(self.bools["get_has_k3"])
        self.assertTrue(self.bools["get_has_k4"])
        self.assertTrue(self.bools["get_has_k5"])
        self.assertEqual(self.stats["get_final"], (4, 1048576, 1048576, 5, 1, 5, 1))

    def test_contains_hit_refreshes_lru_order_and_stats(self) -> None:
        self.assertTrue(self.bools["contains_hit_c1"])
        self.assertTrue(self.bools["contains_hit_c2"])
        self.assertTrue(self.bools["contains_put_c5"])
        self.assertTrue(self.bools["contains_put_c6"])
        self.assertEqual(self.stats["contains_after_evict"], (4, 1048576, 1048576, 2, 0, 6, 2))

        self.assertFalse(self.bools["contains_has_c3"])
        self.assertFalse(self.bools["contains_has_c4"])
        self.assertTrue(self.bools["contains_has_c1"])
        self.assertTrue(self.bools["contains_has_c2"])
        self.assertTrue(self.bools["contains_has_c5"])
        self.assertTrue(self.bools["contains_has_c6"])
        self.assertEqual(self.stats["contains_final"], (4, 1048576, 1048576, 6, 2, 6, 2))

    def test_mixed_hits_misses_and_overwrite_order(self) -> None:
        self.assertTrue(self.bools["mixed_miss_get_none"])
        self.assertFalse(self.bools["mixed_miss_contains"])
        self.assertTrue(self.bools["mixed_touch_m1"])
        self.assertTrue(self.bools["mixed_touch_m2"])
        self.assertTrue(self.bools["mixed_overwrite_m3"])
        self.assertTrue(self.bools["mixed_put_m5"])
        self.assertTrue(self.bools["mixed_put_m6"])
        self.assertEqual(self.stats["mixed_after_evict"], (4, 1048576, 1048576, 2, 2, 7, 2))

        self.assertFalse(self.bools["mixed_has_m4"])
        self.assertFalse(self.bools["mixed_has_m1"])
        self.assertTrue(self.bools["mixed_has_m2"])
        self.assertTrue(self.bools["mixed_has_m3"])
        self.assertTrue(self.bools["mixed_has_m5"])
        self.assertTrue(self.bools["mixed_has_m6"])

    def test_owned_copy_and_capacity_limits_preserved(self) -> None:
        self.assertFalse(self.bools["cap_reject_oversized_empty"])
        self.assertEqual(self.stats["cap_after_oversized_empty"], (0, 0, 1048576, 0, 0, 1, 0))

        self.assertTrue(self.bools["owned_put"])
        self.assertTrue(self.bools["owned_copy_not_arena"])
        self.assertEqual(self.ints["owned_second_first_byte"], 65)
        self.assertEqual(self.ints["owned_second_len"], 16)

        self.assertFalse(self.bools["cap_reject_oversized_nonempty"])
        self.assertTrue(self.bools["owned_still_present"])
        self.assertEqual(self.stats["owned_before_clear"], (1, 16, 1048576, 3, 0, 3, 0))

        self.assertEqual(self.stats["owned_after_clear"], (0, 0, 1048576, 3, 0, 3, 0))
        self.assertFalse(self.bools["owned_after_clear_contains"])

    def test_overwrite_larger_blob_enforces_limit_and_evicts_oldest(self) -> None:
        self.assertTrue(self.bools["ow_fill_ok"])
        self.assertEqual(self.stats["ow_before"], (16, 1048576, 1048576, 0, 0, 16, 0))
        self.assertTrue(self.bools["ow_put_larger"])
        entries, used, limit, hits, misses, puts, evictions = self.stats["ow_after"]
        self.assertLessEqual(used, limit)
        self.assertEqual((entries, used, limit, hits, misses, puts, evictions), (13, 1048576, 1048576, 0, 0, 17, 3))
        self.assertFalse(self.bools["ow_has_0"])
        self.assertFalse(self.bools["ow_has_1"])
        self.assertFalse(self.bools["ow_has_3"])
        self.assertTrue(self.bools["ow_has_4"])
        self.assertTrue(self.bools["ow_has_15"])
        self.assertTrue(self.bools["ow_2_hit"])
        self.assertEqual(self.ints["ow_2_len"], 262144)
        self.assertEqual(self.ints["ow_2_first"], 77)
        self.assertEqual(self.ints["ow_2_last"], 77)


if __name__ == "__main__":
    unittest.main()
