"""KOV-1918. Local Git seed only, then replay with the origin disconnected."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import test_official_offline_pkg_discovery_kov1826 as offline

ROOT = offline.ROOT
sys.path.insert(0, str(ROOT / "scripts"))
import dep_upgrade_report as report
import trust_manifest

OLD = """package leaf
@no_alloc
pub fn val() -> i64 { return 1 }
"""
NEW = """package leaf
import std.sync.{Semaphore}
extern "C" fn sqlite3_libversion_number() -> i32
pub fn val() -> i64 {
    let sem = Semaphore.new(1)
    sem.destroy()
    return unsafe {
        @trusted_premise(true, reason: "Reviewed SQLite ABI")
        sqlite3_libversion_number() as i64
    }
}
"""


class OfflineUpgrade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = offline._clean_env({"GIT_ALLOW_PROTOCOL": "file", "KOVA_SOURCE_ROOT": str(ROOT),
                                       "KOVA_STD_DIR": str(ROOT / "std")})

    def cli(self, app, *args):
        p = offline._run_kova(*args, cwd=app, env=self.env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def snapshot(self, version, source, native, targets):
        base = self.root / version
        repo, app = base / "origin", base / "app"
        bridge = app / "bridge"
        bridge.mkdir(parents=True)
        offline._create_git_pkg(repo, "leaf", 1)
        extra = f', links_native: "{native}"' if native else ""
        (repo / "mod.kova").write_text(f'Mod {{ name: "leaf", version: "{version}"{extra} }}\n')
        (repo / "leaf.kova").write_text(source)
        (repo / "targets.json").write_text(json.dumps(targets))
        offline._git(repo, "add", ".")
        offline._git(repo, "commit", "-m", version)
        rev = offline._git(repo, "rev-parse", "HEAD")
        (bridge / "mod.kova").write_text(
            'Mod { name: "bridge", version: "1.0.0", deps: { '
            f'leaf: {{ git: "{repo.as_posix()}", rev: "{rev}" }} }} }}\n')
        (bridge / "bridge.kova").write_text(
            'package bridge\nimport leaf\npub fn read() -> i64 { return leaf.val() }\n')
        (app / "mod.kova").write_text(
            'Mod { name: "app", version: "1.0.0", deps: { bridge: { path: "./bridge" } } }\n')
        (app / "main.kova").write_text(
            'package main\nimport bridge\npub fn main() -> i64 { return bridge.read() }\n')
        self.cli(app, "fetch")
        repo.rename(base / "disconnected")
        lock = app / "kova.lock"
        frozen = lock.read_bytes()
        self.cli(app, "fetch", "--offline")
        self.cli(app, "check", "main.kova")
        self.assertEqual(lock.read_bytes(), frozen)
        pins = json.loads(frozen)
        leaf, = [p for p in pins["packages"] if p["name"] == "leaf"]
        self.assertEqual((leaf["vers"], leaf["rev"]), (version, rev))
        cache = app / ".kova-cache" / f"leaf@{rev}"
        cached = cache / "leaf.kova"
        self.assertEqual(cached.read_text(), source)
        self.assertEqual((cache / "mod.kova").read_text(), (base / "disconnected/mod.kova").read_text())
        inspected = json.loads(self.cli(app, "inspect", "ai-context", str(cached), "--format=json"))
        fn, = [s for s in inspected["symbols"] if s["qualified_name"] == "leaf.val"]
        fn["annotations"] = [{"name": a.lstrip("@")} for a in fn["annotations"]]
        surface = {"schema": "kova.substitutability.snapshot.v1", "version": version,
                   "declarations": [fn]}
        # Reviewed edges for these exact bodies, not an inferred whole-program graph.
        api = {"api": "leaf.val", "package_path": ["bridge", "leaf"],
               "callers": ["main.main", "bridge.read"], "manual": {}, "paths": [], "unknown": []}
        if native:
            sdk = trust_manifest.inspect_api(str(offline._kova_bin()), "std.sync.Semaphore.new")
            api["manual"] = sdk["manual"]
            api["unknown"] = sdk["unknown"]
            for path in sdk["paths"]:
                api["paths"].append(dict(path, via=["leaf.val"] + path["via"]))
            api["paths"].extend([
                {"kind": "trusted", "via": ["leaf.val"], "premise": "Reviewed SQLite ABI"},
                {"kind": "unsafe", "via": ["leaf.val", "leaf.sqlite3_libversion_number"]},
            ])
        support = json.loads((cache / "targets.json").read_text())
        inventory = json.loads((ROOT / "toolchain-sdk.lock.json").read_text())["targets"]
        self.assertTrue(all(inventory[t]["sha256"] for t in support))
        reviews = {
            "bridge": {"apis": [
                {"api": "bridge.read", "package_path": ["bridge"], "callers": ["main.main"],
                 "manual": {}, "paths": []}]},
            "leaf": {"pin": copy.deepcopy(leaf), "offline_cache_hit": cached.is_file(),
                     "frozen_provenance": "verified",
                     "targets": support, "surface": surface, "apis": [api]},
        }
        return {"lock": pins, "reviews": reviews}, app, cached

    def test_invalid_input_uses_cli_error(self):
        path = self.root / "bad.json"
        for document in ({"reviews": [], "lock": {"lock_version": 1, "packages": []}},
                         {"reviews": {}, "lock": []}, []):
            path.write_text(json.dumps(document))
            result = subprocess.run([sys.executable, "-B", report.__file__, path, path],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("error:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(result.stdout)

    def test_upgrade(self):
        old, _, _ = self.snapshot("1.0.0", OLD, None, ["macos-arm64", "linux-x86_64"])
        new, app, cached = self.snapshot("2.0.0", NEW, "sqlite3", ["macos-arm64"])
        files = [self.root / "old.json", self.root / "new.json"]
        for path, snapshot in zip(files, (old, new)):
            path.write_text(json.dumps(snapshot))
        lock = app / "kova.lock"
        original = lock.read_bytes()
        result = json.loads(subprocess.check_output(
            [sys.executable, "-B", report.__file__, *files], cwd=self.root))
        self.assertEqual(lock.read_bytes(), original)
        first = result["first_introduced"]
        self.assertEqual(first["package"], "leaf")
        self.assertEqual(first["package_path"], ["bridge", "leaf"])
        self.assertEqual(first["call_path"], ["main.main", "bridge.read", "leaf.val"])
        bridge, leaf = result["packages"]
        self.assertEqual(bridge["source_verification"]["new"]["frozen_provenance"], "unknown")
        self.assertEqual((leaf["defining_package"], leaf["old_version"], leaf["new_version"]),
                         ("leaf", "1.0.0", "2.0.0"))
        added = leaf["trust_delta"]["added"]
        self.assertEqual({a["kind"] for a in added}, {"native", "unsafe", "manual", "trusted", "ffi"})
        self.assertIn(first["call_path"] + ["std.sync.Semaphore.new", "std.sync.keel_sync_sem_create"],
                      [a["call_path"] for a in added])
        by_kind = {a["kind"]: a for a in added}
        self.assertEqual(by_kind["native"]["call_path"], "unknown")
        self.assertEqual(by_kind["native"]["detail"], "sqlite3")
        self.assertEqual(by_kind["unsafe"]["call_path"], first["call_path"] + ["leaf.sqlite3_libversion_number"])
        self.assertEqual(by_kind["trusted"]["detail"], "Reviewed SQLite ABI")
        self.assertTrue(leaf["unknowns"]["new"])
        self.assertEqual(leaf["target_support"]["lost"], ["linux-x86_64"])
        decl, = leaf["behavioral_guarantees"]["declarations"]
        self.assertEqual((decl["key"], decl["classification"]), ("leaf.val|kind=fn", "breaking"))
        self.assertIn("no_alloc", str(decl["changes"]))
        provenance = leaf["source_verification"]["new"]
        self.assertEqual(provenance["locked_capabilities"], [])
        self.assertEqual(provenance["capabilities"], "unknown")
        self.assertIs(provenance["offline_cache_hit"], True)
        self.assertEqual(provenance["frozen_provenance"], "verified")
        self.assertEqual(provenance["update_authorized"], "unknown")
        cached.write_text(OLD)
        failed = offline._run_kova("fetch", "--offline", cwd=app, env=self.env)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("digest mismatch", failed.stdout + failed.stderr)
        self.assertEqual(lock.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
