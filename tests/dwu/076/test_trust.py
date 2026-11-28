"""Ed25519, trust-store, and signed identity verification tests."""

from __future__ import annotations

from dataclasses import replace
import json
import unittest

import support
from tools.registry.lock_trust import (
    ExpiredKeyError,
    LockTrustError,
    Lockfile,
    LockedPackage,
    MissingSignatureError,
    RevokedKeyError,
    SignatureMetadata,
    SignatureMismatchError,
    TrustStore,
    TrustedKey,
    UnknownKeyError,
    canonical_index_payload,
    canonical_lock_payload,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    index_package_payload_bytes,
    parse_lockfile,
    parse_trust_store,
    serialize_trust_store,
    trust_store_from_mapping,
    validate_trust_store,
    validate_trusted_key,
    verify_index,
    verify_lockfile,
    verify_signature,
)


class Ed25519VectorTests(unittest.TestCase):
    def test_rfc8032_empty_message_vector(self) -> None:
        seed = bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"
        )
        public = bytes.fromhex(
            "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
        )
        signature = bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
        self.assertEqual(ed25519_public_key(seed), public)
        self.assertEqual(ed25519_sign(seed, b""), signature)
        self.assertEqual(ed25519_public_key(seed.hex()), public)
        self.assertEqual(ed25519_sign(seed.hex(), ""), signature)
        self.assertTrue(ed25519_verify(public, b"", signature))
        self.assertFalse(ed25519_verify(public, b"x", signature))

    def test_signatures_are_deterministic_and_namespaced(self) -> None:
        first = support.SIGNER.sign(b"payload")
        second = support.SIGNER.sign(b"payload")
        self.assertEqual(first, second)
        self.assertNotEqual(first, support.OTHER_SIGNER.sign(b"payload"))
        store = TrustStore((support.SIGNER.trusted_key(),))
        self.assertEqual(verify_signature(b"payload", first, store).key_id, support.KEY_ID)
        raw = SignatureMetadata(
            algorithm="ed25519",
            key_id=support.KEY_ID,
            value=support.SIGNER.sign_bytes(b"payload"),
        )
        self.assertEqual(
            verify_signature(b"payload", raw, store).key_id,
            support.KEY_ID,
        )

    def test_signing_key_public_key_matches_trusted_key(self) -> None:
        trusted = support.SIGNER.trusted_key()
        self.assertEqual(trusted.public_key, support.SIGNER.public_key)
        self.assertEqual(trusted.fingerprint, support.sha256_bytes(trusted.public_key_bytes))
        self.assertNotIn(support.SEED.hex(), repr(support.SIGNER))


class TrustStoreTests(unittest.TestCase):
    def test_fixture_round_trips_canonically(self) -> None:
        fixture = support.fixture_bytes("trust_store.json")
        store = parse_trust_store(fixture)
        self.assertEqual(store.key(support.KEY_ID).public_key, support.SIGNER.public_key)
        self.assertEqual(serialize_trust_store(store).encode("utf-8"), fixture)
        self.assertEqual(
            (store.to_json() + "\n").encode("utf-8"),
            fixture,
        )
        self.assertTrue(store.digest.startswith("sha256:"))

    def test_keys_sort_deterministically(self) -> None:
        first = trust_store_from_mapping(
            {
                "format": "kovar.registry.trust/v1",
                "keys": [
                    support.OTHER_SIGNER.trusted_key().to_mapping(),
                    support.SIGNER.trusted_key().to_mapping(),
                ],
            }
        )
        second = trust_store_from_mapping(
            {
                "format": "kovar.registry.trust/v1",
                "keys": list(reversed(
                    [key.to_mapping() for key in first.keys]
                )),
            }
        )
        self.assertEqual(first, second)
        self.assertEqual(
            [key.key_id for key in first.keys],
            sorted([support.KEY_ID, support.OTHER_KEY_ID]),
        )
        self.assertEqual(serialize_trust_store(first), serialize_trust_store(second))
        unsorted = TrustStore(tuple(reversed(first.keys)))
        self.assertEqual(unsorted.digest, first.digest)
        self.assertEqual(unsorted.body(), first.body())

    def test_duplicate_key_ids_are_rejected(self) -> None:
        key = support.SIGNER.trusted_key()
        with self.assertRaises(LockTrustError) as raised:
            validate_trust_store(TrustStore((key, key)))
        self.assertEqual(raised.exception.code, "duplicate_key_id")

    def test_hex_public_keys_are_normalized(self) -> None:
        key = TrustedKey(
            key_id=support.KEY_ID,
            public_key=support.SIGNER.public_key_bytes.hex(),
        )
        normalized = validate_trusted_key(key)
        self.assertEqual(normalized.public_key, support.SIGNER.public_key)
        raw = TrustedKey(
            key_id=support.KEY_ID,
            public_key=support.SIGNER.public_key_bytes,
        )
        self.assertEqual(
            validate_trusted_key(raw).public_key,
            support.SIGNER.public_key,
        )

    def test_invalid_public_keys_are_rejected(self) -> None:
        with self.assertRaises(LockTrustError) as raised:
            validate_trusted_key(
                TrustedKey(
                    key_id=support.KEY_ID,
                    public_key="A" * 43,
                )
            )
        self.assertEqual(raised.exception.code, "invalid_public_key")

    def test_optional_trust_digest_is_verified(self) -> None:
        body = support.trust_store().body()
        body["digest"] = support.trust_store().digest
        self.assertEqual(
            trust_store_from_mapping(body).digest,
            support.trust_store().digest,
        )
        body["digest"] = "sha256:" + "0" * 64
        with self.assertRaises(LockTrustError) as raised:
            trust_store_from_mapping(body)
        self.assertEqual(raised.exception.code, "digest_mismatch")

    def test_unknown_members_are_rejected(self) -> None:
        document = support.trust_store().body()
        document["unexpected"] = True
        with self.assertRaises(LockTrustError) as raised:
            trust_store_from_mapping(document)
        self.assertEqual(raised.exception.code, "unknown_field")

    def test_embedded_trust_schema_refs_resolve_from_root_schema(self) -> None:
        schema = json.loads(
            (
                support.REPO_ROOT
                / "tools"
                / "registry"
                / "lock_trust"
                / "schema.json"
            ).read_text(encoding="utf-8")
        )
        root_id = schema["$id"]
        trust_store = schema["$defs"]["trustStore"]
        refs = (
            trust_store["properties"]["digest"]["$ref"],
            trust_store["properties"]["keys"]["items"]["$ref"],
        )
        for reference in refs:
            document, _, fragment = reference.partition("#")
            self.assertEqual(document, root_id)
            target = schema
            for part in fragment.strip("/").split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
            self.assertIsInstance(target, dict)


