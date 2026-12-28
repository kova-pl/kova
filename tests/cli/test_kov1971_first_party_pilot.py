"""End-to-end verification for KOV-1971 ([P1 · 140] First-party consumer & bounded defaults pilot).

Cross-checks the `x.otel` first-party pilot across:
- `contracts/x_otel_pilot_manifest.json`
- `contracts/std_api_manifest.json` & `contracts/std_core_manifest.json`
- `contracts/targets/host-target-matrix.json`
- `kova query --json` traceable `api_contract` output (KOV-1968 protocol)
- SDK offline capability slice (`scripts/generate_std_capability_index.py` -> `std/x.otel.txt`)
- Local documentation (`x/otel/README.md`)
- Offline runnable example (`examples/x_otel_pilot/main.kova`)
- Live over-limit rejection and explicit relaxation tests (`tests/x_otel/x_otel_pilot_bounds_test.kova`)
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN = ROOT / "build" / ("kova.exe" if os.name == "nt" else "kova")
BIN = Path(os.environ.get("KOVA_BIN", DEFAULT_BIN)).absolute()
PILOT_MANIFEST = json.loads((ROOT / "contracts/x_otel_pilot_manifest.json").read_text(encoding="utf-8"))
STD_API_MANIFEST = json.loads((ROOT / "contracts/std_api_manifest.json").read_text(encoding="utf-8"))
STD_CORE_MANIFEST = json.loads((ROOT / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
TARGET_MATRIX = json.loads((ROOT / "contracts/targets/host-target-matrix.json").read_text(encoding="utf-8"))
VALID_PROVENANCE = {"static_fact", "declared", "measured", "unknown"}


class FirstPartyPilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not BIN.is_file():
            raise FileNotFoundError(f"KOVA_BIN does not exist: {BIN}")

    def compiler_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KEEL_STD_DIR"] = str(ROOT / "std")
        env["KEEL_INSTALLED_ROOT"] = str(ROOT)
        env["KEEL_FRONTEND_CACHE"] = "0"
        return env

    def query_json(self, *args: str) -> dict:
        res = subprocess.run(
            [str(BIN), "query", *args, "--json"],
            cwd=str(ROOT),
            env=self.compiler_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return json.loads(res.stdout)

    def test_manifest_reuses_std_manifests_target_matrix_and_source_constants(self) -> None:
        self.assertEqual(PILOT_MANIFEST["schema_version"], 1)
        self.assertEqual(PILOT_MANIFEST["pilot_package"], "x.otel")
        self.assertEqual(PILOT_MANIFEST["tier"], "MOVE_TO_X")
        self.assertFalse(PILOT_MANIFEST["version_policy"]["ecosystem_bump"])
        self.assertTrue(PILOT_MANIFEST["version_policy"]["pilot_only"])

        # Reuse contracts/std_core_manifest.json
        self.assertEqual(STD_CORE_MANIFEST["packages"]["x.otel"]["tier"], "MOVE_TO_X")
        self.assertEqual(STD_CORE_MANIFEST["packages"]["x.otel"]["allow_internal_opaque"], [])
        self.assertEqual(STD_CORE_MANIFEST["query_files"].get("x/otel/otlp.kova"), "x.otel")

        # Reuse contracts/std_api_manifest.json primaries (no hidden .create aliases)
        primaries = {row["primary"] for row in STD_API_MANIFEST["entries"]}
        aliases = {
            alias
            for row in STD_API_MANIFEST["entries"]
            for alias in row.get("aliases", {})
        }
        for sym in PILOT_MANIFEST["std_entrypoints_consumed"]:
            self.assertIn(sym, primaries)
            self.assertNotIn(sym, aliases)

        # Every consumed std entrypoint listed in the manifest must have a
        # concrete call site in the pilot implementation, not just an import.
        otlp_src = (ROOT / "x/otel/otlp.kova").read_text(encoding="utf-8")
        call_sites = {
            "std.text.byte_len": "byte_len(",
            "std.collections.Vec.iter_get": ".iter_get(",
        }
        for sym in PILOT_MANIFEST["std_entrypoints_consumed"]:
            self.assertIn(sym, call_sites, f"missing call-site expectation for {sym}")
            self.assertIn(call_sites[sym], otlp_src, f"call site for {sym} missing from x/otel/otlp.kova")

        # Reuse contracts/targets/host-target-matrix.json platforms
        matrix_targets = {row["target"] for row in TARGET_MATRIX["rows"]}
        for target in PILOT_MANIFEST["applicable_platforms"]["native_targets"]:
            self.assertIn(target, matrix_targets)
        self.assertIn("wasm32-wasip2", matrix_targets)
        wasm_info = PILOT_MANIFEST["applicable_platforms"]["wasm32-wasip2"]
        self.assertEqual(wasm_info["live_http_export"], "unsupported")
        self.assertEqual(wasm_info["pure_encoding"], "unknown")

        # Cross-check exact constant values in x/otel/otlp.kova
        for cap_name, cap in PILOT_MANIFEST["bounded_defaults"].items():
            const_short = cap["constant"].split(".")[-1]
            m = re.search(rf"pub const {re.escape(const_short)}\s*:\s*i64\s*=\s*(\d+)", otlp_src)
            self.assertIsNotNone(m, f"missing constant {const_short} for {cap_name}")
            self.assertEqual(int(m.group(1)), cap["default"], cap_name)

        # Unknown / unsupported capabilities must never pretend to be supported
        unsup = PILOT_MANIFEST["unsupported_or_unknown_capabilities"]
        self.assertEqual(unsup["grpc_protobuf_transport"]["status"], "unsupported")
        self.assertEqual(unsup["persistent_disk_spool"]["status"], "unsupported")
        self.assertEqual(unsup["wasm32_wasip2_live_http_export"]["status"], "unsupported")
        self.assertEqual(unsup["tail_sampling"]["status"], "unknown")
        self.assertEqual(unsup["tail_sampling"]["evidence_source"], "unknown")
        self.assertEqual(unsup["p99_network_latency_ms"]["evidence_source"], "unknown")

    def test_kova_query_emits_traceable_pilot_contract(self) -> None:
        for sym in PILOT_MANIFEST["cross_check"]["query_symbols"]:
            with self.subTest(symbol=sym):
                payload = self.query_json(sym)
                self.assertTrue(payload["results"], payload)
                row = payload["results"][0]
                self.assertEqual(row["symbol"], sym)
                self.assertEqual(row["scope"], "x")
                contract = row["api_contract"]
                self.assertEqual(contract["schema_version"], 1)
                self.assertEqual(contract["primary"], "x.otel.OtlpBatchExporter.with_bounds")
                self.assertIn("contracts/x_otel_pilot_manifest.json", contract["source"])
                self.assertEqual(contract["evidence_sources"]["measured"], [])
                for src in contract["evidence_sources"]:
                    self.assertIn(src, VALID_PROVENANCE)

                ext = contract["extensions"]
                self.assertEqual(ext["reuses_std_manifest"], "contracts/std_api_manifest.json")
                self.assertEqual(ext["time_complexity"], {"value": None, "evidence_source": "unknown"})

                platforms = ext["applicable_platforms"]
                self.assertEqual(platforms["native_targets"], PILOT_MANIFEST["applicable_platforms"]["native_targets"])
                self.assertEqual(platforms["wasm32-wasip2_live_http"], "unsupported")
                self.assertEqual(platforms["wasm32-wasip2_pure_encode"], "unknown")

                bounds = ext["bounded_defaults"]
                for key in ("response_body", "queue", "concurrency", "retries", "total_timeout"):
                    expected = PILOT_MANIFEST["bounded_defaults"][key]
                    self.assertEqual(bounds[key]["default"], expected["default"], key)
                    self.assertEqual(bounds[key]["unit"], expected["unit"], key)
                    self.assertEqual(bounds[key]["over_limit_error"], expected["over_limit_error"], key)
                    self.assertEqual(bounds[key]["relaxation"], expected["relaxation"], key)
                    self.assertEqual(bounds[key]["evidence_source"], "declared", key)

                unsup = ext["unsupported_capabilities"]
                self.assertEqual(unsup["grpc_protobuf_transport"], {"value": "unsupported", "evidence_source": "declared"})
                self.assertEqual(unsup["persistent_disk_spool"], {"value": "unsupported", "evidence_source": "declared"})
                self.assertEqual(unsup["wasm32_wasip2_live_http_export"], {"value": "unsupported", "evidence_source": "declared"})
                self.assertEqual(unsup["tail_sampling"], {"value": None, "evidence_source": "unknown"})

        # Intent lookup resolves to the pilot primary entrypoint.
        intent_payload = self.query_json("--intent", PILOT_MANIFEST["cross_check"]["query_intent"])
        self.assertTrue(intent_payload["results"], intent_payload)
        self.assertEqual(
            intent_payload["results"][0]["api_contract"]["primary"],
            "x.otel.OtlpBatchExporter.with_bounds",
        )

    def test_sdk_slice_docs_and_offline_example_crosscheck(self) -> None:
        # 1. SDK offline capability slice (`kova std x.otel --compact`) serves the pilot declarations offline.
        compact = subprocess.run(
            [str(BIN), "std", "x.otel", "--compact"],
            cwd=str(ROOT),
            env=dict(self.compiler_env(), KOVA_STD_DIR=str(ROOT / "missing-std")),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if compact.returncode == 0:
            slice_text = compact.stdout
        else:
            with tempfile.TemporaryDirectory() as td:
                out_dir = Path(td) / "index"
                gen = subprocess.run(
                    [sys.executable, "-B", str(ROOT / "scripts/generate_std_capability_index.py"),
                     "--root", str(ROOT), "--out", str(out_dir)],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                self.assertEqual(gen.returncode, 0, gen.stdout + gen.stderr)
                slice_path = out_dir / PILOT_MANIFEST["cross_check"]["sdk_index_slice"]
                self.assertTrue(slice_path.is_file(), f"missing SDK slice: {slice_path}")
                slice_text = slice_path.read_text(encoding="utf-8")
        for token in (
            "pub const OTLP_DEFAULT_MAX_RESPONSE_BYTES: i64",
            "pub const OTLP_DEFAULT_MAX_QUEUE_SPANS: i64",
            "pub const OTLP_DEFAULT_MAX_CONCURRENT_EXPORTS: i64",
            "pub const OTLP_DEFAULT_MAX_RETRIES: i64",
            "pub const OTLP_DEFAULT_TOTAL_TIMEOUT_MS: i64",
            "pub enum OtlpExportErr",
            "pub struct OtlpBatchExporter",
            "pub struct OtlpExportBounds",
        ):
            self.assertIn(token, slice_text)

        # Verify relaxation methods are indexed in the offline query index too.
        for method_sym in (
            "x.otel.OtlpBatchExporter.with_bounds",
            "x.otel.OtlpExportBounds.with_max_response_bytes",
            "x.otel.OtlpExportBounds.with_max_queue_spans",
            "x.otel.OtlpExportBounds.with_max_concurrent_exports",
            "x.otel.OtlpExportBounds.with_max_retries",
            "x.otel.OtlpExportBounds.with_total_timeout_ms",
        ):
            q = self.query_json(method_sym)
            self.assertTrue(q["results"], f"missing indexed method: {method_sym}")
            self.assertEqual(q["results"][0]["symbol"], method_sym)

        # 2. Local docs cross-check matches manifest values, errors, relaxations, platforms, and unsupported items.
        doc_text = (ROOT / PILOT_MANIFEST["cross_check"]["local_doc"]).read_text(encoding="utf-8")
        for cap in PILOT_MANIFEST["bounded_defaults"].values():
            self.assertIn(str(cap["default"]), doc_text)
            self.assertIn(cap["over_limit_error"].split(".", 2)[-1], doc_text)
            self.assertIn(cap["relaxation"].split(".", 2)[-1], doc_text)
        for target in PILOT_MANIFEST["applicable_platforms"]["native_targets"]:
            self.assertIn(target, doc_text)
        for unsup_token in ("wasm32-wasip2", "grpc_protobuf_transport", "persistent_disk_spool", "tail_sampling"):
            self.assertIn(unsup_token, doc_text)

        # 3. Offline example compiles and runs cleanly using only public imports.
        example_path = ROOT / PILOT_MANIFEST["cross_check"]["offline_example"]
        example_src = example_path.read_text(encoding="utf-8")
        self.assertNotIn("import rt.", example_src)
        self.assertNotIn("import std.internal", example_src)
        with tempfile.TemporaryDirectory() as td:
            binary = Path(td) / ("x_otel_pilot" + (".exe" if os.name == "nt" else ""))
            build = subprocess.run(
                [str(BIN), "build", str(example_path), "--opt=0", "-o", str(binary)],
                cwd=str(ROOT),
                env=self.compiler_env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
            run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("x.otel pilot offline example PASS", run.stdout)

    def test_runnable_over_limit_rejection_and_relaxation_suite(self) -> None:
        test_path = ROOT / PILOT_MANIFEST["cross_check"]["bounds_test"]
        res = subprocess.run(
            [str(BIN), "test", str(test_path), "--opt=0"],
            cwd=str(ROOT),
            env=self.compiler_env(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        for test_name in (
            "[PASS] test_invalid_bounds_rejected",
            "[PASS] test_queue_cap_rejection_and_relaxation",
            "[PASS] test_concurrency_cap_rejection_and_relaxation",
            "[PASS] test_response_body_cap_rejection_and_relaxation",
            "[PASS] test_retry_cap_rejection_relaxation_and_non_retryable",
        ):
            self.assertIn(test_name, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
