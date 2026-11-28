"""Source identity and yank semantics for DWU 014."""

from __future__ import annotations

import unittest

import support
from tools.registry.index_format import (
    Dependencies,
    Dependency,
    IndexFormatError,
    Source,
    parse_snapshot,
    serialize_snapshot,
    validate_source,
    validate_yanked,
)


class SourceIdentityTests(unittest.TestCase):
    def test_tarball_identity_is_preserved(self) -> None:
        record = support.package(
            name="http_client",
            version="1.4.3",
            dependencies=Dependencies(
                normal=(
                    Dependency("json_core", "^1.2.0", ("tls", "std")),
                    Dependency("log_core", ">= 0.4.0, < 0.5.0"),
                ),
                dev=(Dependency("test_harness", "^0.3.0"),),
                build=(Dependency("codegen", "^2.1.0"),),
            ),
        )
        encoded = serialize_snapshot(support.snapshot(record))
        parsed = parse_snapshot(encoded)
        source = parsed.packages[0].source
        self.assertEqual(source.kind, "tarball")
        self.assertEqual(
            source.artifact_digest,
            "sha256:" + "c" * 64,
        )
        self.assertEqual(source.signature_key_id, "ed25519:demo")
        self.assertIsNone(source.revision)

    def test_git_identity_requires_a_full_lowercase_revision(self) -> None:
        record = support.package(
            record_source=support.source(
                kind="git",
                revision="a" * 40,
            )
        )
        parsed = parse_snapshot(serialize_snapshot(support.snapshot(record)))
        self.assertEqual(parsed.packages[0].source.revision, "a" * 40)
        with self.assertRaises(IndexFormatError) as raised:
            validate_source(
                support.source(kind="git"),
            )
        self.assertEqual(raised.exception.code, "invalid_source")

    def test_tarball_identity_rejects_a_revision(self) -> None:
        with self.assertRaises(IndexFormatError) as raised:
            validate_source(
                Source(
                    kind="tarball",
                    url="https://pkg.example/demo.tar.zst",
                    artifact_digest="sha256:" + "c" * 64,
                    signature_key_id="ed25519:demo",
                    revision="a" * 40,
                )
            )
        self.assertEqual(raised.exception.code, "invalid_source")

    def test_source_urls_fail_closed(self) -> None:
        base = support.source()
        for url in (
            "http://pkg.example/demo.tar.zst",
            "https://user:secret@pkg.example/demo.tar.zst",
            "https://pkg.example/demo.tar.zst?token=short-lived",
            "https://pkg.example/demo.tar.zst#fragment",
            "https://pkg.example\\@evil/demo.tar.zst",
            "https://pkg.example/%0a/demo.tar.zst",
            "https://pkg.example/%zz/demo.tar.zst",
            "https://pkg.example/demo.tar.zst?",
            "https://pkg.example/demo.tar.zst#",
        ):
            with self.subTest(url=url):
                with self.assertRaises(IndexFormatError) as raised:
                    validate_source(
                        Source(
                            kind=base.kind,
                            url=url,
                            artifact_digest=base.artifact_digest,
                            signature_key_id=base.signature_key_id,
                        )
                    )
                self.assertEqual(raised.exception.code, "invalid_source")

    def test_digest_normalization_requires_sha256(self) -> None:
        source = support.source()
        normalized = validate_source(
            Source(
                kind=source.kind,
                url=source.url,
                artifact_digest=("AB" * 32),
                signature_key_id=source.signature_key_id,
            )
        )
        self.assertEqual(normalized.artifact_digest, "sha256:" + "ab" * 32)
        with self.assertRaises(IndexFormatError) as raised:
            validate_source(
                Source(
                    kind=source.kind,
                    url=source.url,
                    artifact_digest="sha512:" + "a" * 64,
                    signature_key_id=source.signature_key_id,
                )
            )
        self.assertEqual(raised.exception.code, "invalid_digest")


class YankedTests(unittest.TestCase):
    def test_yanked_reason_is_preserved(self) -> None:
        record = support.package(
            name="legacy_net",
            version="0.9.0",
            yanked=True,
            yanked_reason="superseded by net_core 1.0.0",
        )
        parsed = parse_snapshot(serialize_snapshot(support.snapshot(record)))
        self.assertTrue(parsed.packages[0].yanked)
        self.assertEqual(
            parsed.packages[0].yanked_reason,
            "superseded by net_core 1.0.0",
        )

    def test_yanked_requires_a_nonempty_reason(self) -> None:
        for reason in (None, "", " "):
            with self.subTest(reason=reason):
                with self.assertRaises(IndexFormatError) as raised:
                    validate_yanked(True, reason)
                self.assertEqual(
                    raised.exception.code,
                    "invalid_yank_metadata",
                )

    def test_unyanked_forbids_a_reason(self) -> None:
        with self.assertRaises(IndexFormatError) as raised:
            validate_yanked(False, "not yanked")
        self.assertEqual(raised.exception.code, "invalid_yank_metadata")

    def test_yanked_package_keeps_dependencies_and_source(self) -> None:
        record = support.package(
            name="legacy_net",
            version="0.9.0",
            dependencies=Dependencies(
                normal=(Dependency("bytes_core", "^0.9.0"),),
            ),
            yanked=True,
            yanked_reason="CVE-2026-0001",
        )
        parsed = parse_snapshot(serialize_snapshot(support.snapshot(record)))
        self.assertEqual(parsed.packages[0].dependencies.normal[0].name, "bytes_core")
        self.assertEqual(parsed.packages[0].source.signature_key_id, "ed25519:demo")

    def test_yanked_reason_rejects_non_scalar_unicode(self) -> None:
        reason = "bad\ud800reason"
        with self.assertRaises(IndexFormatError) as raised:
            validate_yanked(True, reason)
        self.assertEqual(raised.exception.code, "invalid_unicode")
        self.assertEqual(raised.exception.path, "yanked_reason")

        record = support.package(yanked=True, yanked_reason=reason)
        with self.assertRaises(IndexFormatError):
            serialize_snapshot(support.snapshot(record))


if __name__ == "__main__":
    unittest.main()
