"""Enforce the pre-1.0 L0 API budget and exercise its normal entry points."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from dataclasses import dataclass
from audit_std_core_boundaries import mask_keel_source


@dataclass(frozen=True)
class _IndexExport:
    owner: str
    name: str
    kind: str
    signature: str
    trait: str = ""


def _load_l0_sources_from_query_index(root: Path):
    policy = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    compiler = Path(os.environ.get("KOVA_BIN", root / "build/kova")).resolve()
    index_path = None
    for base in (compiler.parent, compiler.parent.parent, root / "build"):
        candidate = base / "index" / "std_query.index"
        if candidate.is_file():
            index_path = candidate
            break
    if index_path is None:
        with tempfile.TemporaryDirectory(prefix="kova-hygiene-idx-") as tmp:
            out = Path(tmp) / "std_query.index"
            ex = Path(tmp) / "std_query_examples.kova"
            subprocess.run(
                [str(compiler), "query", "--reindex", "--root", str(root),
                 "--out", str(out), "--doc-examples", str(ex)],
                cwd=root, check=True, capture_output=True, text=True, timeout=60,
            )
            doc = json.loads(out.read_text(encoding="utf-8"))
    else:
        doc = json.loads(index_path.read_text(encoding="utf-8"))
    l0 = {}
    for record in doc["records"]:
        row = record[0]
        rel_str = row.get("file") or ""
        if not rel_str.startswith("std/"):
            continue
        rel = Path(rel_str)
        top_pkg = ".".join(rel.parts[:2])
        if policy["packages"].get(top_pkg, {}).get("tier") != "TIER1_FREEZE":
            continue
        pkg = policy.get("query_files", {}).get(rel_str, row["module"])
        _, exports = l0.setdefault(rel, (pkg, set()))
        owner = row.get("owner") or ""
        name = row["symbol"].rsplit(".", 1)[-1]
        sig = row.get("signature", "")
        trait = row.get("trait") or ""
        exports.add(_IndexExport(owner, name, row["kind"], sig, trait))
    return l0


PROGRAM = """\
import std.bytes.bytesize.{ByteSize}
import std.collections.{Vec}
import std.time.{Deadline, Instant}
import std.mem.{ByteSize, Block, BufferBuilder, BudgetArenaMgr, GenPool64Mgr, SharedBuffer}
import std.mem.frozen_version_slot.{FrozenVersionSlot}
import std.sync.{ByteBoundedChannel, ByteChanErr, Channel, PermitErr, PermitLease, PermitPool, SyncErr}
import std.task.{SpawnErr, TaskMgr, TaskScope, deadline, monotonic_now_ns}

struct Pair {
    first: i64,
    second: i64,
}

fn permits() -> void {
    let pool = PermitPool.new(2)
    defer pool.destroy()
    let before: i64 = monotonic_now_ns()
    let result: Result[PermitLease, PermitErr] = pool.try_acquire(2)
    let lease = result catch { assert_msg(false, "permit acquisition failed"); return }
    assert_eq(lease.pool_id, builtin.lossy_to[u32](0))
    assert(lease.acquired_mono_ns >= before)
    assert_eq(pool.snapshot().available_permits, 0)
    assert(match pool.try_acquire(1) {
        Err(PermitErr.Exhausted(_)) => true,
        _ => false,
    })
    assert_eq(pool.release(lease, monotonic_now_ns()) catch { -1 }, 2)
    assert_eq(pool.snapshot().available_permits, 2)
}

fn channels() -> void {
    let ch = Channel[Pair].new(1)
    defer ch.destroy()
    ch.send(Pair { first: 19, second: 23 }) catch { assert(false); return }
    let sum = select {
        item = recv(ch) => {
            let pair = item catch { assert(false); return }
            pair.first + pair.second
        },
        tick_ns(0) => -1,
    }
    assert_eq(sum, 42)

    let legacy = Channel.create(1)
    defer legacy.destroy()
    let token = legacy.task_arg()
    let Some(borrowed) = Channel[i64].from_task_arg(token) else { assert(false); return }
    let sent: Result[void, SyncErr] = borrowed.send(17)
    sent catch { assert(false); return }
    assert_eq(legacy.recv() catch { -1 }, 17)

    let bytes = ByteBoundedChannel[i64].new(8)
    defer bytes.destroy()
    let first: Result[void, ByteChanErr] = bytes.try_send(ByteSize.b(8), 31)
    first catch { assert(false); return }
    assert_eq(bytes.recv() catch { -1 }, 31)
    let second: Result[void, ByteChanErr] = bytes.send_sized(ByteSize.b(8), 42)
    second catch { assert(false); return }
    assert_eq(bytes.recv() catch { -1 }, 42)
}

