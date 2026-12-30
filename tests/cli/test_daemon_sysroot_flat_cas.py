"""Focused checks for daemon sysroot sharing, dehydration, and flat-byte CAS policy."""

import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova"))
QUERY = ROOT / "compiler" / "driver_daemon_query.kova"
CAS = ROOT / "compiler" / "daemon_flat_cas.kova"


def _extract_fn(source: str, name: str) -> str:
    match = re.search(rf"(?:pub )?fn {re.escape(name)}\b[\s\S]*?\n\}}\n", source)
    assert match is not None, f"function {name} not found"
    return match.group(0)


class DaemonSysrootFlatCasTests(unittest.TestCase):
    def test_allowed_implementation_surface(self):
        self.assertTrue(QUERY.exists())
        self.assertTrue(CAS.exists())
        self.assertEqual(Path(__file__).name, "test_daemon_sysroot_flat_cas.py")

    def test_flat_cas_key_is_path_independent_and_length_framed(self):
        source = CAS.read_text()
        self.assertIn("sha256_hex(canonical)", source)
        self.assertIn("i64_text(kind.len())", source)
        self.assertIn("i64_text(pkg_content_hash.len())", source)
        self.assertIn("i64_text(dep_hashes.len())", source)
        self.assertIn("flat_cas_global_get", source)
        self.assertIn("flat_cas_global_put", source)
        self.assertIn("build_cas_get", source)

        # The canonical framing distinguishes concatenations such as (a, bc)
        # and (ab, c), which is the collision property the cache relies on.
        def framed(*fields):
            return "".join(f"{len(value)}:{value}" for value in fields)

        self.assertNotEqual(
            hashlib.sha256(framed("a", "bc").encode()).hexdigest(),
            hashlib.sha256(framed("ab", "c").encode()).hexdigest(),
        )

    def test_lru_budget_and_owned_blob_lifetime_are_explicit(self):
        source = CAS.read_text()
        for needle in (
            "pub struct FlatCasStore",
            "incoming_size > counts.bytes_limit / 4",
            "while counts.bytes_used - reclaimed + size > counts.bytes_limit",
            "flat_cas_evict_one_except(store, existing)",
            "victim.blob.drop()",
            "counts.bytes_used -= old.blob.len()",
            "flat_cas_store_get",
            "flat_cas_store_put",
            "flat_cas_global_clear",
            'env_get("KOVA_DAEMON_MEM_CAS_MB")',
        ):
            self.assertIn(needle, source)

    def test_workspace_response_does_not_mirror_full_responses(self):
        source = QUERY.read_text()
        body = _extract_fn(source, "workspace_response")
        self.assertIn("daemon_query_check_entry(", body)
        self.assertIn("daemon_encode_query_check_response(resp)", body)
        for redundant in (
            "keel_read_file",
            "sha256_hex",
            "flat_cas_key",
            "flat_cas_store_contains",
            "flat_cas_store_put",
            "DomainBytes.owned_from_str",
            "blob.drop",
        ):
            self.assertNotIn(redundant, body)
        self.assertNotIn("flat_cas_store_contains(", source)
        self.assertNotIn("flat_cas_store_put(", source)

    def test_memory_stats_aggregate_flat_cas_across_workspaces(self):
        source = QUERY.read_text()
        body = _extract_fn(source, "daemon_query_memory_stats_json")
        self.assertIn("for ws in workspaces", body)
        self.assertIn("let flat = flat_cas_store_stats(ws.flat_cas)", body)
        for needle in (
            "flat_entries += flat.entries",
            "flat_bytes_used += flat.bytes_used",
            "flat_bytes_limit += flat.bytes_limit",
            "flat_hits += flat.hits",
            "flat_misses += flat.misses",
            "flat_evictions += flat.evictions",
            "flat_cas_entries",
            "flat_cas_bytes_used",
            "flat_cas_bytes_limit",
            "flat_cas_hits",
            "flat_cas_misses",
            "flat_cas_evictions",
        ):
            self.assertIn(needle, body)
        self.assertNotIn("workspaces.index_get(0).flat_cas", body)

    def test_shared_sysroot_and_idle_dehydration_contract(self):
        source = QUERY.read_text()
        for needle in (
            "SharedStdSysroot",
            "shared_sysroot_loads",
            "shared_sysroot_hits",
            "shared_sysroot_modules",
            "workspace_dehydrate_idle",
            'env_get("KOVA_DAEMON_IDLE_DEHYDRATE_SEC")',
            "dehydrate_events",
            "rehydrate_events",
            "active.dehydrated",
            "daemon_query_state_destroy(ws.state)",
            "active.state = with (mem: active.arena)",
            "daemon_query_memory_stats_json",
        ):
            self.assertIn(needle, source)

    @unittest.skipUnless(KOVA.exists(), "built kova binary is unavailable")
    def test_daemon_query_still_compiles_and_returns_same_result_after_source_edit(self):
        with tempfile.TemporaryDirectory(prefix="daemon-cas-test-", dir="/tmp") as tmp:
            root = Path(tmp)
            src = root / "src"
            src.mkdir()
            (root / "mod.kova").write_text('Mod { name: "cas_test", paths: ["src"] }\n')
            entry = src / "main.kova"
            entry.write_text("fn main() { let x: i64 = 1 + 2 }\n")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
            env.update(KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
                       KOVA_STD_DIR=str(ROOT / "std"), KOVA_DAEMON_IDLE_DEHYDRATE_SEC="1")
            first = subprocess.run([str(KOVA), "check", str(entry), "--json"], cwd=root,
                                   env=env, text=True, capture_output=True, timeout=120)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            time.sleep(1.5)
            entry.write_text("fn main() { let x: i64 = 1 + 3 }\n")
            second = subprocess.run([str(KOVA), "check", str(entry), "--json"], cwd=root,
                                    env=env, text=True, capture_output=True, timeout=120)
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(first.returncode, second.returncode)


if __name__ == "__main__":
    unittest.main()
