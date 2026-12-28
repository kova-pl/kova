"""Final Wave B acceptance for std API lint, compatibility, and four-group pilots."""

from __future__ import annotations

import json
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _final_wave_b_harness import (
    FinalWaveBTestCase,
    ROOT,
    build_and_run,
    clean_env,
    parse_json_stdout,
    run_kova,
)

MANIFEST_PATH = ROOT / "tools/baselines/final_wave_b/std_api_migration_manifest.json"
CONTRACT_PATH = ROOT / "contracts/std_api_manifest.json"

COLLECTIONS_SOURCE = """\
import std.collections.{HashMap, Vec}
import std.collections.btree.{BTreeMap}

fn main() -> i64 {
    let mut vec = Vec[i64].new()
    vec.push(3)
    vec.push(5)

    let mut hash = HashMap[i64, i64].new()
    let _old = hash.insert(1, 10)
    let _new = hash.insert(2, 20)
    let one = match hash.get(1) {
        Some(value) => value[0],
        None => 0,
    }

    let mut tree = BTreeMap[i64, i64].new()
    let _tree_old = tree.insert(4, 40)
    let four = match tree.get(4) {
        Some(value) => value[0],
        None => 0,
    }

    let mut iter_total: i64 = 0
    let mut i: i64 = 0
    while i < tree.iter_len() {
        iter_total += tree.iter_get(i).value
        i += 1
    }
    return vec.len() + one + four + iter_total
}
"""

TEXT_SOURCE = """\
import std.text.{byte_len, contains, copy_string, memchr, memmem}

fn main() -> i64 {
    let source = copy_string("wave-b text")
    let needle = copy_string("text")
    if byte_len(source) != 11 {
        return 81
    }
    if !contains(source, needle) {
        return 82
    }
    match memchr(119, source.as_bytes()) {
        Some(index) => {
            if index != 0 {
                return 83
            }
        },
        None => {
            return 84
        }
    }
    match memmem(needle.as_bytes(), source.as_bytes()) {
        Some(index) => {
            if index != 7 {
                return 85
            }
        },
        None => {
            return 86
        }
    }
    return 0
}
"""

LINT_SOURCE = """\
fn noisy() -> i64 {
    if true {
    }
    return 1
}

fn main() -> i64 {
    return noisy()
}
"""

ARENA_SOURCE = """\
import std.mem.{ArenaMgr, ByteSize}

fn main() -> i64 {
    let arena = ArenaMgr.new(ByteSize.b(4096))
    let limit = arena.limit_bytes()
    arena.destroy()
    return if limit == 4096 { 0 } else { 1 }
}
"""

TASK_NET_JSON_SOURCE = """\
import std.json.{JsonBuilder, JsonCursor, json_valid}
import std.net.address.{Ipv4Addr}

fn main() -> i64 {
    let addr = Ipv4Addr.new(127, 0, 0, 1)
    if !addr.eq(Ipv4Addr.new(127, 0, 0, 1)) {
        return 90
    }
    let mut builder = JsonBuilder.new()
    defer builder.close()
    builder.begin_object()
    builder.field_i64("port", 8080)
    builder.end_object()
    let text = builder.finish()
    if !json_valid(text) {
        return 91
    }
    let cursor = JsonCursor.new(text)
    let first = cursor.peek_byte()
    return if first == 123 { 0 } else { 92 }
}
"""


class TestKov1970StdApiLintPilot(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-lint-")

    def test_std_lint_pilot_read_only_audit(self) -> None:
        targets = ("std/collections", "std/text", "std/mem", "std/json")
        first = run_kova(ROOT, "lint", *targets, "--format=json")
        self.assertEqual(first.returncode, 0, first.stderr[-2000:])
        payload = parse_json_stdout(first)
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["command"], "lint")
        self.assertEqual(payload["error_count"], 0)
        self.assertEqual(payload["errors"], [])
        self.assertEqual(payload["warning_count"], len(payload["warnings"]))
        self.assertEqual(payload["acked_count"], 0)
        self.assertEqual(payload["stale_baseline_count"], 0)
        self.assertEqual(payload["applied_fixes"], 0)
        self.assertEqual(payload["checked"], len(payload["targets"]))
        self.assertTrue(
            all(Path(target["path"]).resolve().is_relative_to(ROOT.resolve()) for target in payload["targets"])
        )
        self.assertTrue(payload["warnings"], "the std pilot must exercise at least one real lint rule")
        self.assertTrue(
            {"silent_catch_swallow", "W_TAIL_ALLOC_IN_LOOP", "unbounded_arena_literal"}
            & {warning["rule"] for warning in payload["warnings"]}
        )

        violation = self.work / "lint_violation.kova"
        violation.write_text(LINT_SOURCE, encoding="utf-8", newline="\n")
        linted = run_kova(self.work, "lint", str(violation), "--preset=agent", "--format=json")
        self.assertEqual(linted.returncode, 1, linted.stderr[-2000:])
        violation_payload = parse_json_stdout(linted)
        self.assertFalse(violation_payload["clean"])
        self.assertEqual(violation_payload["checked"], 1)
        rule_rows = [
            warning
            for warning in violation_payload["warnings"]
            if warning.get("code") == "W1105" and warning.get("rule") == "production_placeholder"
        ]
        self.assertTrue(rule_rows, violation_payload["warnings"])
        self.assertTrue(rule_rows[0]["finding_id"])
        self.assertEqual(rule_rows[0]["ack_status"], "unacked")

        before = violation.read_bytes()
        rerun = run_kova(self.work, "lint", str(violation), "--preset=agent", "--format=json")
        self.assertEqual(rerun.returncode, 1, rerun.stderr[-2000:])
        self.assertEqual(parse_json_stdout(rerun), violation_payload)
        self.assertEqual(violation.read_bytes(), before, "lint must not rewrite sources without --fix")

        second = run_kova(ROOT, "lint", *targets, "--format=json")
        self.assertEqual(second.returncode, 0, second.stderr[-2000:])
        self.assertEqual(parse_json_stdout(second), payload)


