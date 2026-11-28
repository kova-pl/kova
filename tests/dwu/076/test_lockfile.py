"""Canonical lockfile round-trip, digest, and rejection tests."""

from __future__ import annotations

import hashlib
import json
import unittest

import support
from tools.registry.lock_trust import (
    DependencyEdge,
    DuplicateKeyError,
    LockedPackage,
    Lockfile,
    LockTrustError,
    canonical_json_bytes,
    lockfile_digest,
    parse_lockfile,
    serialize_lockfile,
)


class GoldenLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = support.fixture_bytes("lockfile.json")
        cls.lockfile = parse_lockfile(cls.fixture)
        cls.mapping = json.loads(cls.fixture)

    def test_golden_lock_is_exact(self) -> None:
        self.assertEqual(
            serialize_lockfile(self.lockfile).encode("utf-8"),
            self.fixture,
        )
        self.assertEqual(
            (self.lockfile.to_json() + "\n").encode("utf-8"),
            self.fixture,
        )

    def test_round_trip_preserves_digest_and_signatures(self) -> None:
        reparsed = parse_lockfile(
            serialize_lockfile(self.lockfile),
            require_canonical=True,
        )
        self.assertEqual(reparsed, self.lockfile)
        self.assertEqual(reparsed.digest, self.lockfile.digest)
        self.assertEqual(
            reparsed.package("http_client").signature,
            self.lockfile.package("http_client").signature,
        )

    def test_digest_preimage_excludes_the_digest_member(self) -> None:
        body = {
            key: value
            for key, value in self.mapping.items()
            if key != "digest"
        }
        expected = "sha256:" + hashlib.sha256(
            canonical_json_bytes(body)
        ).hexdigest()
        self.assertEqual(self.mapping["digest"], expected)
        self.assertEqual(lockfile_digest(self.lockfile), expected)

    def test_reordered_packages_and_edges_serialize_identically(self) -> None:
        packages = tuple(
            package.__class__(
                name=package.name,
                version=package.version,
                source=package.source,
                dependencies=tuple(reversed(package.dependencies)),
                signature=package.signature,
            )
            for package in reversed(self.lockfile.packages)
        )
        reordered = Lockfile(
            packages=packages,
            index_digest=self.lockfile.index_digest,
        )
        self.assertEqual(
            serialize_lockfile(reordered).encode("utf-8"),
            self.fixture,
        )
        self.assertEqual(reordered.body(), self.lockfile.body())

    def test_tampered_package_is_rejected_by_digest(self) -> None:
        tampered = json.loads(self.fixture)
        tampered["packages"][0]["version"] = "9.9.9"
        with self.assertRaises(LockTrustError) as raised:
            parse_lockfile(json.dumps(tampered))
        self.assertEqual(raised.exception.code, "digest_mismatch")

    def test_noncanonical_text_is_opt_in_rejection(self) -> None:
        pretty = json.dumps(self.mapping, indent=2)
        self.assertEqual(parse_lockfile(pretty).digest, self.lockfile.digest)
        with self.assertRaises(LockTrustError) as raised:
            parse_lockfile(pretty, require_canonical=True)
        self.assertEqual(raised.exception.code, "non_canonical")

    def test_hex_signatures_normalize_to_base64url(self) -> None:
        document = json.loads(self.fixture)
        signature = document["packages"][0]["signature"]
        raw = support.SIGNER.sign_bytes(
            self.lockfile.packages[0].payload_bytes()
        )
        signature["value"] = raw.hex()
        parsed = parse_lockfile(json.dumps(document))
        self.assertEqual(
            parsed.packages[0].signature.value,
            self.lockfile.packages[0].signature.value,
        )
        self.assertEqual(
            serialize_lockfile(parsed).encode("utf-8"),
            self.fixture,
        )

    def test_package_identity_properties_are_consistent(self) -> None:
        package = self.lockfile.package("http_client")
        self.assertEqual(package.artifact_digest, package.source.artifact_digest)
        self.assertEqual(package.signature_key_id, package.source.signature_key_id)
        self.assertEqual(package.key, ("http_client", "1.4.3"))
        self.assertEqual(
            package.dependencies,
            (DependencyEdge("json_core", "1.2.0"),),
        )

    def test_package_payload_is_independent_of_edge_order(self) -> None:
        source = support.source("a", "1.0.0")
        edges = (
            DependencyEdge("z", "1.0.0"),
            DependencyEdge("b", "2.0.0"),
        )
        first = LockedPackage(
            name="a",
            version="1.0.0",
            source=source,
            dependencies=edges,
        )
        second = LockedPackage(
            name="a",
            version="1.0.0",
            source=source,
            dependencies=tuple(reversed(edges)),
        )
        self.assertEqual(first.payload_bytes(), second.payload_bytes())

    def test_lock_values_are_immutable(self) -> None:
        package = self.lockfile.packages[0]
        with self.assertRaises((AttributeError, TypeError)):
            package.version = "9.9.9"  # type: ignore[misc]


class MalformedLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest = json.loads(
            (support.MALFORMED_DIR / "cases.json").read_text(encoding="utf-8")
        )

    def test_every_declared_case_has_one_fixture(self) -> None:
        declared = {case["file"] for case in self.manifest["cases"]}
        present = {
            path.name
            for path in support.MALFORMED_DIR.iterdir()
            if path.name != "cases.json"
        }
        self.assertEqual(declared, present)

    def test_every_fixture_fails_with_its_declared_code(self) -> None:
        for case in self.manifest["cases"]:
            with self.subTest(file=case["file"]):
                with self.assertRaises(LockTrustError) as raised:
                    parse_lockfile(
                        (support.MALFORMED_DIR / case["file"]).read_bytes()
                    )
                self.assertEqual(raised.exception.code, case["code"])
                self.assertTrue(raised.exception.path)

    def test_duplicate_json_keys_raise_the_specific_error(self) -> None:
        with self.assertRaises(DuplicateKeyError) as raised:
            parse_lockfile(
                (support.MALFORMED_DIR / "duplicate-json-key.json").read_bytes()
            )
        self.assertEqual(raised.exception.code, "duplicate_key")

    def test_trailing_junk_is_rejected(self) -> None:
        with self.assertRaises(LockTrustError) as raised:
            parse_lockfile(support.fixture_bytes("lockfile.json") + b"{}")
        self.assertEqual(raised.exception.code, "malformed_json")

    def test_unknown_edge_target_is_rejected_in_memory(self) -> None:
        package = LockedPackage(
            name="a",
            version="1.0.0",
            source=support.source("a", "1.0.0"),
            dependencies=(DependencyEdge("b", "1.0.0"),),
            signature=support.SIGNER.sign(b"not relevant"),
        )
        with self.assertRaises(LockTrustError) as raised:
            serialize_lockfile(Lockfile(packages=(package,)))
        self.assertEqual(raised.exception.code, "missing_lock_target")


class DeepGraphTests(unittest.TestCase):
    def test_deep_acyclic_graph_parses_without_recursion(self) -> None:
        count = 1500
        packages = []
        for index in range(count):
            name = f"p{index:04d}"
            dependencies = []
            if index + 1 < count:
                dependencies.append(
                    {"name": f"p{index + 1:04d}", "version": "1.0.0"}
                )
            packages.append(
                {
                    "dependencies": dependencies,
                    "name": name,
                    "source": {
                        "artifact_digest": "sha256:" + hashlib.sha256(
                            name.encode("utf-8")
                        ).hexdigest(),
                        "kind": "tarball",
                        "signature_key_id": support.KEY_ID,
                        "url": f"https://pkg.kovar.dev/{name}-1.0.0.tar.zst",
                    },
                    "version": "1.0.0",
                }
            )
        body = {
            "format": "kovar.registry.lock/v1",
            "packages": packages,
        }
        document = {
            **body,
            "digest": "sha256:" + hashlib.sha256(
                canonical_json_bytes(body)
            ).hexdigest(),
        }
        lockfile = parse_lockfile(
            json.dumps(document),
            require_signatures=False,
        )
        self.assertEqual(len(lockfile.packages), count)
        self.assertEqual(
            lockfile.package("p0000").dependencies,
            (DependencyEdge("p0001", "1.0.0"),),
        )


if __name__ == "__main__":
    unittest.main()
