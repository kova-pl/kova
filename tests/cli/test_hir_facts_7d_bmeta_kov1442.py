"""C0 TypedHIR facts, arbitration, and KBM3 cache round trips."""

import copy
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from bundled_sdk import stage_sdk


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
SOURCE = """\
package provider
import std.mem.{SharedBuffer}

@repr(.c)
pub struct CPair { pub x: u32, pub y: u32 }
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct WitnessedPair { pub x: u32, pub y: u32 }
pub trait Runner { fn run(self) -> i64 }

@no_alloc
@no_suspend
pub fn inspect_bytes(values: [4]u8, data: CPair, valid: bool) -> u8 {
    if valid { return values[0] }
    return builtin.truncate[u8](data.x)
}

pub fn unknown(value: dyn Runner) -> i64 { return value.run() }
pub fn shared(buffer: SharedBuffer[u8]) -> i64 { return 0 }

pub fn cleanup() -> Result[i64, i64] {
    defer { let _normal = 1 }
    errdefer { let _error = 2 }
    return Err(1)
}

@io
pub fn visit(callback: fn(mut CPair) -> i64) -> i64 {
    let mut pair = CPair { x: 2, y: 3 }
    return callback(mut pair)
}
"""

ARBITRATION = """\
import stage1.hir_facts.fact_contract.{
    AccessKeepaliveFact, AccessModalityKind, CanonicalPlaceIntervalFact, FactDiagCode,
    FnEffectCostFact, KeepaliveKind, LayoutWitnessFact, StableLocalIdentity, TypeCapabilityFlagsV2,
    FACT_BITWISE_COPY, FACT_SEND_ACROSS_TASK, fact_capability_grant, fact_entity_bind_escape,
    fact_entity_lease, fact_intervals_disjoint, fact_mut_partition, fact_noalias, fact_storage_reuse,
    fact_validated_frame_bind, fact_vectorize,
}

fn require_error(result: Result[void, String], expected: String) {
    match result {
        Ok(_) => assert(false),
        Err(code) => assert_eq(code, expected),
    }
}

fn main() -> i64 {
    let flags = TypeCapabilityFlagsV2 { known: FACT_BITWISE_COPY, flags: FACT_BITWISE_COPY }
    assert(fact_capability_grant(flags, FACT_BITWISE_COPY) catch { false })
    match fact_capability_grant(flags, FACT_BITWISE_COPY | FACT_SEND_ACROSS_TASK) {
        Err(FactDiagCode.Kfct0007UnknownConservative) => {},
        _ => assert(false),
    }
    match fact_noalias(AccessModalityKind.IslandScoped, true) {
        Err(FactDiagCode.Kfct0006IslandScopedNoaliasForbidden) => {},
        _ => assert(false),
    }
    assert(fact_noalias(AccessModalityKind.ExclusiveMut, true) catch { false })
    assert(fact_storage_reuse(Some(0), Some(true)))
    assert(fact_storage_reuse(Some(1), Some(false)))
    assert(!fact_storage_reuse(Some(1), Some(true)))
    assert(!fact_storage_reuse(None, Some(false)))

    fact_entity_bind_escape(false) catch { assert(false) }
    require_error(fact_entity_bind_escape(true), "E0933/E0943")
    match fact_validated_frame_bind(true, false) {
        Ok(KeepaliveKind.SharedFrozenBlock) => {},
        _ => assert(false),
    }
    let escaped = fact_validated_frame_bind(true, true) catch error {
        assert_eq(error, "E0933")
        KeepaliveKind.UnknownConservative
    }
    match escaped { .UnknownConservative => {}, _ => assert(false) }

    let owned = AccessKeepaliveFact {
        access: AccessModalityKind.OwnedUnique, keepalive: KeepaliveKind.UniqueOwner,
    }
    fact_mut_partition(owned, Some(false)) catch { assert(false) }
    require_error(fact_mut_partition(owned, None), "KFCT0007")
    let frozen = AccessKeepaliveFact {
        access: AccessModalityKind.FrozenImmutable, keepalive: KeepaliveKind.SharedFrozenBlock,
    }
    require_error(fact_mut_partition(frozen, Some(true)), "E0941")

    let root = StableLocalIdentity {
        owner_item_key: "provider/fn/inspect_bytes", scope_ordinal: 0, decl_ordinal: 0, debug_name: "a",
    }
    let a = CanonicalPlaceIntervalFact { root: root, field_path: "", lo: 0, hi: 2 }
    let b = CanonicalPlaceIntervalFact { root: root, field_path: "", lo: 2, hi: 4 }
    assert(fact_intervals_disjoint(a, b))
    assert(!fact_intervals_disjoint(a, a))
    let layout = LayoutWitnessFact { in_bounds: true, aligned: true, bit_valid: true, frozen_backing: true }
    let effects = FnEffectCostFact { allocation_upper_bound: Some(0), trap_free: true }
    fact_vectorize(layout, a, b, effects) catch { assert(false) }
    require_error(fact_vectorize(LayoutWitnessFact {}, a, b, effects), "E0949")
    require_error(fact_vectorize(layout, a, a, effects), "E0949")
    require_error(fact_vectorize(layout, a, b, FnEffectCostFact {}), "E0949")

    fact_entity_lease(Some(false), true, true) catch { assert(false) }
    fact_entity_lease(Some(true), false, false) catch { assert(false) }
    require_error(fact_entity_lease(Some(true), true, false), "E0943")
    require_error(fact_entity_lease(Some(true), false, true), "E0952")
    require_error(fact_entity_lease(None, false, true), "KFCT0007")
    return 0
}
"""


