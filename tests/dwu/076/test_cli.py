"""End-to-end CLI tests for lock, verify, replay, and trust."""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import support
from tools.registry.index_format import serialize_snapshot
from tools.registry.lock_trust import (
    ContentAddressedCache,
    Lockfile,
    parse_lockfile,
    serialize_lockfile,
    serialize_trust_store,
)


class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory(prefix="kovar-dwu076-cli-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.snapshot = support.release_snapshot()
        self.golden_lock = support.signed_release_lock()
        self.index_path = self.root / "index.json"
        self.index_path.write_text(
            serialize_snapshot(self.snapshot),
            encoding="utf-8",
        )
        self.lock_path = self.root / "kovar.lock"
        self.lock_path.write_bytes(
            serialize_lockfile(self.golden_lock).encode("utf-8")
        )
        self.trust_path = self.root / "trust.json"
        self.trust_path.write_text(
            serialize_trust_store(support.trust_store()),
            encoding="utf-8",
        )
        self.key_path = self.root / "release.seed"
        self.key_path.write_text(support.SEED.hex() + "\n", encoding="utf-8")
        self.cache_root = self.root / "cache"
        self.cache = ContentAddressedCache(self.cache_root)
        support.populate_cache(
            self.cache,
            support.selected_artifacts(self.snapshot, self.golden_lock),
        )

    def run_cli(
        self,
        *arguments: str,
        stdin: bytes | None = None,
        seed: str = "1",
    ) -> subprocess.CompletedProcess[bytes]:
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(support.REPO_ROOT)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["PYTHONHASHSEED"] = seed
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "tools.registry.lock_trust",
                *arguments,
            ],
            cwd=support.REPO_ROOT,
            env=environment,
            input=stdin,
            capture_output=True,
            check=False,
        )

    def test_lock_writes_canonical_lockfile(self) -> None:
        output = self.root / "generated.lock"
        completed = self.run_cli(
            "lock",
            str(self.index_path),
            "--require",
            "http_client=^1.4",
            "--signing-key",
            str(self.key_path),
            "--key-id",
            support.KEY_ID,
            "-o",
            str(output),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertEqual(completed.stdout, b"")
        self.assertEqual(output.read_bytes(), self.lock_path.read_bytes())
        parse_lockfile(output.read_bytes(), require_canonical=True)

    def test_lock_output_is_hash_seed_independent(self) -> None:
        outputs = []
        for seed in ("1", "98765"):
            output = self.root / f"generated-{seed}.lock"
            completed = self.run_cli(
                "lock",
                "-",
                "--require",
                "http_client=^1.4",
                "--signing-key",
                str(self.key_path),
                "--key-id",
                support.KEY_ID,
                "-o",
                str(output),
                stdin=self.index_path.read_bytes(),
                seed=seed,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr.decode())
            outputs.append(output.read_bytes())
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0], self.lock_path.read_bytes())

    def test_lock_accepts_a_json_signing_key(self) -> None:
        key_path = self.root / "release-key.json"
        key_path.write_text(
            json.dumps(
                {
                    "algorithm": "ed25519",
                    "key_id": support.KEY_ID,
                    "private_key": support.SEED.hex(),
                }
            ),
            encoding="utf-8",
        )
        output = self.root / "json-key.lock"
        completed = self.run_cli(
            "lock",
            str(self.index_path),
            "--require",
            "http_client=^1.4",
            "--signing-key",
            str(key_path),
            "-o",
            str(output),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertEqual(output.read_bytes(), self.lock_path.read_bytes())

    def test_lock_accepts_a_signature_manifest(self) -> None:
        manifest = {
            f"{package.name}@{package.version}": package.signature.to_mapping()
            for package in self.golden_lock.packages
        }
        manifest_path = self.root / "signatures.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        output = self.root / "manifest.lock"
        completed = self.run_cli(
            "lock",
            str(self.index_path),
            "--require",
            "http_client=^1.4",
            "--signatures",
            str(manifest_path),
            "-o",
            str(output),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertEqual(output.read_bytes(), self.lock_path.read_bytes())

    def test_lock_without_signing_identity_exits_nonzero(self) -> None:
        output = self.root / "unsigned.lock"
        completed = self.run_cli(
            "lock",
            str(self.index_path),
            "--require",
            "http_client=^1.4",
            "-o",
            str(output),
        )
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"missing_signing_key", completed.stderr)
        self.assertFalse(output.exists())

    def test_lock_rejects_allow_cycles_flag(self) -> None:
        output = self.root / "cycles.lock"
        completed = self.run_cli(
            "lock",
            str(self.index_path),
            "--require",
            "http_client=^1.4",
            "--signing-key",
            str(self.key_path),
            "--key-id",
            support.KEY_ID,
            "--allow-cycles",
            "-o",
            str(output),
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn(b"unrecognized arguments: --allow-cycles", completed.stderr)
        self.assertFalse(output.exists())

    def test_verify_reports_json_and_checks_index_and_cache(self) -> None:
        completed = self.run_cli(
            "verify",
            str(self.lock_path),
            "--trust",
            str(self.trust_path),
            "--index",
            str(self.index_path),
            "--expected-lock-digest",
            self.golden_lock.digest,
            "--cache",
            str(self.cache_root),
            "--at",
            support.NOW,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        report = json.loads(completed.stdout)
        self.assertTrue(report["ok"])
        self.assertTrue(report["index_verified"])
        self.assertEqual(report["cache"]["entries"], 2)
        self.assertEqual(report["key_ids"], [support.KEY_ID])
        self.assertEqual(completed.stderr, b"")

    def test_verify_rejects_rewritten_index_digest_with_valid_package_signatures(self) -> None:
        replacement = replace(self.snapshot, epoch=self.snapshot.epoch + 1)
        rewritten = replace(self.golden_lock, index_digest=replacement.digest)
        self.index_path.write_text(serialize_snapshot(replacement), encoding="utf-8")
        self.lock_path.write_text(serialize_lockfile(rewritten), encoding="utf-8")
        options = ("verify", str(self.lock_path), "--trust", str(self.trust_path))
        packages_only = self.run_cli(*options)
        self.assertEqual(packages_only.returncode, 0, packages_only.stderr.decode())
        self.assertNotIn("index_verified", json.loads(packages_only.stdout))

        options += ("--index", str(self.index_path))
        unpinned = self.run_cli(*options)
        self.assertEqual(unpinned.returncode, 1)
        self.assertEqual(unpinned.stdout, b"")
        self.assertIn(b"missing_expected_lock_digest", unpinned.stderr)

        pinned = self.run_cli(*options, "--expected-lock-digest", self.golden_lock.digest)
        self.assertEqual(pinned.returncode, 1)
        self.assertEqual(pinned.stdout, b"")
        self.assertIn(b"lock_digest_mismatch", pinned.stderr)

    def test_verify_index_requires_a_recorded_index_digest_even_with_a_pin(self) -> None:
        without_index = replace(self.golden_lock, index_digest=None)
        self.lock_path.write_text(serialize_lockfile(without_index), encoding="utf-8")
        completed = self.run_cli(
            "verify",
            str(self.lock_path),
            "--trust",
            str(self.trust_path),
            "--index",
            str(self.index_path),
            "--expected-lock-digest",
            without_index.digest,
        )
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"missing_index_digest", completed.stderr)

    def test_verify_corrupt_cache_exits_nonzero_without_stdout(self) -> None:
        package = self.golden_lock.package("http_client")
        self.cache.object_path(package.artifact_digest).write_bytes(b"tampered")
        completed = self.run_cli(
            "verify",
            str(self.lock_path),
            "--trust",
            str(self.trust_path),
            "--cache",
            str(self.cache_root),
        )
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"cache_corrupt", completed.stderr)

    def test_verify_unknown_key_exits_nonzero(self) -> None:
        other_trust = self.root / "other-trust.json"
        other_trust.write_text(
            serialize_trust_store(
                support.trust_store(support.OTHER_SIGNER.trusted_key())
            ),
            encoding="utf-8",
        )
        completed = self.run_cli(
            "verify",
            str(self.lock_path),
            "--trust",
            str(other_trust),
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn(b"unknown_key", completed.stderr)

    def test_verify_and_replay_reject_a_digest_valid_empty_lock(self) -> None:
        lockfile = Lockfile(packages=())
        self.lock_path.write_text(
            serialize_lockfile(lockfile, require_signatures=False), encoding="utf-8"
        )
        commands = (("verify", ()), ("replay", ("--cache", str(self.cache_root))))
        for command, options in commands:
            with self.subTest(command=command):
                completed = self.run_cli(
                    command, str(self.lock_path), "--trust", str(self.trust_path), *options
                )
                self.assertEqual(completed.returncode, 1)
                self.assertEqual(completed.stdout, b"")
                self.assertIn(b"missing_signature", completed.stderr)

    def test_replay_materializes_artifacts_offline(self) -> None:
        output_dir = self.root / "vendor"
        completed = self.run_cli(
            "replay",
            str(self.lock_path),
            "--trust",
            str(self.trust_path),
            "--cache",
            str(self.cache_root),
            "--index",
            str(self.index_path),
            "--output-dir",
            str(output_dir),
            "--at",
            support.NOW,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        report = json.loads(completed.stdout)
        self.assertEqual(report["packages"], 2)
        for artifact in report["artifacts"]:
            path = Path(artifact["output_path"])
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_size, artifact["size"])

    def test_replay_missing_artifact_exits_nonzero(self) -> None:
        empty_cache = self.root / "empty-cache"
        completed = self.run_cli(
            "replay",
            str(self.lock_path),
            "--trust",
            str(self.trust_path),
            "--cache",
            str(empty_cache),
        )
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"cache_missing", completed.stderr)

    def test_trust_reports_key_status(self) -> None:
        completed = self.run_cli(
            "trust",
            str(self.trust_path),
            "--key",
            support.KEY_ID,
            "--at",
            support.NOW,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        report = json.loads(completed.stdout)
        self.assertEqual(report["keys"][0]["key_id"], support.KEY_ID)
        self.assertEqual(report["keys"][0]["effective_status"], "active")

    def test_trust_rejects_expiration_outside_the_supported_utc_range(self) -> None:
        trust = json.loads(self.trust_path.read_text(encoding="utf-8"))
        for timestamp in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
            with self.subTest(timestamp=timestamp):
                trust["keys"][0]["expires_at"] = timestamp
                self.trust_path.write_text(json.dumps(trust), encoding="utf-8")
                completed = self.run_cli("trust", str(self.trust_path))
                self.assertEqual(completed.returncode, 1)
                self.assertEqual(completed.stdout, b"")
                self.assertIn(b"invalid_timestamp", completed.stderr)
                self.assertIn(b"expires_at", completed.stderr)
                self.assertNotIn(b"Traceback", completed.stderr)

    def test_trust_require_active_rejects_revoked_key(self) -> None:
        revoked = self.root / "revoked.json"
        revoked.write_text(
            serialize_trust_store(support.revoked_store()),
            encoding="utf-8",
        )
        completed = self.run_cli(
            "trust",
            str(revoked),
            "--require-active",
            support.KEY_ID,
        )
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(completed.stdout, b"")
        self.assertIn(b"revoked_key", completed.stderr)

    def test_text_output_is_supported(self) -> None:
        completed = self.run_cli(
            "verify",
            str(self.lock_path),
            "--trust",
            str(self.trust_path),
            "--format",
            "text",
            "--at",
            support.NOW,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode())
        self.assertIn(b"verified lockfile", completed.stdout)
        self.assertIn(b"packages=2", completed.stdout)

    def test_invalid_lock_exits_nonzero_without_partial_output(self) -> None:
        broken = self.root / "broken.lock"
        broken.write_bytes(b'{"format":"kovar.registry.lock/v1"}')
        output = self.root / "report.json"
        completed = self.run_cli(
            "verify",
            str(broken),
            "--trust",
            str(self.trust_path),
            "-o",
            str(output),
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn(b"missing_digest", completed.stderr)
        self.assertFalse(output.exists())

    def test_usage_error_uses_argparse_exit_code(self) -> None:
        completed = self.run_cli("verify")
        self.assertEqual(completed.returncode, 2)


if __name__ == "__main__":
    unittest.main()
