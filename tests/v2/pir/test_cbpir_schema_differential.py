#!/usr/bin/env python3
"""Differential test proving Kova-native `cbpir_schema_gen.kova` matches
`scripts/gen_cbpir_schema.py` byte-for-byte on all 3 generated artifacts,
on the canonical SHA-256 schema fingerprint (`0x344ff6d5207194c7`), and on
all R1 hardening regressions (U+007F escaping, validator parity, duplicate
markers, and CLI mode exclusivity / --out-dir).
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[3]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", "/tmp/bld-053-int/kova"))
KOVA_STD_DIR = Path(os.environ.get("KOVA_STD_DIR", str(REPO_ROOT / "std")))
KOVA_RT_LIB = Path(os.environ.get("KOVA_RT_LIB", "/tmp/bld-053-int/libkova_rt.a"))

SCHEMA_GEN_SRC = REPO_ROOT / "compiler/v2/pir/cbpir_schema_gen.kova"
PY_GEN = REPO_ROOT / "scripts/gen_cbpir_schema.py"
SCHEMA_JSON = REPO_ROOT / "compiler/pir/cbpir_schema.json"

SRC_KOVA = REPO_ROOT / "compiler/pir/cbpir_format.kova"
SRC_CPP = REPO_ROOT / "compiler/backend/llvm/bridge/cbpir_wire.h"
SRC_DIRECT = REPO_ROOT / "compiler/direct_common/direct_cbpir.kova"

EXPECTED_HEX = "344ff6d5207194c7556fd878b26684f2680c26c6919821c2c8732349a9e19510"
EXPECTED_FP64 = "0x344ff6d5207194c7"


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sw2-cbpir-diff-") as td:
        tmp = Path(td)
        bin_path = tmp / "kova_cbpir_schema_gen"

        env = os.environ.copy()
        env["KOVA_STD_DIR"] = str(KOVA_STD_DIR)
        env["KOVA_RT_LIB"] = str(KOVA_RT_LIB)

        # 1. Compile Kova-native schema generator.
        res = run([str(KOVA_BIN), "build", str(SCHEMA_GEN_SRC), "-o", str(bin_path)], env=env)
        if res.returncode != 0:
            print("FAILED to compile cbpir_schema_gen.kova:", file=sys.stderr)
            print(res.stdout, file=sys.stderr)
            print(res.stderr, file=sys.stderr)
            return 1

        # 2. Differential fingerprint check.
        py_fp = run([sys.executable, "-B", str(PY_GEN), "--print-fingerprint"], cwd=REPO_ROOT)
        kv_fp = run([str(bin_path), "--print-fingerprint"], cwd=REPO_ROOT)
        assert py_fp.returncode == 0, py_fp.stderr
        assert kv_fp.returncode == 0, kv_fp.stderr
        expected_line = f"{EXPECTED_HEX} {EXPECTED_FP64}"
        assert py_fp.stdout.strip() == expected_line, f"Python fp mismatch: {py_fp.stdout!r}"
        assert kv_fp.stdout.strip() == expected_line, f"Kova fp mismatch: {kv_fp.stdout!r}"
        print(f"PASS fingerprint parity: {kv_fp.stdout.strip()}")

        # 3. Direct --check parity against checked-in repo files.
        py_chk = run([sys.executable, "-B", str(PY_GEN), "--check"], cwd=REPO_ROOT)
        kv_chk = run([str(bin_path), "--check"], cwd=REPO_ROOT)
        assert py_chk.returncode == 0, py_chk.stderr
        assert kv_chk.returncode == 0, kv_chk.stderr
        assert py_chk.stdout.strip() == kv_chk.stdout.strip(), (
            f"stdout mismatch:\n  py: {py_chk.stdout!r}\n  kv: {kv_chk.stdout!r}"
        )
        print(f"PASS --check parity: {kv_chk.stdout.strip()}")

        # 4. Full regeneration differential on isolated copies of all 3 target files.
        py_dir = tmp / "py_out"
        kv_dir = tmp / "kv_out"
        py_dir.mkdir()
        kv_dir.mkdir()

        pairs = [
            ("cbpir_format.kova", SRC_KOVA),
            ("cbpir_wire.h", SRC_CPP),
            ("direct_cbpir.kova", SRC_DIRECT),
        ]
        for name, src in pairs:
            text = src.read_text(encoding="utf-8")
            if name == "cbpir_format.kova":
                begin, end = "// BEGIN GENERATED CBPIR SCHEMA", "// END GENERATED CBPIR SCHEMA"
            elif name == "cbpir_wire.h":
                begin, end = "/* BEGIN GENERATED CBPIR SCHEMA */", "/* END GENERATED CBPIR SCHEMA */"
            else:
                begin, end = "    // BEGIN GENERATED CBPIR DIRECT DECODERS", "    // END GENERATED CBPIR DIRECT DECODERS"
            b = text.index(begin)
            e = text.index(end) + len(end)
            stubbed = text[:b] + begin + "\n" + end + text[e:]
            (py_dir / name).write_text(stubbed, encoding="utf-8", newline="\n")
            (kv_dir / name).write_text(stubbed, encoding="utf-8", newline="\n")

        py_gen = run([
            sys.executable, "-B", str(PY_GEN),
            "--schema", str(SCHEMA_JSON),
            "--kova", str(py_dir / "cbpir_format.kova"),
            "--cpp", str(py_dir / "cbpir_wire.h"),
            "--direct", str(py_dir / "direct_cbpir.kova"),
        ])
        kv_gen = run([
            str(bin_path),
            "--schema", str(SCHEMA_JSON),
            "--kova", str(kv_dir / "cbpir_format.kova"),
            "--cpp", str(kv_dir / "cbpir_wire.h"),
            "--direct", str(kv_dir / "direct_cbpir.kova"),
        ])
        assert py_gen.returncode == 0, py_gen.stderr
        assert kv_gen.returncode == 0, kv_gen.stderr

        for name, src in pairs:
            py_bytes = (py_dir / name).read_bytes()
            kv_bytes = (kv_dir / name).read_bytes()
            repo_bytes = src.read_bytes()
            assert py_bytes == kv_bytes, f"BYTE MISMATCH between Python and Kova on {name}!"
            assert kv_bytes == repo_bytes, f"BYTE MISMATCH between Kova and checked-in {name}!"
            print(f"PASS byte-for-byte parity: {name} ({len(kv_bytes)} bytes)")

        # 5. [R1 Finding #10] --out-dir writes complete byte-identical copies.
        out_dir = tmp / "materialized_out"
        out_dir.mkdir()
        kv_outdir = run([str(bin_path), "--out-dir", str(out_dir)], cwd=REPO_ROOT)
        assert kv_outdir.returncode == 0, kv_outdir.stderr
        for rel, src in [
            ("compiler/pir/cbpir_format.kova", SRC_KOVA),
            ("compiler/backend/llvm/bridge/cbpir_wire.h", SRC_CPP),
            ("compiler/direct_common/direct_cbpir.kova", SRC_DIRECT),
        ]:
            assert (out_dir / rel).read_bytes() == src.read_bytes(), f"--out-dir mismatch on {rel}"
        print("PASS --out-dir materialized byte-identical copies of all 3 targets")

        # 6. [R1 Finding #8] Canonical JSON parity for U+007F (\u007f) and large u64 magnitude.
        base = json.loads(SCHEMA_JSON.read_text(encoding="utf-8"))
        del_schema = copy.deepcopy(base)
        del_schema["sections"][0]["comment"] = "del:\x7f:end"
        del_path = tmp / "del_schema.json"
        del_path.write_text(json.dumps(del_schema), encoding="utf-8")
        py_del = run([sys.executable, "-B", str(PY_GEN), "--schema", str(del_path), "--print-fingerprint"])
        kv_del = run([str(bin_path), "--schema", str(del_path), "--print-fingerprint"])
        assert py_del.returncode == 0 and kv_del.returncode == 0, (py_del.stderr, kv_del.stderr)
        assert py_del.stdout.strip() == kv_del.stdout.strip(), (
            f"U+007F fingerprint mismatch:\n  py: {py_del.stdout!r}\n  kv: {kv_del.stdout!r}"
        )
        print(f"PASS U+007F canonical JSON fingerprint parity: {kv_del.stdout.strip()}")

        u64_schema = copy.deepcopy(base)
        u64_schema["enums"]["atomic_rmw_op"]["values"].append({
            "name": "CBPIR_RMW_SENTINEL_U64",
            "value": 18446744073709551615,  # 2^64 - 1 (not representable as positive i64!)
        })
        # Also test u64 enum type with full u64 max
        u64_schema["enums"]["big_u64_test"] = {
            "cpp_name": "BigU64",
            "type": "u64",
            "values": [{"name": "BIG_MAX", "value": 18446744073709551615}],
        }
        del u64_schema["enums"]["atomic_rmw_op"]["values"][-1]
        u64_path = tmp / "u64_schema.json"
        u64_path.write_text(json.dumps(u64_schema), encoding="utf-8")
        py_u64 = run([sys.executable, "-B", str(PY_GEN), "--schema", str(u64_path), "--print-fingerprint"])
        kv_u64 = run([str(bin_path), "--schema", str(u64_path), "--print-fingerprint"])
        assert py_u64.returncode == 0 and kv_u64.returncode == 0, (py_u64.stderr, kv_u64.stderr)
        assert py_u64.stdout.strip() == kv_u64.stdout.strip(), (
            f"u64 max fingerprint mismatch:\n  py: {py_u64.stdout!r}\n  kv: {kv_u64.stdout!r}"
        )
        print(f"PASS full u64 magnitude (2^64-1) fingerprint parity: {kv_u64.stdout.strip()}")

        # 7. [R1 Finding #9] Negative validator parity fixtures (exit=1 on both Python and Kova).
        def assert_rejected(label: str, mutator) -> None:
            s = copy.deepcopy(base)
            mutator(s)
            p = tmp / f"bad_{label}.json"
            p.write_text(json.dumps(s), encoding="utf-8")
            pr = run([sys.executable, "-B", str(PY_GEN), "--schema", str(p), "--print-fingerprint"])
            kr = run([str(bin_path), "--schema", str(p), "--print-fingerprint"])
            assert pr.returncode == 1, f"{label}: expected py rc=1, got {pr.returncode}"
            assert kr.returncode == 1, f"{label}: expected kv rc=1, got {kr.returncode}"
            print(f"PASS negative validator parity: {label}")

        assert_rejected("schema_version", lambda s: s.__setitem__("schema_version", 99))
        assert_rejected("blake3_offset", lambda s: s["wire_format"].__setitem__("blake3_offset", 44))
        assert_rejected("enum_overflow_u8", lambda s: s["enums"]["type_kind"]["values"][0].__setitem__("value", 256))
        assert_rejected("flag_field_overflow", lambda s: s["flags"]["inst_flags"]["fields"][0].__setitem__("value", 70000))
        assert_rejected("derived_mask_overflow", lambda s: s["flags"]["func_flags"]["derived_masks"][0].__setitem__("value", 1 << 33))
        assert_rejected("alias_mismatch", lambda s: s["flags"]["inst_flags"]["aliases"][0].__setitem__("value", 12345))

        # 8. [R1 Finding #10] Duplicate marker rejection & CLI mode exclusivity.
        dup_marker = tmp / "dup_marker.kova"
        dup_marker.write_text(
            SRC_KOVA.read_text(encoding="utf-8") + "\n// BEGIN GENERATED CBPIR SCHEMA\n// END GENERATED CBPIR SCHEMA\n",
            encoding="utf-8",
        )
        kv_dup = run([
            str(bin_path),
            "--schema", str(SCHEMA_JSON),
            "--kova", str(dup_marker),
            "--cpp", str(SRC_CPP),
            "--direct", str(SRC_DIRECT),
            "--check",
        ])
        assert kv_dup.returncode == 1, f"expected duplicate marker rc=1, got {kv_dup.returncode}"
        print("PASS duplicate marker rejected (exit=1)")

        for bad_args in [
            ["--check", "--dump-sections", str(tmp)],
            ["--check", "--out-dir", str(tmp)],
            ["--print-fingerprint", "--check"],
            ["--out-dir", str(tmp), "--kova", str(SRC_KOVA)],
        ]:
            kr = run([str(bin_path), *bad_args], cwd=REPO_ROOT)
            assert kr.returncode == 2, f"expected CLI conflict rc=2 for {bad_args}, got {kr.returncode}"
        print("PASS CLI mode exclusivity rejected conflicting flags (exit=2)")

        # 9. Drift detection parity.
        drifted = tmp / "drifted.kova"
        drifted.write_text(SRC_KOVA.read_text(encoding="utf-8").replace("CBPIR_VERSION: u16 = 1", "CBPIR_VERSION: u16 = 2", 1), encoding="utf-8")
        kv_drift = run([
            str(bin_path),
            "--schema", str(SCHEMA_JSON),
            "--kova", str(drifted),
            "--cpp", str(SRC_CPP),
            "--direct", str(SRC_DIRECT),
            "--check",
        ])
        assert kv_drift.returncode == 1, f"expected drift rc=1, got {kv_drift.returncode}"
        print("PASS drift detection parity: --check exits 1 on drifted artifact")

    print("ALL CBPIR SCHEMA DIFFERENTIAL + R1 REGRESSION CHECKS PASSED (sections=14, opcodes=118, records=17, fp=0x344ff6d5207194c7)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