class HirFacts7DBmetaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.compiler = KOVA
        self.env = {
            **os.environ,
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_NOOP_FASTPATH": "0",
            "KEEL_FRONTEND_CACHE": "0",
            "KEEL_NO_CACHE": "0",
            "KOVA_CACHE_GC_INTERVAL_SECONDS": "disabled",
            "KOVA_CACHE_DIR": str(self.root / "cache"),
        }
        for name in ("KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR", "KEEL_INSTALLED_ROOT"):
            self.env.pop(name, None)
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to Stage-1: {KOVA}")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_kova(self, *args, status=0, timeout=180, **env):
        result = subprocess.run([str(self.compiler), *map(str, args)], cwd=self.root, env={**self.env, **env},
                                text=True, capture_output=True, timeout=timeout)
        self.assertEqual(result.returncode, status, "\n".join((result.stdout + result.stderr).splitlines()[-80:]))
        return result

    def emit(self, source):
        return json.loads(self.run_kova("check", source, "--emit-bmeta").stdout)

    def test_seven_dimensions(self):
        document = self.emit(self.write("provider.kova", SOURCE))
        version, target, fingerprint, rows = document["summary"]["semantic_facts"]
        self.assertEqual(version, 4)
        self.assertTrue(target)
        self.assertRegex(fingerprint, r"^[0-9a-f]{64}$")
        items = {(row[0], row[1]): row for row in rows}
        self.assertEqual(items["fn", "inspect_bytes"][4][7:], [None, None])
        scalar, array, pair, boolean = items["fn", "inspect_bytes"][3]
        self.assertEqual(scalar[:3], [1023, 927, 1])  # D1 exact scalar, D2 value storage
        self.assertFalse(boolean[1] & 2)  # bool is not any-bit-pattern
        # An erased owner is affine. The signature proves no Copy, Send or Sync.
        unique_linear = 1 << 5
        self.assertEqual(items["fn", "unknown"][3][1][:6], [unique_linear, unique_linear, 0, 0, 0, None])
        borrowed = self.write("borrowed.kova", SOURCE.replace("trait Runner {", "trait Runner: NoDrop {"))
        rows = self.emit(borrowed)["summary"]["semantic_facts"][3]
        [reader] = [row for row in rows if row[:2] == ["fn", "unknown"]]
        self.assertEqual(reader[3][1][:6], [0, 0, 0, 0, 0, None])
        self.assertEqual(array[5], 4)  # D4 full fixed-array parameter [0, 4)
        self.assertIsNone(scalar[5])  # a return value has no parameter place
        self.assertEqual(pair[6:9], [8, 4, True])  # D5 target size/alignment and repr C
        self.assertEqual(pair[1] & 7, 0)  # repr C alone proves none of the POD capabilities
        self.assertEqual(items["type", "WitnessedPair"][3][0][1] & 7, 7)
        self.assertEqual(items["fn", "inspect_bytes"][4][:4], [0, None, False, 0])  # D6
        self.assertEqual(items["fn", "visit"][4][:4], [None, None, None, 1])
        shared = items["fn", "shared"][3][1]
        self.assertEqual(shared[2:5], [4, 4, 4])  # D2 independent backing, D3 frozen with shared keepalive
        self.assertTrue(shared[9] & 8)  # D5 frozen backing witness
        self.assertEqual(shared[10:], [True, None])  # D7 frozen with no static length
        self.assertEqual(array[10:], [None, 4])  # D7 initialized prefix for a checked array value
        self.assertEqual(items["fn", "unknown"][4][5:7], [None, None])
        self.assertEqual(items["fn", "cleanup"][4][5:7], [2, None])  # Both cleanups use the error edge.

        imitation = self.write("imitation.kova", "package std.mem\npub struct SharedBuffer { pub value: i64 }\n")
        [row] = self.emit(imitation)["summary"]["semantic_facts"][3]
        self.assertEqual(row[3][0][2:5], [0, 0, 0])
        self.assertEqual(row[3][0][9:], [0, None, None])

    def test_cleanup_edges_follow_reachable_control_flow(self):
        source = self.write("cleanup.kova", """\
package cleanup
pub fn defer_error() -> Result[i64, i64] {
    defer { let _cleanup = 1 }
    return Err(1)
}
pub fn errdefer_error() -> Result[i64, i64] {
    errdefer { let _cleanup = 1 }
    return Err(1)
}
pub fn errdefer_success() -> Result[i64, i64] {
    errdefer { let _cleanup = 1 }
    return Ok(1)
}
pub fn dead_cleanup() -> Result[i64, i64] {
    if false {
        defer { let _cleanup = 1 }
        return Err(1)
    }
    return Ok(1)
}
""")
        rows = self.emit(source)["summary"]["semantic_facts"][3]
        self.assertEqual({row[1]: row[4][5:7] for row in rows}, {
            "defer_error": [2, None],
            "errdefer_error": [2, None],
            "errdefer_success": [0, None],
            "dead_cleanup": [0, None],
        })

    def test_source_cfg_snapshot_tracks_closures_and_missing_coverage(self):
        text = """\
package snapshot_order
pub fn render(bias: i64) -> i64 {
    let adjust: fn(i64) -> i64 = |x: i64| {
        defer { let _last = 2 }
        return x + bias
    }
    let output = adjust(2)
    defer { let _first = 1 }
    return output
}
fn may_wait() {}
pub fn partial() {
    defer { let _last = 3 }
    may_wait()
}
fn main() { assert_eq(render(4), 6) }
"""
        source = self.write("fixture.kova", text)
        exported = {row[1]: row[4][5:7] for row in self.emit(source)["summary"]["semantic_facts"][3]}
        self.assertEqual(exported, {"render": [1, None], "partial": [None, None]})

        def snapshots():
            document = json.loads(self.run_kova("check", source, "--emit-sema-json").stdout)
            self.assertTrue(document["body_facts_available"])
            return {row["name"].split(".")[-1]: row for row in document["function_cfg"]
                    if row["package"] == "snapshot_order"}

        rows = snapshots()
        for name, line, cleanup, count in (("render", 2, 8, 0), ("render#closure1", 3, 4, 1)):
            body = rows[name]
            self.assertEqual(body["declaration"]["line"], line)
            self.assertEqual(body["first_cleanup"]["line"], cleanup)
            self.assertGreater(body["first_cleanup"]["column"], 0)
            self.assertGreater(body["reachable"], 0)
            self.assertLessEqual(body["reachable"], body["blocks"])
            self.assertEqual(body["closure"], count > 0)
            self.assertEqual(body["captures"], count)
            self.assertEqual(body["explicit_cleanup_edges"], 1)
            self.assertFalse(body["cleanup_gap"])
        self.assertTrue(rows["partial"]["cleanup_gap"])
        self.assertEqual(rows["partial"]["first_gap"]["line"], 14)
        self.assertIsNone(rows["partial"]["explicit_cleanup_edges"])
        source.write_text(text.replace("pub fn render", "fn unrelated() {}\npub fn render"))
        moved = snapshots()
        self.assertEqual(moved["render#closure1"]["name"], rows["render#closure1"]["name"])
        self.assertEqual(moved["render#closure1"]["declaration"]["line"], 4)
        source.write_text(text.replace("return output", "return missing_value"))
        rejected = json.loads(self.run_kova("check", source, "--emit-sema-json", status=1).stdout)
        self.assertFalse(rejected["body_facts_available"])
        self.assertEqual(rejected["function_cfg"], [])

    def test_source_lowering_uses_storage_frame_and_partition_facts(self):
        self.compiler, std, env = stage_sdk(KOVA, self.root)
        self.env.update(env)
        source = self.write(std / "lowering.kova", """\
package lowering
import std.collections.{split_at_mut}
import std.sys.verified_frame.{ValidatedFrame}

struct Large { a: i64, b: i64, c: i64 }
fn large(value: i64) -> Large { return Large { a: value, b: 2, c: 3 } }

pub fn verified(frame: ValidatedFrame, base: i64) -> i64 {
    return frame.read_element_verified[i64](base, 0, 0) catch _ { 0 }
}

fn main() -> i64 {
    let original = large(5)
    let moved = original
    let mut values: []mut i64 = [1, 2, 3, 4]
    if let Some(parts) = split_at_mut[i64](values, 2) {
        let (left, right) = parts
        left[1] = moved.a
        right[0] = moved.c
    }
    assert_eq(values[1], 5)
    assert_eq(values[2], 3)
    return 0
}
""")
        ir = self.run_kova("build", source, "--opt=2", "--emit-llvm", "-o", self.root / "lowering").stdout
        self.assertRegex(ir, r"sret\(")
        verified = re.search(r"^define [^\n]*@keel_fn_verified\([^\n]*\{\n(.*?)^\}", ir, re.M | re.S)
        self.assertIsNotNone(verified, "missing verified frame reader in LLVM IR")
        loads = re.findall(r"^.*\bload i64, ptr .*align 8[^\n]*$", verified[1], re.M)
        self.assertTrue(loads, "missing aligned load in verified frame reader")
        self.assertTrue(all("!invariant.load" not in load for load in loads), loads)
        self.run_kova("run", source, "--opt=2")

    def test_source_loops_only_request_vectorization_for_disjoint_accesses(self):
        source = self.write("loops.kova", """\
pub fn read_pair(values: [4]i64) {
    for _i in 0..4 {
        let _a = values[0]
        let _b = values[1]
    }
}

pub fn read_overlap(values: [4]i64) {
    for _i in 0..4 {
        let _a = values[0]
        let _b = values[0]
    }
}

fn effect() { println("effect") }

@io
pub fn read_effectful(values: [4]i64) {
    for _i in 0..4 {
        let _a = values[0]
        let _b = values[1]
        effect()
    }
}

pub fn read_dynamic(values: [4]i64, index: i64) {
    for _i in 0..4 {
        let _a = values[0]
        let _b = values[index]
    }
}
""")
        kir = self.root / "loops.kir"
        self.run_kova("check", source, f"--emit-cbpir={kir}")
        kir_text = kir.read_text(encoding="utf-8")
        self.assertEqual(kir_text.count("; @loop_facts "), 2)
        # Inspect the production lowering before LLVM eliminates unused reads.
        inspect = self.write("inspect.kova", """\
import stage1.llvm_ir_lower.{LilLowerOptions, LilTarget, lil_lower_module_to_ll}
fn main() -> i64 {
    let target = LilTarget { kind: 1, triple: "arm64-apple-macosx13.0.0",
        data_layout: "e-m:o-i64:64-i128:128-n32:64-S128-Fn32" }
    let options = LilLowerOptions {
        target: target, entry: false, line_tables: false, optimized: true, split_dwarf_name: "",
    }
    let lowered = lil_lower_module_to_ll(KIR_TEXT, options)
    assert_msg(lowered.diagnostic == "", lowered.diagnostic)
    println(lowered.ll)
    return 0
}
""".replace("KIR_TEXT", json.dumps(kir_text, ensure_ascii=False)))
        # The inspector only needs the KIR above. Its own compiler imports
        # don't need code-generation unit source digests.
        ir = self.run_kova("run", inspect, timeout=270, KEEL_KIR_LOCS="0").stdout
        loops = dict(re.findall(r'define[^\n]*@"?keel_fn_(read_\w+)"?\([^\n]*\{\n(.*?)\n}', ir, re.S))
        self.assertEqual(set(loops), {"read_pair", "read_overlap", "read_effectful", "read_dynamic"})
        self.assertIn("!llvm.loop", loops["read_pair"])
        for name in ("read_overlap", "read_effectful", "read_dynamic"):
            with self.subTest(name=name):
                self.assertNotIn("!llvm.loop", loops[name])

    def test_entity_callback_arbitration_in_source(self):
        source = """\
import std.collections.entity_store.{EntityStore}
fn wait() -> i64 { return select { tick_ns(0) => 0 } }
fn main() -> i64 {
    let mut store = EntityStore[i64].new()
    let id = store.insert(4)
    let result = store.modify(id, CALLBACK) catch _ { 0 }
    store.drop()
    return 0
}
"""
        self.run_kova("check", self.write("allowed.kova", source.replace("CALLBACK", "|value| value + 1")))
        for callback in ("|value| wait()", "|value| { let escaped = || value; return escaped() }"):
            with self.subTest(callback=callback):
                result = self.run_kova("check", self.write("rejected.kova", source.replace("CALLBACK", callback)),
                                       "--format=json", status=1)
                self.assertIn("E0943", {item["code"] for item in json.loads(result.stdout)["targets"][0]["diagnostics"]})

    def test_repeatable_callback_cannot_consume_borrowed_permit(self):
        path = self.write("borrowed_permit.kova", """\
import std.sync.{SendPermit}
fn visit(callback: fn(mut [4]i64, SendPermit[i64])) {}
fn check_send() {
    visit(|array, permit| { permit.send(array[0]) })
}
""")
        result = self.run_kova("check", path, "--format=json", status=1)
        diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
        self.assertTrue(any(item["code"] == "E0713" and "cannot move borrowed" in item["message"]
                            and "permit" in item["message"] for item in diagnostics), diagnostics)

    def test_scoped_lease_value_channel_and_task_transfers_in_source(self):
        local = """\
@no_suspend
fn take(value: PAYLOAD) {}
fn visit(callback: fn(mut [4]i64)) {}
fn check_transfer() {
    visit(|array| { take(VALUE) })
}
"""
        # send(move self, value) needs a fresh owned permit on every call.
        # Reserving one here could suspend while the mutable lease is live.
        channel = """\
import std.sync.{SendPermit}
fn visit(callback: fn(mut [4]i64, @no_suspend fn() -> SendPermit[PAYLOAD])) {}
fn check_send() {
    visit(|array, next_permit| {
        let permit = next_permit()
        permit.send(VALUE)
    })
}
"""
        spawn_owned = """\
import std.task.{TaskMgr, SpawnErr}
fn visit(callback: fn(mut [4]i64) -> i64) -> i64 {
    let mut array: [4]i64 = [1, 2, 3, 4]
    return callback(mut array)
}
fn check_spawn(manager: TaskMgr) -> Result[void, SpawnErr] {
    let copy = visit(|array| array[0])
    return manager.spawn(move || { let _observed = copy })
}
"""
        spawn_borrowed = """\
import std.task.{TaskMgr}
fn visit(callback: fn(mut [4]i64, TaskMgr)) {}
fn check_spawn() {
    visit(|array, manager| {
        manager.spawn(move || { let _observed = array[0] }) catch _ {}
    })
}
"""
        cases = [
            ("pass_owned", local.replace("PAYLOAD", "i64").replace("VALUE", "array[0]"), None),
            ("pass_borrowed", local.replace("PAYLOAD", "[]i64").replace("VALUE", "array[..]"),
             "scoped mutable borrow may escape through this value"),
            ("send_owned", channel.replace("PAYLOAD", "i64").replace("VALUE", "array[0]"), None),
            ("send_borrowed", channel.replace("PAYLOAD", "[]i64").replace("VALUE", "array[..]"),
             "scoped mutable borrow cannot cross tasks"),
            ("spawn_owned", spawn_owned, None),
            ("spawn_borrowed", spawn_borrowed, "spawn captures a scoped mutable borrow"),
        ]
        for name, source, diagnostic in cases:
            with self.subTest(name=name):
                path = self.write(f"{name}.kova", source)
                result = self.run_kova("check", path, "--format=json", status=int(diagnostic is not None))
                if diagnostic is not None:
                    self.assertTrue(any(item["code"] == "E0943" and diagnostic in item["message"]
                                        for item in json.loads(result.stdout)["targets"][0]["diagnostics"]), result.stdout)

    def test_truth_tables_use_compiler_contract(self):
        self.run_kova("run", self.write("arbitration.kova", ARBITRATION))

    def test_transient_fields_rejected_by_metadata_import(self):
        source = self.write("provider.kova", "package provider\npub fn value() -> i64 { return 1 }\n")
        document = self.emit(source)
        source.unlink()
        consumer = self.write("consumer.kova", "import provider.{value}\nfn main() -> i64 { return 0 }\n")
        self.write("provider.bmeta", json.dumps(document))
        self.run_kova("check", consumer)
        for payload in ({"init_expr_slot": 17}, {"raw_address": "0x7fff1234abcd"}, 42):
            with self.subTest(payload=payload):
                damaged = copy.deepcopy(document)
                damaged["summary"]["semantic_facts"][3][0][3][0].append(payload)
                self.write("provider.bmeta", json.dumps(damaged))
                result = self.run_kova("check", consumer, "--format=json", status=1)
                diags = json.loads(result.stdout)["targets"][0]["diagnostics"]
                self.assertEqual([item["code"] for item in diags], ["KFCT0003"])
        del document["summary"]["semantic_facts"]
        document["version"] = 1
        self.write("provider.bmeta", json.dumps(document))
        self.run_kova("check", consumer)  # v1 summaries remain readable

    def test_version_three_requires_an_explicit_fact_section(self):
        source = self.write("provider.kova", "package provider\nfn helper() -> i64 { return 0 }\n")
        document = self.emit(source)
        self.assertEqual(document["version"], 3)
        self.assertEqual(document["summary"]["semantic_facts"][3], [])
        source.unlink()
        consumer = self.write("consumer.kova", "import provider\nfn main() -> i64 { return 0 }\n")
        self.write("provider.bmeta", json.dumps(document))
        self.run_kova("check", consumer)
        stale = copy.deepcopy(document)
        stale["summary"]["bmeta_layers"]["abi"] = "l3_abi_v2"
        self.write("provider.bmeta", json.dumps(stale))
        result = self.run_kova("check", consumer, "--format=json", status=1)
        self.assertIn("l3_abi_v3", result.stdout)
        self.assertEqual([item["code"] for item in json.loads(result.stdout)["targets"][0]["diagnostics"]], ["E0890"])
        del document["summary"]["semantic_facts"]
        self.write("provider.bmeta", json.dumps(document))
        result = self.run_kova("check", consumer, "--format=json", status=1)
        self.assertEqual([item["code"] for item in json.loads(result.stdout)["targets"][0]["diagnostics"]], ["KFCT0003"])

    def test_v3_binary_envelope_rejects_downgraded_json_without_facts(self):
        document = self.emit(self.write("empty.kova", "package provider\n"))
        variants = []
        for version in (1, None, 2, 3):
            damaged = copy.deepcopy(document)
            del damaged["summary"]["semantic_facts"]
            if version is None:
                del damaged["version"]
            else:
                damaged["version"] = version
            variants.append(damaged)
        # Also reject a downgraded JSON version even if the fact section remains.
        damaged = copy.deepcopy(document)
        damaged["version"] = 1
        variants.append(damaged)
        checks = []
        for item, accepted in [(document, True), *((variant, False) for variant in variants)]:
            payload = json.dumps(item, separators=(",", ":")).encode()
            header = (b"KBM3" + (3).to_bytes(2, "little") + bytes(2) + bytes(4) +
                      (8).to_bytes(2, "little") + bytes(2) + len(payload).to_bytes(4, "little") +
                      bytes(64) + b"provider" + payload)
            checks.append("    check([" + ",".join(map(str, header)) + "], " +
                          str(accepted).lower() + ")\n")
        source = '''\
import std.encoding.{ByteString}
import std.crypto.{blake3_hex_bytes}
import stage1.storage.bytes.{DomainBytes}
import stage1.build_dag.{build_bmeta_decode}
fn hex(c: u8) -> i64 {
    let n = builtin.to[i64](c)
    if n >= 97 { return n - 87 }
    return n - 48
}
fn check(input: []u8, accepted: bool) {
    let bytes = DomainBytes.new()
    defer bytes.drop()
    for byte in input {
        bytes.push_byte(byte) catch { assert(false) }
    }
    let digest = blake3_hex_bytes(ByteString.from_slice(input))
    for i in 0..32 {
        let pos = i * 2
        let high = hex(digest[pos])
        let low = hex(digest[pos + 1])
        let byte = builtin.truncate[u8](high * 16 + low)
        bytes.push_byte(byte) catch { assert(false) }
    }
    match build_bmeta_decode(bytes) {
        Ok(_) => assert(accepted),
        Err(error) => { assert(!accepted); assert(error == "KFCT0003: invalid or transient identity in semantic facts" || error == "unsupported bmeta version: expected KBM3 (l3_abi_v3); rebuild dependency") },
    }
}
fn main() -> i64 {
''' + "".join(checks) + "    return 0\n}\n"
        self.run_kova("run", self.write("envelope.kova", source))

    def test_fact_identities_must_match_exports_even_with_valid_checksum(self):
        source = self.write("provider.kova", "package provider\npub fn value() -> i64 { return 1 }\n")
        document = self.emit(source)
        source.unlink()
        consumer = self.write("consumer.kova", "import provider.{value}\nfn main() -> i64 { return 0 }\n")
        section = document["summary"]["semantic_facts"]
        originals = section[3]
        variants = []
        for spelling in ("value@0x7fff1234abcd", "value.0x7fff1234abcd", "value[init_expr_slot=17]", "private_value"):
            rows = copy.deepcopy(originals)
            rows[0][1] = spelling
            variants.append(rows)
        rows = copy.deepcopy(originals)
        rows[0][2] = "0" * 64
        variants.append(rows)
        rows = copy.deepcopy(originals)
        rows[0][3].append(rows[0][3][0])
        variants.append(rows)

        for flags in (128, 128 | 256 | 32, 1024, 2048):
            rows = copy.deepcopy(originals)
            rows[0][3][0][:2] = [flags, flags]
            variants.append(rows)

        hashes = self.write("hashes.kova", "import std.crypto.{blake3_hex}\nfn main() -> i64 {\n" + "".join(
            "    println(blake3_hex(" + json.dumps("kova.semantic-facts.v4\nprovider\n" + section[1] + "\n" +
                                                  json.dumps(rows, separators=(",", ":"))) + "))\n"
            for rows in variants) + "    return 0\n}\n")
        fingerprints = self.run_kova("run", hashes).stdout.splitlines()
        self.assertEqual(len(fingerprints), len(variants))
        for rows, fingerprint in zip(variants, fingerprints):
            with self.subTest(identity=rows[0][:3], values=len(rows[0][3])):
                section[2:] = [fingerprint, rows]
                self.write("provider.bmeta", json.dumps(document))
                result = self.run_kova("check", consumer, "--format=json", status=1)
                self.assertEqual([item["code"] for item in json.loads(result.stdout)["targets"][0]["diagnostics"]], ["KFCT0003"])

    def test_cross_target_layout_proofs_are_rejected(self):
        source = self.write("provider.kova", "package provider\npub fn value() -> i64 { return 1 }\n")
        document = self.emit(source)
        self.assertEqual(document["summary"]["semantic_facts"][3][0][3][0][6], 8)
        source.unlink()
        self.write("provider.bmeta", json.dumps(document))
        consumer = self.write("consumer.kova", "import provider.{value}\nfn main() -> i64 { return 0 }\n")
        self.run_kova("check", consumer)
        result = self.run_kova("check", consumer, "--target=wasm32-unknown-unknown", "--format=json", status=1)
        diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
        self.assertEqual([item["code"] for item in diagnostics], ["E0890"])
        self.assertIn("layout target differs", json.dumps(diagnostics))

    def cached_facts(self, cache):
        entries = list((cache / "frontend-v1" / "entries").glob("*/*.json"))
        self.assertTrue(entries, "build did not publish a frontend cache entry")
        latest = max(entries, key=lambda path: path.stat().st_mtime_ns).read_bytes()
        manifest = json.loads(latest.split(b"\n", 1)[1] if latest.startswith(b"keel.cache.v2\t") else latest)
        digest = next(pkg["bmeta"] for pkg in manifest["packages"] if pkg["name"] == "provider")
        blob = (cache / "cas" / digest[:2] / digest).read_bytes()
        self.assertEqual(blob[:4], b"KBM3")
        size = int.from_bytes(blob[16:20], "little")
        document = json.loads(blob[-32 - size:-32])
        self.assertEqual(document["version"], 3)
        return document["summary"]["semantic_facts"]

    def test_clean_incremental_parallel_fact_fingerprints(self):
        project = self.root / "project"
        self.write("project/mod.kova", 'Mod { name: "suite", paths: ["src"] }\n')
        provider = """\
package provider
fn private_value() -> i64 { return 10 }
pub fn current() -> i64 { return private_value() }
pub fn first(values: [4]u8) -> u8 { return values[0] }
"""
        source = self.write("project/src/provider.kova", provider)
        self.write("project/src/main.kova", "import provider.{current}\nfn main() -> i64 { return current() }\n")

        def build(cache, jobs):
            result = self.run_kova(
                "build", project, "--opt=0", "-o", self.root / "program", "--timings", "--format=json",
                KOVA_CACHE_DIR=str(cache), KEEL_FRONTEND_CACHE="1", KEEL_CGU_CACHE="1",
                KEEL_CGU_MODE="per-module", KEEL_CGU_JOBS=str(jobs),
            )
            return json.loads(result.stdout.splitlines()[-1])

        cache = self.root / "incremental"
        clean = self.emit(source)["summary"]["semantic_facts"]
        build(cache, 1)
        self.assertEqual(clean, self.cached_facts(cache))
        source.write_text(provider.replace("return 10", "return 20"), encoding="utf-8")
        warm = build(cache, 1)
        self.assertGreater(warm["frontend_patch_hits"], 0)
        parallel = self.root / "parallel"
        parallel_run = build(parallel, 2)
        self.assertGreater(parallel_run["cgu_total"], 1)
        self.assertEqual(clean, self.cached_facts(cache))
        self.assertEqual(clean, self.cached_facts(parallel))
        self.assertIsNone(re.search(r"0x[0-9a-fA-F]{8,}|init_expr_slot", json.dumps(clean)))

        source.write_text(provider.replace("{ return values[0] }", "{ defer { let _x = 0 }; return values[0] }"),
                          encoding="utf-8")
        with_cleanup = self.emit(source)["summary"]["semantic_facts"]
        self.assertNotEqual(with_cleanup[2], clean[2])
        build(cache, 1)
        self.assertEqual(with_cleanup, self.cached_facts(cache))


if __name__ == "__main__":
    unittest.main()
