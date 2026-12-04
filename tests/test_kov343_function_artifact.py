#!/usr/bin/env python3
"""Unit tests for KOV-343 FunctionArtifact v0.1 contract, golden fixtures, and validator."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import unittest

from research.d1_native_debug.artifact_validator import (
    validate_abi_matrix,
    validate_d1_directory,
    validate_function_artifact,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
D1_DIR = REPO_ROOT / "research" / "d1_native_debug"


class TestKov343FunctionArtifact(unittest.TestCase):
    def test_d1_directory_passes_end_to_end(self) -> None:
        errors = validate_d1_directory(D1_DIR)
        self.assertEqual(errors, [], f"Unexpected D1 validation errors: {errors}")

    def test_all_four_golden_examples_cover_required_categories(self) -> None:
        examples_dir = D1_DIR / "examples"
        files = sorted(examples_dir.glob("*.json"))
        self.assertGreaterEqual(len(files), 4)

        granularities = set()
        statuses = set()
        saw_hidden_sret = False
        saw_closure_cleanup = False
        saw_unimplemented_coro = False

        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(validate_function_artifact(data), [])
            granularities.add(data["granularity"])
            status = data["contracts"]["semantic_coverage"]["status"]
            statuses.add(status)
            if data["contracts"]["abi_signature"]["return_classification"]["kind"] == "HiddenSret":
                saw_hidden_sret = True
            if data["granularity"] == "closure_entry" and data["contracts"]["cleanup_descriptor"] is not None:
                saw_closure_cleanup = True
            if data["granularity"] == "coroutine_ramp" and status == "unimplemented":
                saw_unimplemented_coro = True

        self.assertIn("function", granularities)
        self.assertIn("closure_entry", granularities)
        self.assertIn("coroutine_ramp", granularities)
        self.assertTrue(saw_hidden_sret)
        self.assertTrue(saw_closure_cleanup)
        self.assertTrue(saw_unimplemented_coro)

    def test_worktree_path_and_process_pointer_leaks_are_rejected(self) -> None:
        sample = json.loads((D1_DIR / "examples" / "01_scalar_checked_add.json").read_text(encoding="utf-8"))

        leaked_path = copy.deepcopy(sample)
        leaked_path["payload"]["source_map"]["logical_source_id"] = "/Users/alice/worktree/keel/src/linear.kova"
        errs = validate_function_artifact(leaked_path)
        self.assertTrue(any("worktree path" in e or "logical_source_id" in e for e in errs))

        leaked_ptr = copy.deepcopy(sample)
        leaked_ptr["payload"]["debug_info"]["raw_host_ptr"] = "0x7ffd89ab1234"
        errs_ptr = validate_function_artifact(leaked_ptr)
        self.assertTrue(any("process address" in e for e in errs_ptr))

    def test_logical_identity_cannot_embed_body_revision_hash(self) -> None:
        sample = json.loads((D1_DIR / "examples" / "01_scalar_checked_add.json").read_text(encoding="utf-8"))
        polluted = copy.deepcopy(sample)
        body_prefix = polluted["identity"]["body_revision"].split(":", 1)[1][:16]
        polluted["identity"]["instance_id"] = f"inst:pkg.math::checked_linear_step#{body_prefix}"
        errs = validate_function_artifact(polluted)
        self.assertTrue(any("content hash fragment leaked" in e for e in errs))

    def test_source_signature_cannot_masquerade_as_abi_signature_or_omit_sret(self) -> None:
        sample = json.loads((D1_DIR / "examples" / "02_aggregate_ffi_sret.json").read_text(encoding="utf-8"))

        same_digest = copy.deepcopy(sample)
        same_digest["contracts"]["abi_signature"]["abi_signature_digest"] = (
            same_digest["contracts"]["abi_signature"]["source_signature_digest"]
        )
        errs_same = validate_function_artifact(same_digest)
        self.assertTrue(any("abi_signature_digest" in e for e in errs_same))

        missing_sret = copy.deepcopy(sample)
        missing_sret["contracts"]["abi_signature"]["hidden_params"] = []
        errs_sret = validate_function_artifact(missing_sret)
        self.assertTrue(any("sret_ptr" in e for e in errs_sret))

    def test_machine_basic_block_granularity_and_dishonest_unimplemented_code_are_rejected(self) -> None:
        sample = json.loads((D1_DIR / "examples" / "01_scalar_checked_add.json").read_text(encoding="utf-8"))
        bad_granularity = copy.deepcopy(sample)
        bad_granularity["granularity"] = "machine_basic_block"
        errs_gran = validate_function_artifact(bad_granularity)
        self.assertTrue(any("invalid granularity" in e for e in errs_gran))

        coro = json.loads(
            (D1_DIR / "examples" / "04_coroutine_poll_group_unsupported.json").read_text(encoding="utf-8")
        )
        dishonest = copy.deepcopy(coro)
        dishonest["payload"]["code_sections"] = [{"section_name": ".text.fake", "size_bytes": 4}]
        errs_coro = validate_function_artifact(dishonest)
        self.assertTrue(any("code_sections empty" in e for e in errs_coro))

    def test_abi_matrix_covers_six_targets_twelve_domains_and_three_axes(self) -> None:
        matrix = json.loads((D1_DIR / "abi_and_capability_matrix.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_abi_matrix(matrix), [])
        self.assertEqual(
            matrix["primary_experimental_host_target"]["triple"],
            "x86_64-unknown-linux-gnu",
        )
        self.assertEqual(len(matrix["target_profile_matrix"]), 6)
        self.assertEqual(len(matrix["semantic_producer_audit_ledger"]), 12)


if __name__ == "__main__":
    unittest.main()
