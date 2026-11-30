from __future__ import annotations

import copy
import importlib.util
import json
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
                descriptor["abi"].get("fingerprint_abi", descriptor["abi"]["target_abi"]),
                descriptor["arch"]["pointer_width_bits"],
                descriptor["arch"]["endianness"],
                descriptor["abi"]["keel_abi_version"],
                descriptor["abi"]["kir_version"],
            )
            self.assertEqual(f"0x{actual:016x}", expected["fingerprint"], target)

    def test_compiler_fingerprint_flag(self) -> None:
        descriptor = verify.load_json(ROOT / "targets" / "wasm32-wasip2.json")
        # The backend prints signed i64 values and references the flag by metadata ID.
        ir = (
            'target triple = "wasm32-unknown-wasip2"\n'
            '!llvm.module.flags = !{!7}\n'
            '!7 = !{i32 1, !"keel.abi.fingerprint", i64 -1261346233394115092}\n'
        )
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "reference.ll"
            for source, expected_error in (
                (ir, None),
                (ir.replace("-1261346233394115092", "0"), "ABI fingerprint"),
                (ir.replace("!{!7}", "!{!8}"), "expected one i64"),
                (ir.replace("wasip2", "wasip1"), "target triple"),
            ):
                with self.subTest(expected_error=expected_error):
                    path.write_text(source, encoding="utf-8")
                    findings = verify.Findings()
                    verify.check_llvm_ir(findings, descriptor, path)
                    if expected_error is None:
                        self.assertEqual(findings.errors, [])
                    else:
                        self.assertIn(expected_error, findings.errors[0])

    def test_version_probe_compares_semver_precedence(self) -> None:
        for target in verify.REQUIRED_TARGETS:
            descriptor = verify.load_json(ROOT / "targets" / f"{target}.json")
            for banner, passes in (
                ("keelc 0.5.0", True),
                ("keelc 0.6.0", True),
                ("keelc 0.10.0 (stage1 self-hosted)", True),
                ("keelc 1.0.0-rc.1+test (stage1 self-hosted)", True),
                ("keelc 0.5.0+build.1", True),
                ("keelc 0.5.0-rc.1", False),
                ("keelc 0.4.99 (stage1 self-hosted)", False),
                ("keelc 00.5.0", False),
                ("keelc 0.6.0-rc.01", False),
                ("other 0.6.0", False),
            ):
                with self.subTest(target=target, banner=banner):
                    findings = verify.Findings()
                    verify.check_compiler_version(findings, descriptor, banner)
                    self.assertEqual(not findings.errors, passes, findings.errors)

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

    def test_sdk_rejects_role_remapping_and_path_reuse(self) -> None:
        descriptor = verify.load_json(ROOT / "targets" / "x86_64-unknown-linux-musl.json")
        lock_schema = verify.load_json(ROOT / "schema" / "sdk-lock.schema.json")
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate), tempfile.TemporaryDirectory() as name:
                bundle = verify.make_fixture_sdk(Path(name), descriptor)
                lock_path = bundle / descriptor["sdk"]["lock_name"]
                lock = verify.load_json(lock_path)
                libc, libm = (
                    next(asset for asset in lock["assets"] if asset["role"] == role)
                    for role in ("libc-static", "libm-static")
                )
                if duplicate:
                    libm.update(libc, role="libm-static")
                else:
                    libm["path"] = "lib/libalternate.a"
                    (bundle / "lib/libm.a").rename(bundle / libm["path"])
                lock["tree_digest"] = verify.tree_digest(lock["assets"])
                lock_path.write_text(json.dumps(lock), encoding="utf-8")
                with self.assertRaisesRegex(verify.SdkError, "duplicate SDK asset path" if duplicate else "must use SDK path"):
                    verify.discover_sdk(descriptor, lock_schema, flag_root=bundle)

    def test_sdk_rejects_rehashed_assets_with_wrong_type_or_architecture(self) -> None:
        descriptor = verify.load_json(ROOT / "targets" / "aarch64-unknown-linux-musl.json")
        lock_schema = verify.load_json(ROOT / "schema" / "sdk-lock.schema.json")
        for role, expected_error in (
            ("crt-start", "ELF object architecture"),
            ("libc-static", "ELF object architecture"),
            ("headers", "expected an SDK directory"),
        ):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as name:
                bundle = verify.make_fixture_sdk(Path(name), descriptor)
                lock_path = bundle / descriptor["sdk"]["lock_name"]
                lock = verify.load_json(lock_path)
                record = next(asset for asset in lock["assets"] if asset["role"] == role)
                path = bundle / record["path"]
                if role == "headers":
                    (path / "target_probe.h").unlink()
                    path.rmdir()
                    path.write_text("not a directory", encoding="utf-8")
                elif role == "crt-start":
                    data = bytearray(path.read_bytes())
                    struct.pack_into("<H", data, 18, 62)
                    path.write_bytes(data)
                else:
                    archive = path.read_bytes()
                    member = bytearray(archive[8:])
                    struct.pack_into("<H", member, 60 + 18, 62)
                    path.write_bytes(archive + member)
                record["sha256"], record["size"] = verify._asset_fingerprint(path, bundle)
                lock["tree_digest"] = verify.tree_digest(lock["assets"])
                lock_path.write_text(json.dumps(lock), encoding="utf-8")
                with self.assertRaisesRegex(verify.SdkError, expected_error):
                    verify.discover_sdk(descriptor, lock_schema, flag_root=bundle)

    def test_sdk_rejects_directory_symlink_entries(self) -> None:
        descriptor = verify.load_json(ROOT / "targets" / "aarch64-unknown-linux-musl.json")
        lock_schema = verify.load_json(ROOT / "schema" / "sdk-lock.schema.json")
        with tempfile.TemporaryDirectory() as name:
            base = Path(name)
            bundle = verify.make_fixture_sdk(base, descriptor)
            for directory, expected_error in (
                (base / "outside", "escapes bundle root"),
                (bundle / "inside", "directory symlink is forbidden"),
            ):
                with self.subTest(directory=directory):
                    directory.mkdir()
                    (directory / "escape.h").write_text("#define ESCAPE 1\n", encoding="utf-8")
                    link = bundle / "include" / directory.name
                    try:
                        link.symlink_to(directory, target_is_directory=True)
                    except (OSError, NotImplementedError) as error:
                        self.skipTest(f"symlinks unavailable: {error}")
                    with self.assertRaisesRegex(verify.SdkError, expected_error):
                        verify.discover_sdk(descriptor, lock_schema, flag_root=bundle)
                    link.unlink()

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
        target = "wasm32-wasip2"
        descriptor = verify.load_json(ROOT / "targets" / f"{target}.json")
        header = b"\0asm\x01\0\0\0"
        export = b"\x07\x10\x01\x0ckeel_fn_main"
        function = bytes.fromhex("0105016000017f 03020100") + export + bytes.fromhex("0000 0a0601040041000b")
        global_value = bytes.fromhex("0606017f0041000b") + export + bytes.fromhex("0300")
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "reference.wasm"
            for kind, sections in ((0, function), (3, global_value)):
                with self.subTest(kind=kind):
                    data = header + sections
                    info = verify.parse_wasm_artifact(data)
                    self.assertEqual(info["version"], 1)
                    self.assertEqual(info["imports"], 0)
                    self.assertEqual(info["exports"], ["keel_fn_main"])
                    self.assertEqual(info["export_kinds"], {"keel_fn_main": kind})
                    path.write_bytes(data)
                    findings = verify.Findings()
                    verify.check_artifact(findings, target, descriptor, path)
                    if kind == 0:
                        self.assertEqual(findings.errors, [])
                    else:
                        self.assertIn("missing WASM function exports", findings.errors[0])

    def test_windows_gate_requires_a_dynamic_ucrt_import(self) -> None:
        target = "x86_64-pc-windows-msvc"
        descriptor = verify.load_json(ROOT / "targets" / f"{target}.json")
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "reference.exe"
            for dll, passes in (
                (None, False),
                (b"KERNEL32.dll", False),
                (b"UCRTBASE.DLL", True),
                (b"ucrtbased.dll", True),
                (b"api-ms-win-crt-runtime-l1-1-0.dll", True),
            ):
                with self.subTest(dll=dll):
                    pe = bytearray(0x400)
                    pe[:2] = b"MZ"
                    struct.pack_into("<I", pe, 0x3C, 0x40)
                    pe[0x40 : 0x44] = b"PE\0\0"
                    struct.pack_into("<HH", pe, 0x44, 0x8664, 1)
                    struct.pack_into("<H", pe, 0x54, 240)
                    optional = 0x58
                    struct.pack_into("<H", pe, optional, 0x20B)
                    struct.pack_into("<H", pe, optional + 68, 3)
                    struct.pack_into("<I", pe, optional + 108, 16)
                    struct.pack_into("<III", pe, optional + 240 + 12, 0x1000, 0x200, 0x200)
                    if dll is not None:
                        struct.pack_into("<II", pe, optional + 120, 0x1000, 40)
                        struct.pack_into("<I", pe, 0x200 + 12, 0x1030)
                        pe[0x230 : 0x230 + len(dll)] = dll
                    path.write_bytes(pe)
                    findings = verify.Findings()
                    verify.check_artifact(findings, target, descriptor, path)
                    self.assertEqual(not findings.errors, passes, findings.errors)


if __name__ == "__main__":
    unittest.main()