class KeyStatusTests(unittest.TestCase):
    def test_active_key_verifies(self) -> None:
        store = support.trust_store()
        self.assertEqual(
            store.verify_key(support.KEY_ID, now=support.NOW).key_id,
            support.KEY_ID,
        )

    def test_unknown_key_is_rejected(self) -> None:
        signature = support.SIGNER.sign(b"payload")
        with self.assertRaises(UnknownKeyError) as raised:
            verify_signature(
                b"payload",
                signature,
                TrustStore((support.OTHER_SIGNER.trusted_key(),)),
            )
        self.assertEqual(raised.exception.code, "unknown_key")

    def test_revoked_key_is_rejected(self) -> None:
        with self.assertRaises(RevokedKeyError) as raised:
            support.revoked_store().verify_key(support.KEY_ID, now=support.NOW)
        self.assertEqual(raised.exception.code, "revoked_key")
        with self.assertRaises(RevokedKeyError):
            support.trust_store().revoke(support.KEY_ID).verify_key(
                support.KEY_ID,
                now=support.NOW,
            )

    def test_explicit_expired_key_is_rejected(self) -> None:
        with self.assertRaises(ExpiredKeyError) as raised:
            support.expired_store().verify_key(support.KEY_ID, now=support.NOW)
        self.assertEqual(raised.exception.code, "expired_key")
        with self.assertRaises(ExpiredKeyError):
            support.trust_store().expire(support.KEY_ID).verify_key(
                support.KEY_ID,
                now=support.NOW,
            )

    def test_expiration_timestamp_is_evaluated_at_the_boundary(self) -> None:
        store = support.expiring_store(support.EARLY)
        self.assertEqual(
            store.verify_key(
                support.KEY_ID,
                now="2025-12-31T23:59:59Z",
            ).key_id,
            support.KEY_ID,
        )
        with self.assertRaises(ExpiredKeyError):
            store.verify_key(support.KEY_ID, now=support.EARLY)

    def test_signature_mismatch_is_rejected(self) -> None:
        signature = support.SIGNER.sign(b"expected")
        with self.assertRaises(SignatureMismatchError) as raised:
            verify_signature(
                b"tampered",
                signature,
                support.trust_store(),
            )
        self.assertEqual(raised.exception.code, "signature_mismatch")

    def test_payload_mapping_order_does_not_matter(self) -> None:
        signature = support.SIGNER.sign({"a": 1, "b": 2})
        self.assertEqual(
            verify_signature(
                {"b": 2, "a": 1},
                signature,
                support.trust_store(),
            ).key_id,
            support.KEY_ID,
        )