fn signed_clock_elapsed() -> void {
    assert_eq(Instant.from_raw_ns(1).saturating_duration_since(Instant.from_raw_ns(-1)).as_nanos(), 2)
    assert_eq(Instant.from_raw_ns(-1).saturating_duration_since(Instant.from_raw_ns(1)).as_nanos(), 0)

}

fn memory() -> void {
    let arena = BudgetArenaMgr.new(ByteSize.b(64))
    defer { unsafe { arena.destroy() } }
    let pool = GenPool64Mgr.new(8, 2)
    defer { unsafe { pool.destroy() } }

    let mut builder = BufferBuilder[i64].new(1, 8) catch { assert(false); return }
    assert(builder.is_empty())
    assert_eq(builder.len(), 0)
    builder.write_next(42) catch { assert(false); return }
    assert_eq(builder.len(), 1)
    assert(Block[i64].new().is_empty())
    let block = (move builder).finish() catch { assert(false); return }
    assert(!block.is_empty())
    assert_eq(block.len(), 1)
    let shared = SharedBuffer[i64].new(move block) catch { assert(false); return }
    assert(!shared.is_empty())
    assert_eq(shared.len(), 1)
    assert_eq(shared.get(0) catch { -1 }, 42)
    shared.drop()

    let slot = FrozenVersionSlot[i64].new(ByteSize.b(32), 1, ByteSize.b(8)) catch { assert(false); return }
    defer slot.drop()
    assert_eq(slot.slot_id, builtin.lossy_to[u32](0))
    let epoch = slot.publish(42, ByteSize.b(8)) catch { assert(false); return }
    assert(epoch > 1)
}

fn main() -> i64 {
    let mut primary = Vec[i64].new()
    defer primary.drop()
    primary.push(42)
    assert_eq(primary.len(), 1)
    let ambient: Option[Deadline] = deadline()
    assert(ambient == None)
    let manager = TaskMgr.new(1)
    defer manager.destroy()
    let scope = TaskScope.new(manager, Deadline.none())
    defer scope.destroy()
    let joined: Result[void, SpawnErr] = scope.join()
    joined catch { return 1 }
    permits()
    channels()
    signed_clock_elapsed()
    memory()
    println("stdlib pre-1.0 surface PASS")
    return 0
}
"""


CUSTOM_ERROR_MANAGER_PROGRAM = """\
import std.err.{ErrorManager, TrapDecision, TrapInfo, isolate}

struct CustomErrorManager {}

impl ErrorManager for CustomErrorManager {
    @no_suspend
    pub fn decide(self, info: TrapInfo, holding_shared_lock: bool) -> TrapDecision {
        return if holding_shared_lock { TrapDecision.PoisonAndAbort } else { TrapDecision.IsolateTask }
    }
}