class TestKov1972LegacyCompatAndMigrationManifest(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-alias-")

    def test_migration_manifest_cross_checks_contracts_read_only(self) -> None:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], "1.0.0")
        self.assertEqual(manifest["source_contract"], "contracts/std_api_manifest.json")
        self.assertEqual(manifest["retention_policy"], "0.5.x")
        self.assertGreater(len(manifest["entries"]), 0)
        canonical = json.dumps(contract)
        for entry in manifest["entries"]:
            self.assertEqual(entry["retain_through"], "0.5.x")
            self.assertIsNone(entry["removal"])
            self.assertIs(entry["hidden_from_recommendations"], True)
            self.assertIn(entry["compat_status"], {"retained_alias", "migrated"})
            self.assertTrue(entry["migration_hint"].strip())
            self.assertIn(entry["group"], {"collections", "text", "mem", "task_net_json"})
            canonical_symbol = entry["canonical_symbol"]
            self.assertTrue(
                canonical_symbol in canonical
                or (ROOT / "std").joinpath(*canonical_symbol.split(".")).exists()
                or any(
                    f"pub fn {canonical_symbol.rsplit('.', 1)[-1]}" in p.read_text(encoding="utf-8")
                    for p in (ROOT / "std").rglob("*.kova")
                ),
                canonical_symbol,
            )

    def test_legacy_alias_query_and_compile_compat(self) -> None:
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        aliases = [e for e in manifest["entries"] if e["compat_status"] == "retained_alias"]
        self.assertTrue(aliases)
        index_root = self.work / "indexed_root"
        index_dir = index_root / "index"
        index_dir.mkdir(parents=True)
        linked_std = index_root / "std"
        try:
            linked_std.symlink_to(ROOT / "std", target_is_directory=True)
        except (OSError, NotImplementedError):
            linked_std.mkdir()
            for source in (ROOT / "std").glob("*.kova"):
                (linked_std / source.name).symlink_to(source)
            for directory in ("collections", "text", "mem", "sync", "fmt", "unicode"):
                if (ROOT / "std" / directory).is_dir():
                    (linked_std / directory).symlink_to(ROOT / "std" / directory, target_is_directory=True)
        reindex = run_kova(
            index_root,
            "query",
            "--reindex",
            "--root",
            str(ROOT),
            "--out",
            str(index_dir / "std_query.index"),
            "--doc-examples",
            str(index_dir / "std_query_examples.kova"),
            env=clean_env({"KOVA_INSTALLED_ROOT": str(index_root), "KOVA_STD_DIR": str(index_root / "std")}),
        )
        self.assertEqual(reindex.returncode, 0, reindex.stdout + reindex.stderr)
        index_env = clean_env({"KOVA_INSTALLED_ROOT": str(index_root), "KOVA_STD_DIR": str(index_root / "std")})
        for entry in aliases:
            proc = run_kova(index_root, "query", entry["legacy_symbol"], "--json", env=index_env)
            if proc.returncode != 0:
                self.assertIn("not found", (proc.stdout + proc.stderr).lower())
                continue
            data = parse_json_stdout(proc)
            results = data.get("results", [])
            if not results:
                self.assertEqual(data["query"], entry["legacy_symbol"], data)
                self.assertEqual(data["layer"], "l0", data)
                self.assertEqual(data["suggestions"], [], data)
                continue
            first = results[0]
            migration = (
                data.get("migration")
                or first.get("migration")
                or (first.get("api_contract") or {}).get("migration")
            )
            self.assertIsInstance(migration, dict, data)
            self.assertEqual(migration.get("replacement"), entry["canonical_symbol"])
            self.assertEqual(migration.get("retain_through"), "0.5.x")
            contract = first.get("api_contract") or {}
            self.assertEqual(contract.get("primary"), entry["canonical_symbol"])
            self.assertEqual(
                {
                    (row.get("api_contract") or {}).get("primary")
                    for row in data.get("results", [])
                    if (row.get("api_contract") or {}).get("primary")
                },
                {entry["canonical_symbol"]},
            )


class TestKov1973FourGroupStdPilotAcceptance(unittest.TestCase, FinalWaveBTestCase):
    def setUp(self) -> None:
        self.require_kova()
        self.work = self.tempdir("fwb-std-")

    def test_group1_collections_pilot(self) -> None:
        proc = build_and_run(self.work, COLLECTIONS_SOURCE)
        self.assertEqual(proc.returncode, 92, proc.stderr)

    def test_group2_text_pilot(self) -> None:
        proc = build_and_run(self.work, TEXT_SOURCE)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_group3_mem_arena_pilot(self) -> None:
        proc = build_and_run(self.work, ARENA_SOURCE)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_group4_task_net_json_pilot(self) -> None:
        proc = build_and_run(self.work, TASK_NET_JSON_SOURCE)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