class SignedIdentityTests(unittest.TestCase):
    def test_golden_lock_verifies(self) -> None:
        lockfile = parse_lockfile(support.fixture_bytes("lockfile.json"))
        trust = parse_trust_store(support.fixture_bytes("trust_store.json"))
        report = verify_lockfile(lockfile, trust, now=support.NOW)
        self.assertTrue(report.ok)
        self.assertEqual(report.packages, ("http_client@1.4.3", "json_core@1.2.0"))
        self.assertEqual(report.key_ids, (support.KEY_ID,))
        self.assertEqual(report.digest, lockfile.digest)

    def test_unsigned_structure_can_be_explicitly_inspected(self) -> None:
        lockfile = parse_lockfile(support.fixture_bytes("lockfile.json"))
        unsigned = Lockfile(
            packages=tuple(
                replace(package, signature=None)
                for package in lockfile.packages
            ),
            index_digest=lockfile.index_digest,
        )
        report = verify_lockfile(
            unsigned,
            TrustStore(()),
            require_signatures=False,
        )
        self.assertFalse(report.signed)
        self.assertEqual(
            report.packages,
            ("http_client@1.4.3", "json_core@1.2.0"),
        )

    def test_generic_signature_verifies_canonical_lock_payload(self) -> None:
        lockfile = parse_lockfile(support.fixture_bytes("lockfile.json"))
        signature = support.SIGNER.sign(canonical_lock_payload(lockfile))
        self.assertEqual(
            verify_signature(
                canonical_lock_payload(lockfile),
                signature,
                support.trust_store(),
                now=support.NOW,
            ).key_id,
            support.KEY_ID,
        )

    def test_signature_helpers_accept_models_directly(self) -> None:
        lockfile = parse_lockfile(support.fixture_bytes("lockfile.json"))
        signature = support.SIGNER.sign(lockfile)
        self.assertEqual(
            verify_signature(
                lockfile,
                signature,
                support.trust_store(),
                now=support.NOW,
            ).key_id,
            support.KEY_ID,
        )
        snapshot = support.release_snapshot()
        index_signature = support.SIGNER.sign(snapshot)
        self.assertEqual(
            verify_signature(
                snapshot,
                index_signature,
                support.trust_store(),
                now=support.NOW,
            ).key_id,
            support.KEY_ID,
        )

    def test_locked_package_tamper_is_rejected(self) -> None:
        package = LockedPackage(
            name="a",
            version="1.0.0",
            source=support.source("a", "1.0.0"),
            signature=SignatureMetadata(
                algorithm="ed25519",
                key_id=support.KEY_ID,
                value="A" * 86,
            ),
        )
        from tools.registry.lock_trust import verify_locked_package

        with self.assertRaises(SignatureMismatchError):
            verify_locked_package(package, support.trust_store(), now=support.NOW)

    def test_whole_index_signature_verifies(self) -> None:
        snapshot = support.release_snapshot()
        signature = support.SIGNER.sign(canonical_index_payload(snapshot))
        report = verify_index(
            snapshot,
            support.trust_store(),
            signature,
            now=support.NOW,
            require_all=True,
        )
        self.assertTrue(report.ok)
        self.assertTrue(report.signed)
        self.assertEqual(report.digest, snapshot.digest)

    def test_per_package_index_signatures_verify(self) -> None:
        snapshot = support.release_snapshot()
        signatures = {
            f"{record.name}@{record.version}": support.SIGNER.sign(
                index_package_payload_bytes(record)
            )
            for record in snapshot.packages
        }
        report = verify_index(
            snapshot,
            support.trust_store(),
            signatures,
            now=support.NOW,
            require_all=True,
        )
        self.assertEqual(
            report.packages,
            ("http_client@1.4.3", "json_core@1.2.0"),
        )

    def test_missing_package_signature_is_rejected_when_required(self) -> None:
        snapshot = support.release_snapshot()
        record = snapshot.packages[0]
        signatures = {
            f"{record.name}@{record.version}": support.SIGNER.sign(
                index_package_payload_bytes(record)
            )
        }
        with self.assertRaises(LockTrustError) as raised:
            verify_index(
                snapshot,
                support.trust_store(),
                signatures,
                now=support.NOW,
                require_all=True,
            )
        self.assertEqual(raised.exception.code, "missing_signature")

    def test_require_all_rejects_an_unsigned_index(self) -> None:
        snapshot = support.release_snapshot()
        for store in (None, support.trust_store()):
            with self.subTest(trust_store=store is not None):
                with self.assertRaises(MissingSignatureError) as raised:
                    verify_index(
                        snapshot,
                        store,
                        now=support.NOW,
                        require_all=True,
                    )
                self.assertEqual(raised.exception.code, "missing_signature")

    def test_modified_index_payload_invalidates_signature(self) -> None:
        original = support.release_snapshot()
        signature = support.SIGNER.sign(canonical_index_payload(original))
        changed = support.snapshot(
            support.package("json_core", "1.2.1"),
            support.package(
                "http_client",
                "1.4.3",
                normal=(support.dependency("json_core", "^1.2.0"),),
            ),
        )
        with self.assertRaises(SignatureMismatchError):
            verify_index(
                changed,
                support.trust_store(),
                signature,
                now=support.NOW,
            )

    def test_index_key_status_is_checked_without_signatures(self) -> None:
        snapshot = support.release_snapshot()
        report = verify_index(
            snapshot,
            support.trust_store(),
            now=support.NOW,
        )
        self.assertFalse(report.signed)
        self.assertEqual(report.key_ids, (support.KEY_ID,))
        with self.assertRaises(RevokedKeyError):
            verify_index(
                snapshot,
                support.revoked_store(),
                now=support.NOW,
            )


if __name__ == "__main__":
    unittest.main()