fn main() -> i64 {
    let manager = CustomErrorManager {}
    let answer = with (err: manager) { 42 }
    assert_eq(answer, 42)
    println("custom error manager PASS")
    return 0
}
"""


class StdlibPre10HygieneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.l0_sources = _load_l0_sources_from_query_index(ROOT)

    def test_l0_symbol_budget(self):
        # Count names a caller can import, deduplicated across facades.
        symbols = {
            (package, export.name)
            for package, exports in self.l0_sources.values()
            for export in exports
            if not export.owner
        }
        self.assertIn(("std.sync", "Channel"), symbols)
        self.assertIn(("std.mem", "BufferBuilder"), symbols)
        self.assertLessEqual(len(symbols), 1200)

    def test_l0_signature_hygiene(self):
        violations = []
        for path, (_, exports) in self.l0_sources.items():
            for export in exports:
                signature = export.signature
                owner = re.escape(export.owner)
                self_result = owner and re.search(
                    rf"->\s*\(\s*(?:Self|{owner})(?:\[[^]]*\])?\s*,\s*Result\[",
                    signature,
                )
                clock_argument = re.search(
                    r"\b\w*(?:mono(?:tonic)?|deadline|active_since_ns)\w*\s*:\s*(?:Option\[)?u64\b",
                    signature,
                )
                clock_return = re.search(
                    r"\b(?:\w*monotonic\w*|\w*now_ns|\w*raw_ns|deadline|elapsed_ns)"
                    r"\([^)]*\)\s*->\s*(?:Option\[)?u64\b",
                    signature,
                )
                if self_result or clock_argument or clock_return:
                    violations.append(f"{path}: {signature}")
        self.assertEqual(violations, [])

    def test_l0_hides_legacy_and_native_names(self):
        violations = []
        native = re.compile(
            r"(?m)^(?P<attrs>(?:[ \t]*@[^\n]*\n)*)[ \t]*"
            r"(?:pub\s+extern\b|extern\s+pub\b|pub\s+(?:fn|type|const|struct|enum|trait)\s+__\w+)"
        )
        for path, (_, exports) in self.l0_sources.items():
            source = mask_keel_source((ROOT / path).read_text())
            violations.extend(f"{path}: {match[0].strip()}" for match in native.finditer(source)
                              if not re.search(r"(?m)^\s*@internal\b", match["attrs"]))
            violations.extend(f"{path}: {item.owner}.{item.name}" for item in exports
                              if item.kind == "method" and item.name == "create")
        self.assertEqual(violations, [])

    def test_l0_primary_constructor_inventory(self):
        factories = set()
        primary = set()
        for package, exports in self.l0_sources.values():
            for item in exports:
                # A trait requirement returning Self (e.g. JsonDecode) does
                # not introduce an inherent factory on the implementing type.
                if item.kind != "method" or item.trait:
                    continue
                parameters, _, returned = item.signature.partition(" -> ")
                if re.search(r"\bself\b", parameters):
                    continue
                if re.match(rf"(?:Option\[|Result\[)?(?:Self|{re.escape(item.owner)})\b", returned):
                    symbol = f"{package}.{item.owner}"
                    factories.add(symbol)
                    if item.name == "new":
                        primary.add(symbol)
        self.assertTrue({"std.sync.Channel", "std.mem.BufferBuilder"} <= primary)
        self.assertEqual(sorted(factories - primary), [])

    def test_legacy_channel_tokens_reject_non_i64_payloads(self):
        compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        env = {**os.environ, "KEEL_SOURCE_ROOT": str(ROOT),
               "KOVA_STD_DIR": str(ROOT / "std"), "KEEL_STD_DIR": str(ROOT / "std")}
        for operation in ("Channel[BigStruct].from_task_arg(1)",
                          "Channel[BigStruct].new(1).task_arg()"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory(prefix="kova-channel-token-") as directory:
                source = Path(directory, "main.kova")
                source.write_text("""import std.sync.{Channel}
struct BigStruct { first: i64, second: i64 }
fn main() -> i64 {
    let value = OPERATION
    return 0
}
""".replace("OPERATION", operation), encoding="utf-8")
                result = subprocess.run([str(compiler), "check", str(source)], cwd=directory,
                                        env=env, capture_output=True, text=True, timeout=120)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("task_arg", result.stdout + result.stderr)

    def test_custom_error_manager_compiles_and_runs_in_application(self):
        compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        with tempfile.TemporaryDirectory(prefix="kova-custom-error-manager-") as directory:
            source = Path(directory, "main.kova")
            source.write_text(CUSTOM_ERROR_MANAGER_PROGRAM, encoding="utf-8")
            env = {**os.environ, "KEEL_SOURCE_ROOT": str(ROOT),
                   "KOVA_STD_DIR": str(ROOT / "std"), "KEEL_STD_DIR": str(ROOT / "std")}
            result = subprocess.run([str(compiler), "run", str(source)], cwd=directory,
                                    env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("custom error manager PASS", result.stdout)

    def test_primary_constructors_compile_and_run(self):
        compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.assertTrue(compiler.is_file(), f"missing compiler: {compiler}")
        with tempfile.TemporaryDirectory(prefix="kova-stdlib-hygiene-") as directory:
            source = Path(directory, "main.kova")
            source.write_text(PROGRAM, encoding="utf-8")
            env = {**os.environ, "KEEL_SOURCE_ROOT": str(ROOT),
                   "KOVA_STD_DIR": str(ROOT / "std"), "KEEL_STD_DIR": str(ROOT / "std")}
            result = subprocess.run([str(compiler), "run", str(source)], cwd=directory,
                                    env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("stdlib pre-1.0 surface PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
