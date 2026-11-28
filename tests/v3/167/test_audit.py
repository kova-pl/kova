"""End-to-end checks using signed locks and pinned offline fixtures."""

from dataclasses import replace
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from tools.registry.index_format import (
    Dependencies, Dependency, PackageRecord, Snapshot, Source, serialize_ndjson,
)
from tools.registry.lock_trust import (
    ContentAddressedCache, DependencyEdge, LockedPackage, Lockfile, SigningKey, TrustStore,
    canonical_json_bytes, lock_snapshot, sha256_bytes,
)

V1 = "1.0.0"
LEAF = "codec@1.2.0"
APP = "app@1.0.0"
LEFT = "left@1.0.0"
RIGHT = "right@1.0.0"
AT = "2026-01-01T00:00:00Z"
SIGNER = SigningKey.from_seed(bytes(range(32)), key_id="ed25519:release")
OTHER = SigningKey.from_seed(bytes(range(32, 64)), key_id="ed25519:other")
PATHS = [[APP, LEFT, LEAF], [APP, RIGHT, LEAF]]


def artifact(name, version):
    return f"{name}@{version}\n".encode()


def record(name, version=V1, deps=(), signer=SIGNER):
    source = Source("tarball", f"https://example.test/{name}-{version}.tar",
                    sha256_bytes(artifact(name, version)), signer.key_id)
    return PackageRecord(name, version, source, Dependencies(normal=tuple(
        Dependency(dep, "^1") for dep in deps
    )))


def snapshot(version="1.2.0"):
    return Snapshot(1, (
        record("app", deps=("right", "left")),
        record("left", deps=("codec",)),
        record("right", deps=("codec",)),
        record("codec", version),
    ))


def signed_package(entry, edges=(), signer=SIGNER):
    package = LockedPackage(entry.name, entry.version, entry.source, tuple(edges))
    return replace(package, signature=signer.sign(package))


def manifests_for(lock, scopes=None):
    packages = {}
    scopes = scopes or {}
    for package in lock.packages:
        capability_tags = ["." + domain for domain in sorted(scopes)]
        identity = f"{package.name}@{package.version}"
        packages[identity] = {
            "license": "MIT",
            "manifest": {
                "schema": "kovar.mod/v1", "name": package.name, "version": package.version,
                "capabilities": capability_tags,
                "requires": scopes if package.name == "codec" else {},
                "deps": {
                    edge.name: {"package": edge.name, "version": edge.version}
                    for edge in package.dependencies
                },
            },
        }
    return {"format": "kovar.manager.audit.manifests/v1", "packages": packages}


def versioned_graph(packages, roots=None):
    entries = [package.to_mapping() for package in sorted(packages, key=lambda pkg: pkg.key)]
    body = {"format": "kovar.manager.audit.lock-graph/v1", "packages": entries}
    if roots is not None:
        body["roots"] = sorted(roots)
    return {**body, "digest": sha256_bytes(canonical_json_bytes(body))}


def shuffle(value, rng):
    if isinstance(value, dict):
        items = list(value.items())
        rng.shuffle(items)
        return {key: shuffle(child, rng) for key, child in items}
    if isinstance(value, list):
        result = [shuffle(child, rng) for child in value]
        rng.shuffle(result)
        return result
    return value


class AuditTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.index = snapshot()
        self.lock = lock_snapshot(self.index, {"app": "^1"}, signer=SIGNER)
        self.cache = ContentAddressedCache(self.root / "cache")
        for package in self.lock.packages:
            self.cache.store_bytes(artifact(package.name, package.version))
        self.manifests = manifests_for(self.lock)
        self.policy = {
            "format": "kovar.manager.audit.policy/v1", "fail_on": "high",
            "grant_ceiling": {},
            "licenses": {
                "allow": ["MIT", "Apache-2.0"],
                "copyleft": ["GPL-3.0-only"],
                "deny": ["BUSL-1.1"],
                "exceptions": [],
            },
        }
        self.grant = {
            "schema": "kovar.authority.grant/v1", "id": "test-host",
            "boundaries": ["wasi", "native_ui"], "allow": {},
        }
        self.trust = TrustStore((SIGNER.trusted_key(),))
        self.advisories = {"format": "kovar.manager.audit.advisories/v1", "advisories": []}

    def write(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def run_audit(self, status, *options, lock=None, index=None, raw_lock=None, seed="17"):
        lock_path = self.write("lock.json", self.lock.to_mapping() if lock is None else lock)
        if raw_lock is not None:
            Path(lock_path).write_text(raw_lock, encoding="utf-8")
        index = self.index if index is None else index
        index_path = self.root / "index.ndjson"
        index_path.write_text(serialize_ndjson(index), encoding="utf-8")
        command = [
            sys.executable, "-B", "-m", "manager.audit", lock_path,
            "--manifests", self.write("manifests.json", self.manifests),
            "--policy", self.write("policy.json", self.policy),
            "--host-grant", self.write("grant.json", self.grant),
            "--boundary", "wasi", "--trust", self.write("trust.json", self.trust.to_mapping()),
            "--at", AT, "--advisories", self.write("advisories.json", self.advisories),
            "--cache", str(self.cache.root), "--index", str(index_path),
            "--index-digest", index.digest, *options,
        ]
        result = subprocess.run(command, capture_output=True, timeout=30,
                                env={**os.environ, "PYTHONHASHSEED": seed})
        self.assertEqual(result.returncode, status, (result.stdout, result.stderr))
        if status == 2:
            self.assertEqual(result.stdout, b"")
            self.assertNotIn(b"Traceback", result.stderr)
        else:
            self.assertEqual(result.stderr, b"")
        return result

    def report(self, status, *options, **kwargs):
        return json.loads(self.run_audit(status, *options, **kwargs).stdout)

    def matching(self, report, code, identity=LEAF):
        return [row for row in report["findings"] if row["code"] == code and row["package_id"] == identity]

    def assert_paths(self, report, code, paths=PATHS, identity=LEAF):
        rows = self.matching(report, code, identity)
        self.assertEqual([row["dependency_path"] for row in rows], paths, rows)
        return rows

    def set_advisories(self):
        self.advisories["advisories"] = [
            {"id": "TEST-2026-1", "package": "codec", "kind": "vulnerability",
             "range": ">=1.1,<2", "message": "Codec bounds check issue"},
            {"id": "deprecated-1", "package": "codec", "kind": "deprecation",
             "range": "^1", "message": "Codec release line deprecated"},
            {"id": "revoked-1", "package": "codec", "kind": "revocation",
             "range": "=1.2.0", "message": "Release provenance revoked"},
            {"id": "future-1", "package": "codec", "kind": "vulnerability",
             "range": "^2", "message": "Different release line"},
        ]

    def test_clean_solver_lock_and_real_cache(self):
        report = self.report(0, "--trust-digest", self.trust.digest)
        self.assertTrue(report["ok"])
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["lock_digest"], self.lock.digest)
        self.assertEqual(report["registry_index_digest"], self.index.digest)
        self.assertEqual(report["evaluated_at"], AT)

    def test_licenses_and_exact_exception_allowlist(self):
        packages = self.manifests["packages"]
        packages[LEFT]["license"] = "BUSL-1.1"
        packages[RIGHT]["license"] = "NOASSERTION"
        packages[LEAF]["license"] = "mit OR (GPL-3.0-only AND Apache-2.0)"
        report = self.report(1)
        self.assert_paths(report, "license_copyleft")
        self.assert_paths(report, "license_ambiguous")
        self.assert_paths(report, "license_disallowed", [[APP, LEFT]], LEFT)
        self.assert_paths(report, "license_missing", [[APP, RIGHT]], RIGHT)
        self.policy["licenses"]["exceptions"] = [
            {"package_id": "codec@1.1.0", "expression": packages[LEAF]["license"]},
            {"package_id": LEFT, "expression": "BUSL-1.1"},
        ]
        self.assert_paths(self.report(1), "license_copyleft")
        self.policy["licenses"]["exceptions"].append({
            "package_id": LEAF, "expression": "MIT OR (GPL-3.0-only AND Apache-2.0)",
        })
        report = self.report(0)
        self.assertEqual([row["code"] for row in report["findings"]], ["license_missing"])

    def test_spdx_with_does_not_erase_copyleft_and_invalid_is_ambiguous(self):
        self.manifests["packages"][LEAF]["license"] = "GPL-3.0-only WITH Bison-exception-2.2"
        self.assert_paths(self.report(1), "license_copyleft")
        self.policy["licenses"]["allow"].append("GPL-3.0-only WITH Bison-exception-2.2")
        self.assertEqual(self.report(0)["findings"], [])
        self.manifests["packages"][LEAF]["license"] = "MIT+OR Apache-2.0"
        self.assert_paths(self.report(0), "license_ambiguous")

    def test_authority_ceilings_and_host_denials(self):
        fs = {"actions": ["read"], "paths": ["/workspace/**"]}
        env = {"actions": ["read"], "keys": ["CI"]}
        net = {"actions": ["connect"], "hosts": ["api.example.test"], "ports": [443]}
        proc = {"actions": ["spawn"], "programs": ["git"]}
        self.manifests = manifests_for(self.lock, {"fs": [fs], "net": [net], "proc": [proc], "env": [env]})
        self.policy["grant_ceiling"] = {"fs": [fs], "env": [env]}
        self.grant["allow"] = {"fs": [fs], "proc": [proc], "env": [env]}
        self.grant["deny"] = [{
            "id": "secrets", "domain": "fs", "actions": ["read"], "paths": ["/workspace/secret/**"],
            "reason": {"code": "sensitive_resource", "message": "Secret directory is excluded"},
        }]
        report = self.report(1)
        for code, expected in [
            ("grant_ceiling_exceeded", {"net": None, "proc": None}),
            ("host_grant_mismatch", {"fs": "sensitive_resource", "net": "host_grant_missing",
                                     "proc": "boundary_unavailable"}),
        ]:
            rows = self.matching(report, code)
            for domain, reason in expected.items():
                selected = [row for row in rows if row["details"]["capability"]["domain"] == domain]
                self.assertEqual([row["dependency_path"] for row in selected], PATHS)
                if reason:
                    self.assertTrue(all(row["details"]["reason"]["code"] == reason for row in selected))
            self.assertEqual(len(rows), len(expected) * len(PATHS))

    def test_capability_elevation_on_lock_diff(self):
        previous_lock = self.lock
        previous = manifests_for(previous_lock, {
            "fs": [{"actions": ["read"], "paths": ["/workspace/**"]}],
            "env": [{"actions": ["read"], "keys": ["BUILD_*"]}],
        })
        self.index = snapshot("1.3.0")
        self.lock = lock_snapshot(self.index, {"app": "^1"}, signer=SIGNER)
        self.cache.store_bytes(artifact("codec", "1.3.0"))
        scopes = {
            "fs": [{"actions": ["read"], "paths": ["/workspace/project/**"]}],
            "env": [{"actions": ["read"], "keys": ["*"]}],
        }
        self.manifests = manifests_for(self.lock, scopes)
        self.policy["grant_ceiling"] = self.grant["allow"] = scopes
        options = ("--previous-lock", self.write("before.json", previous_lock.to_mapping()),
                   "--previous-manifests", self.write("before-manifests.json", previous))
        report = self.report(1, *options)
        paths = [[APP, LEFT, "codec@1.3.0"], [APP, RIGHT, "codec@1.3.0"]]
        rows = self.assert_paths(report, "capability_elevation", paths, "codec@1.3.0")
        self.assertEqual({row["details"]["capability"]["domain"] for row in rows}, {"env"})
        self.assertEqual(report["baseline_lock_digest"], previous_lock.digest)
        self.assertEqual(len(report["findings"]), 2)

    def test_baseline_authority_is_scoped_to_each_root(self):
        dependencies = tuple(pkg for pkg in self.lock.packages if pkg.name != "app")
        edges = self.lock.package("app").dependencies
        dependency_records = tuple(entry for entry in self.index.packages if entry.name != "app")
        baseline = (
            *dependencies,
            signed_package(record("app")),
            signed_package(record("app", "2.0.0", deps=("left", "right")), edges),
        )
        scopes = {"env": [{"actions": ["read"], "keys": ["CI"]}]}
        previous = manifests_for(Lockfile(baseline), scopes)
        previous["packages"][APP]["manifest"]["capabilities"] = []
        options = ("--previous-lock", self.write("before.json", versioned_graph(baseline)),
                   "--previous-manifests", self.write("before-manifests.json", previous))
        self.policy["grant_ceiling"] = self.grant["allow"] = scopes

        for versions, elevated in (
            ((V1, "2.0.0"), (V1,)),
            ((V1, "3.0.0"), (V1,)),
            (("3.0.0", "4.0.0"), ("3.0.0", "4.0.0")),
        ):
            with self.subTest(versions=versions):
                releases = tuple(record("app", version, deps=("left", "right")) for version in versions)
                packages = (*dependencies, *(signed_package(release, edges) for release in releases))
                for release in releases:
                    self.cache.store_bytes(artifact(release.name, release.version))
                self.manifests = manifests_for(Lockfile(packages), scopes)
                index = Snapshot(2, (*dependency_records, *releases))
                report = self.report(1, *options, lock=versioned_graph(packages), index=index)
                self.assert_paths(report, "capability_elevation", [
                    [f"app@{version}", path[1], LEAF] for version in elevated for path in PATHS
                ])

    def test_integrity_advisory_yank_corruption_and_untrusted_signer(self):
        self.set_advisories()
        leaf = self.lock.package("codec")
        self.cache.object_path(leaf.artifact_digest).write_bytes(b"tampered")
        self.cache.object_path(self.lock.package("right").artifact_digest).unlink()
        records = [
            replace(entry, yanked=True, yanked_reason="Provenance withdrawn",
                    source=replace(entry.source, artifact_digest=sha256_bytes(b"different release")))
            if entry.name == "codec" else entry
            for entry in self.index.packages
        ]
        self.index = Snapshot(2, tuple(records))
        self.trust = TrustStore((SIGNER.trusted_key(status="revoked"),))
        report = self.report(1)
        for code in ("known_vulnerability", "deprecated_version", "revoked_package",
                     "yanked_package", "registry_digest_mismatch", "artifact_digest_mismatch",
                     "untrusted_signer"):
            self.assert_paths(report, code)
        self.assert_paths(report, "artifact_unverified", [[APP, RIGHT]], RIGHT)
        self.assertEqual(self.matching(report, "untrusted_signer")[0]["details"]["reason"], "revoked_key")
        self.assertEqual(self.matching(report, "known_vulnerability")[0]["details"]["advisory_id"], "TEST-2026-1")
        text = self.run_audit(1, "--format", "text").stdout
        self.assertIn(b"FAIL", text)
        self.assertIn(b"app@1.0.0 -> left@1.0.0 -> codec@1.2.0", text)

    def test_unknown_missing_forged_and_expired_signatures(self):
        leaf = self.lock.package("codec")
        other = signed_package(record("codec", leaf.version, signer=OTHER), signer=OTHER)
        self.lock = Lockfile(tuple(other if pkg.name == leaf.name else pkg for pkg in self.lock.packages))
        rows = self.assert_paths(self.report(1), "untrusted_signer")
        self.assertEqual(rows[0]["details"]["reason"], "unknown_key")
        self.trust = TrustStore((SIGNER.trusted_key(), OTHER.trusted_key(expires_at=AT)))
        rows = self.assert_paths(self.report(1), "untrusted_signer")
        self.assertEqual(rows[0]["details"]["reason"], "expired_key")
        self.trust = TrustStore((SIGNER.trusted_key(), OTHER.trusted_key()))
        forged = replace(other, signature=replace(other.signature, value="00" * 64))
        forged_lock = Lockfile(tuple(forged if pkg.name == leaf.name else pkg for pkg in self.lock.packages))
        self.assert_paths(self.report(1, lock=forged_lock.to_mapping()), "signature_invalid")
        unsigned = replace(other, signature=None)
        unsigned_lock = Lockfile(tuple(unsigned if pkg.name == leaf.name else pkg for pkg in self.lock.packages))
        self.assert_paths(self.report(1, lock=unsigned_lock.to_mapping()), "signature_unverified")

    def test_diamond_conflict_and_registry_range_path_attribution(self):
        same_version = self.report(0)
        self.assertEqual(same_version["findings"], [])
        packages = list(self.lock.packages)
        packages.remove(self.lock.package("right"))
        release = record("codec", "2.0.0")
        packages.extend((signed_package(release), signed_package(
            record("right", deps=("codec",)), (DependencyEdge("codec", "2.0.0"),)
        )))
        self.cache.store_bytes(artifact("codec", "2.0.0"))
        self.manifests = manifests_for(Lockfile(tuple(packages)))
        index = Snapshot(2, (*self.index.packages, release))
        graph = versioned_graph(packages)
        report = self.report(1, index=index, lock=graph)
        other = "codec@2.0.0"
        rows = self.assert_paths(report, "diamond_version_conflict", [[APP, LEFT, LEAF]])
        self.assertEqual(rows[0]["details"]["conflicts_with"], [other])
        self.assert_paths(report, "diamond_version_conflict", [[APP, RIGHT, other]], other)
        self.assert_paths(report, "dependency_version_conflict", [[APP, RIGHT, other]], other)
        self.assertEqual(
            self.run_audit(1, index=index, lock=graph).stdout,
            self.run_audit(1, index=index, lock=shuffle(graph, random.Random(3))).stdout,
        )

    def test_explicit_root_retains_direct_and_transitive_paths(self):
        self.set_advisories()
        graph = versioned_graph(self.lock.packages, (APP, LEAF))
        report = self.report(1, lock=graph)
        self.assert_paths(report, "known_vulnerability", [*PATHS, [LEAF]])
        incomplete = versioned_graph(self.lock.packages, (LEFT,))
        self.assertIn(b"unreachable", self.run_audit(2, lock=incomplete).stderr)

    def test_versioned_graph_digest_orders_packages_by_name_and_version(self):
        lib, lib2 = record("lib", deps=("lib2",)), record("lib2")
        packages = (signed_package(lib, (DependencyEdge("lib2", V1),)), signed_package(lib2))
        for release in (lib, lib2):
            self.cache.store_bytes(artifact(release.name, release.version))
        self.manifests = manifests_for(Lockfile(packages))
        index = Snapshot(2, (lib, lib2))
        graph = versioned_graph(packages)
        expected = self.run_audit(0, lock=graph, index=index).stdout
        self.assertEqual(json.loads(expected)["lock_digest"], graph["digest"])
        graph["packages"].reverse()
        self.assertEqual(self.run_audit(0, lock=graph, index=index).stdout, expected)

    def test_versions_duplicated_across_independent_roots(self):
        release = record("codec", "2.0.0")
        other = "codec@2.0.0"
        packages = (*self.lock.packages, signed_package(release))
        self.cache.store_bytes(artifact("codec", "2.0.0"))
        self.manifests = manifests_for(Lockfile(packages))
        index = Snapshot(2, (*self.index.packages, release))
        report = self.report(0, index=index, lock=versioned_graph(packages))
        self.assert_paths(report, "duplicate_package_versions")
        self.assert_paths(report, "duplicate_package_versions", [[other]], other)
        self.assertFalse(self.matching(report, "diamond_version_conflict"))

    def test_shuffled_inputs_and_hash_seeds_produce_identical_json(self):
        self.set_advisories()
        self.manifests["packages"][LEAF]["license"] = "MIT OR GPL-3.0-only"
        original = self.lock.to_mapping()
        expected = self.run_audit(1, lock=original).stdout
        for seed in range(5):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                self.manifests = shuffle(self.manifests, rng)
                self.policy = shuffle(self.policy, rng)
                self.advisories = shuffle(self.advisories, rng)
                self.assertEqual(self.run_audit(1, lock=shuffle(original, rng), seed=str(seed)).stdout, expected)
        report = json.loads(expected)
        levels = ("critical", "high", "medium", "low")
        keys = [(levels.index(row["severity"]), row["category"], row["package_id"], row["dependency_path"])
                for row in report["findings"]]
        self.assertEqual(keys, sorted(keys))

    def test_malformed_input_rejected_without_report(self):
        original = self.lock.to_mapping()
        self.assertIn(b"duplicate", self.run_audit(2, raw_lock='{"format":1,"format":2}').stderr)
        self.assertIn(b"digest", self.run_audit(2, lock={**original, "digest": sha256_bytes(b"bad")}).stderr)
        entry = next(pkg for pkg in original["packages"] if pkg["name"] == "left")
        entry["dependencies"][0]["version"] = "2.0.0"
        self.assertIn(b"does not match", self.run_audit(2, lock=original).stderr)
        cycle = signed_package(record("codec", "1.2.0"), (DependencyEdge("app", V1),))
        packages = [cycle if pkg.name == "codec" else pkg for pkg in self.lock.packages]
        self.assertIn(b"cycle", self.run_audit(2, lock=versioned_graph(packages)).stderr)
        self.policy["licenses"]["allow"].append("MIT AND")
        self.assertIn(b"SPDX", self.run_audit(2).stderr)
        self.policy["licenses"]["allow"].pop()
        self.policy["fail_on"] = "maximum"
        self.assertIn(b"policy.fail_on", self.run_audit(2).stderr)

    def test_explicit_pins_are_checked(self):
        for option in ("--trust-digest", "--advisories-digest", "--index-digest"):
            with self.subTest(option=option):
                self.assertIn(b"pin does not match", self.run_audit(2, option, sha256_bytes(b"wrong")).stderr)

    def test_non_string_advisory_range_is_an_input_error(self):
        self.set_advisories()
        for value in ([], {}):
            with self.subTest(value=value):
                self.advisories["advisories"][0]["range"] = value
                self.assertIn(b"advisory.range: must be a string", self.run_audit(2).stderr)

    def test_missing_current_manifest_is_a_finding(self):
        del self.manifests["packages"][LEAF]
        self.assert_paths(self.report(1), "manifest_missing")

    def test_transitive_domain_closure_uses_locked_edges(self):
        scopes = {"env": [{"actions": ["read"], "keys": ["CI"]}]}
        self.manifests = manifests_for(self.lock, scopes)
        self.policy["grant_ceiling"] = self.grant["allow"] = scopes
        self.manifests["packages"][LEFT]["manifest"]["capabilities"] = []
        rows = self.assert_paths(self.report(1), "capability_aggregation_mismatch", [[APP, LEFT]], LEFT)
        self.assertEqual(rows[0]["details"]["observed"], ["env"])

    def test_authority_json_normalizes_integral_ports(self):
        net = {"actions": ["connect"], "hosts": ["api.example.test"], "ports": [443]}
        scopes = {"net": [net]}
        self.manifests = manifests_for(self.lock, scopes)
        self.policy["grant_ceiling"] = self.grant["allow"] = scopes
        expected = self.run_audit(0).stdout
        net["ports"] = [443.0]
        self.assertEqual(self.run_audit(0).stdout, expected)
        net["ports"] = [443.5]
        self.assertIn(b"must be an integer", self.run_audit(2).stderr)


if __name__ == "__main__":
    unittest.main()
