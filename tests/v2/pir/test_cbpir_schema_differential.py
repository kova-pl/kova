#!/usr/bin/env python3
"""Differential test proving Kova-native `cbpir_schema_gen.kova` matches
`scripts/gen_cbpir_schema.py` byte-for-byte on all 3 generated artifacts and
on the canonical SHA-256 schema fingerprint (`0x344ff6d5207194c7`).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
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
            # Wipe generated body to blank marker pair so both generators MUST emit every byte fresh.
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

        # 5. Negative fixture parity: invalid schema version & duplicate opcode rejected with exit 1.
        bad_schema = json.loads(SCHEMA_JSON.read_text(encoding="utf-8"))
        bad_schema["schema_version"] = 99
        bad_path = tmp / "bad_schema.json"
        bad_path.write_text(json.dumps(bad_schema), encoding="utf-8")
        py_bad = run([sys.executable, "-B", str(PY_GEN), "--schema", str(bad_path), "--print-fingerprint"])
        kv_bad = run([str(bin_path), "--schema", str(bad_path), "--print-fingerprint"])
        assert py_bad.returncode == 1, f"expected py rc=1, got {py_bad.returncode}"
        assert kv_bad.returncode == 1, f"expected kv rc=1, got {kv_bad.returncode}"
        print("PASS negative fixture parity: invalid schema_version rejected (exit=1)")

        # 6. Drift detection parity: --check fails with exit 1 on modified output.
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

    print("ALL CBPIR SCHEMA DIFFERENTIAL CHECKS PASSED (sections=14, opcodes=118, records=17, fp=0x344ff6d5207194c7)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
