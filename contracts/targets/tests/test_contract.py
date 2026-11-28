from __future__ import annotations

import copy
import importlib.util
import struct
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("targets_verify", ROOT / "verify.py")
assert SPEC is not None and SPEC.loader is not None
verify = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = verify
SPEC.loader.exec_module(verify)


class ContractTests(unittest.TestCase):
    def test_contract_is_complete_and_consistent(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        self.assertEqual(set(contract.descriptors), set(verify.REQUIRED_TARGETS))
        self.assertEqual(len(contract.matrix["rows"]), 16)

    def test_fingerprint_matches_repository_oracle(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        for target, descriptor in contract.descriptors.items():
            expected = verify.EXPECTED_TARGETS[target]
            actual = verify.target_fingerprint(
                descriptor["llvm_triple"],
                descriptor["platform"]["os"],
                descriptor["arch"]["name"],
                descriptor["abi"]["target_abi"],
                descriptor["arch"]["pointer_width_bits"],
                descriptor["arch"]["endianness"],
                descriptor["abi"]["keel_abi_version"],
                descriptor["abi"]["kir_version"],
            )
            self.assertEqual(f"0x{actual:016x}", expected["fingerprint"], target)

    def test_schema_rejects_missing_runtime_identity(self) -> None:
        schema = verify.load_json(ROOT / "schema" / "target-descriptor.schema.json")
        descriptor = verify.load_json(
            ROOT / "targets" / "x86_64-unknown-linux-musl.json"
        )
        broken = copy.deepcopy(descriptor)
        del broken["runtime"]
        errors = verify.SchemaValidator(schema).errors(broken)
        self.assertTrue(any("runtime" in error for error in errors), errors)

    def test_descriptor_rejects_host_sdk_for_musl(self) -> None:
        schema = verify.load_json(ROOT / "schema" / "target-descriptor.schema.json")
        expected = verify.load_json(ROOT / "fixtures" / "reference.expected.json")
        descriptor = verify.load_json(
            ROOT / "targets" / "x86_64-unknown-linux-musl.json"
        )
        broken = copy.deepcopy(descriptor)
        broken["sdk"]["host_sdk_forbidden"] = False
        findings = verify.Findings()
        verify.check_descriptor(findings, ROOT, broken, expected, schema)
        self.assertTrue(
            any("host SDK policy" in error for error in findings.errors),
            findings.errors,
        )

    def test_relocation_rejects_digest_drift(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        descriptor = contract.descriptors["x86_64-unknown-linux-musl"]
        lock_schema = verify.load_json(ROOT / "schema" / "sdk-lock.schema.json")
        with tempfile.TemporaryDirectory() as name:
            bundle = verify.make_fixture_sdk(Path(name), descriptor)
            verify.discover_sdk(descriptor, lock_schema, flag_root=bundle)
            asset = sorted(path for path in bundle.rglob("*") if path.is_file())[0]
            asset.write_bytes(asset.read_bytes() + b"drift")
            with self.assertRaises(verify.SdkError):
                verify.discover_sdk(descriptor, lock_schema, flag_root=bundle)

    def test_relocation_rejects_symlink_escape(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        descriptor = contract.descriptors["aarch64-unknown-linux-musl"]
        lock_schema = verify.load_json(ROOT / "schema" / "sdk-lock.schema.json")
        with tempfile.TemporaryDirectory() as name:
            base = Path(name)
            bundle = verify.make_fixture_sdk(base / "bundle", descriptor)
            outside = base / "outside.bin"
            outside.write_bytes(b"outside")
            target = bundle / descriptor["sdk"]["assets"][0]["path"]
            target.unlink()
            try:
                target.symlink_to(outside)
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"symlinks unavailable: {error}")
            with self.assertRaises(verify.SdkError):
                verify.discover_sdk(descriptor, lock_schema, flag_root=bundle)

    def test_relocation_rejects_missing_required_role(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        descriptor = contract.descriptors["x86_64-unknown-linux-musl"]
        lock_schema = verify.load_json(ROOT / "schema" / "sdk-lock.schema.json")
        with tempfile.TemporaryDirectory() as name:
            bundle = verify.make_fixture_sdk(Path(name), descriptor)
            (bundle / "lib" / "libc.a").unlink()
            with self.assertRaises(verify.SdkError):
                verify.discover_sdk(descriptor, lock_schema, flag_root=bundle)

    def test_relocation_rejects_host_sdk_fallback(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        descriptor = contract.descriptors["x86_64-unknown-linux-musl"]
        lock_schema = verify.load_json(ROOT / "schema" / "sdk-lock.schema.json")
        with self.assertRaises(verify.SdkError) as raised:
            verify.discover_sdk(
                descriptor,
                lock_schema,
                environment={"SYSROOT": "/not/a/target/sdk"},
            )
        self.assertIn("host SDK fallback is forbidden", str(raised.exception))

    def test_invalid_explicit_root_does_not_fall_back(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        descriptor = contract.descriptors["x86_64-unknown-linux-musl"]
        lock_schema = verify.load_json(ROOT / "schema" / "sdk-lock.schema.json")
        with tempfile.TemporaryDirectory() as name:
            base = Path(name)
            prefix = base / "prefix"
            (prefix / "bin").mkdir(parents=True)
            valid = verify.make_fixture_sdk(
                prefix / "lib" / "keel" / "sdk",
                descriptor,
            )
            broken = verify.make_fixture_sdk(base / "broken", descriptor)
            (broken / "lib" / "libc.a").write_bytes(b"corrupt")
            with self.assertRaises(verify.SdkError) as raised:
                verify.discover_sdk(
                    descriptor,
                    lock_schema,
                    flag_root=broken,
                    compiler_prefix=prefix / "bin",
                )
            self.assertIn("selected flag SDK root failed verification", str(raised.exception))
            self.assertTrue(valid.is_dir())

    def test_matrix_rejects_native_execution_for_cross_musl(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        matrix = copy.deepcopy(contract.matrix)
        row = next(
            row
            for row in matrix["rows"]
            if row["target"] == "x86_64-unknown-linux-musl"
        )
        row["execute"] = "native"
        row["build"] = "native"
        matrix_schema = verify.load_json(
            ROOT / "schema" / "host-target-matrix.schema.json"
        )
        broken = verify.Findings()
        verify.check_matrix(broken, matrix, contract.descriptors, matrix_schema)
        self.assertTrue(broken.errors)

    def test_expected_fixture_has_one_entry_per_target(self) -> None:
        findings, contract = verify.verify_contract(ROOT)
        self.assertEqual(findings.errors, [])
        self.assertEqual(
            set(contract.expected["targets"]),
            set(verify.REQUIRED_TARGETS),
        )
        wasm = contract.expected["targets"]["wasm32-wasip2"]["execution"]
        self.assertEqual(wasm["kind"], "wasm-export")
        self.assertEqual(wasm["export"], "keel_fn_main")
        self.assertEqual(wasm["return"], 0)

    def test_elf_static_gate_inspection(self) -> None:
        header = bytearray(64 + 56)
        header[:4] = b"\x7fELF"
        header[4] = 2
        header[5] = 1
        struct.pack_into("<H", header, 16, 2)
        struct.pack_into("<H", header, 18, 62)
        struct.pack_into("<Q", header, 32, 64)
        struct.pack_into("<H", header, 52, 64)
        struct.pack_into("<H", header, 54, 56)
        struct.pack_into("<H", header, 56, 1)
        struct.pack_into("<I", header, 64, 1)
        struct.pack_into("<Q", header, 64 + 8, 0)
        struct.pack_into("<Q", header, 64 + 16, 0)
        struct.pack_into("<Q", header, 64 + 32, len(header))
        info = verify.parse_elf_artifact(bytes(header))
        self.assertEqual(info["machine"], "EM_X86_64")
        self.assertEqual(info["elf_type"], "ET_EXEC")
        self.assertTrue(info["static"])
        self.assertEqual(info["needed"], [])

    def test_wasm_export_gate_inspection(self) -> None:
        def uleb(value: int) -> bytes:
            result = bytearray()
            while True:
                item = value & 0x7F
                value >>= 7
                result.append(item | (0x80 if value else 0))
                if not value:
                    return bytes(result)

        name = b"keel_fn_main"
        export = uleb(1) + uleb(len(name)) + name + b"\0" + uleb(0)
        data = b"\0asm" + struct.pack("<I", 1) + b"\x07" + uleb(len(export)) + export
        info = verify.parse_wasm_artifact(data)
        self.assertEqual(info["version"], 1)
        self.assertEqual(info["imports"], 0)
        self.assertEqual(info["exports"], ["keel_fn_main"])


if __name__ == "__main__":
    unittest.main()
