#!/usr/bin/env python3
# verify_cmd: python3 -B scripts/check_isa_parity.py
"""Wave 9A ISA-2 instruction superset inventory & exact-byte parity gate.

1. Inventories all `pub fn` counts across:
   - `compiler/direct_aarch64/arm64_isa.kova` (expected baseline: 141)
   - `compiler/direct_x86_64/x64_isa.kova` (expected baseline: 167)
   - `packages/kova_isa/x/isa/aarch64_enc.kova` (L1 pure encoder superset)
   - `packages/kova_isa/x/isa/x86_64_enc.kova` (L1 pure encoder superset)
   - `packages/kova_isa/x/isa/aarch64.kova` (L2 emitter wrapper)
   - `packages/kova_isa/x/isa/x86_64.kova` (L2 emitter wrapper)
2. Verifies `tests/direct_isa_parity/inventory.json` matches the live source tree.
3. Compiles and runs both exact-byte parity test suites:
   - `tests/direct_isa_parity/aarch64_superset_parity_test.kova`
   - `tests/direct_isa_parity/x86_64_superset_parity_test.kova`
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
INVENTORY_REL = Path("tests/direct_isa_parity/inventory.json")
PARITY_TESTS = (
    "tests/direct_isa_parity/aarch64_superset_parity_test.kova",
    "tests/direct_isa_parity/x86_64_superset_parity_test.kova",
)

COUNT_TARGETS = {
    "direct_arm64_isa": "compiler/direct_aarch64/arm64_isa.kova",
    "direct_x64_isa": "compiler/direct_x86_64/x64_isa.kova",
    "l1_aarch64_enc": "packages/kova_isa/x/isa/aarch64_enc.kova",
    "l1_x86_64_enc": "packages/kova_isa/x/isa/x86_64_enc.kova",
    "l2_aarch64": "packages/kova_isa/x/isa/aarch64.kova",
    "l2_x86_64": "packages/kova_isa/x/isa/x86_64.kova",
}


def count_pub_fns(path: Path) -> list[str]:
    names: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*pub\s+fn\s+([A-Za-z0-9_]+)\s*[\[(]", line)
        if m:
            names.append(m.group(1))
    return names


def find_kova(repo_root: Path, override: str | None) -> str:
    if override:
        return override
    for candidate in (
        os.environ.get("KOVA"),
        "/tmp/bld-053-u3/stage1-bin/kova",
        "/tmp/kova-052-boot/kova",
        str(repo_root / "build/kova"),
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return shutil.which("kova") or "/tmp/kova-052-boot/kova"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--kova", type=str, default=None)
    parser.add_argument("--inventory-only", action="store_true")
    parser.add_argument("--write-inventory", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()

    actual_counts = {}
    actual_names = {}
    for key, rel in COUNT_TARGETS.items():
        path = root / rel
        if not path.is_file():
            print(f"[FAIL] missing {rel}", file=sys.stderr)
            return 1
        fns = count_pub_fns(path)
        actual_counts[key] = len(fns)
        actual_names[key] = fns

    inv_path = root / INVENTORY_REL
    if args.write_inventory:
        payload = {
            "schema_version": 1,
            "origin_kova_isa_commit": "06668a7",
            "monorepo_base_commit": "2295e373a",
            "baseline_upstream_counts": {
                "kova_isa_06668a7_aarch64": 127,
                "kova_isa_06668a7_x86_64": 79,
            },
            "pub_fn_counts": actual_counts,
            "required_052_053_optimizations": {
                "W2-B_callee_saved_d8_d15_pairs": ["a64_enc_stp_d", "a64_enc_stp_d_pre", "a64_enc_ldp_d", "a64_enc_ldp_d_post"],
                "W2-C_bitmanip_rbit_clz": ["a64_enc_rbit_32", "a64_enc_rbit_64", "a64_enc_clz_32", "a64_enc_clz_64"],
                "W2-C_i128_mul_carry": ["a64_enc_umulh", "a64_enc_smulh", "a64_enc_adc", "a64_enc_adcs", "a64_enc_sbc", "a64_enc_sbcs", "x64_enc_adc_rr64", "x64_enc_sbb_rr64", "x64_enc_mul_r64", "x64_enc_imul_r64", "x64_enc_shld_cl64", "x64_enc_shrd_cl64"],
                "stack_probe_7f66c7a56": ["a64_enc_add_ext_sp", "a64_enc_sub_ext_sp", "fixup_a64_b26"],
                "W1-A_D_x64_atomics_and_cmp": ["x64_enc_lock_cmpxchg", "x64_enc_lock_xadd", "x64_enc_xchg_mem", "x64_enc_mfence", "x64_enc_lfence", "x64_enc_sfence", "x64_enc_pause", "x64_enc_bsf_r64"],
                "W2-A_E_win64_abi_and_xmm": ["x64_enc_call_rip_indirect_placeholder", "x64_enc_movaps_load", "x64_enc_movaps_store", "x64_enc_and_rsp_16", "x64_enc_leave"],
                "P5_compact_transfer": ["x64_enc_rep_movsb", "x64_enc_rep_stosb", "x64_enc_load_mem", "x64_enc_store_mem"],
            },
            "symbols": actual_names,
        }
        inv_path.parent.mkdir(parents=True, exist_ok=True)
        inv_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote inventory to {inv_path}: {actual_counts}")
        return 0

    if not inv_path.is_file():
        print(f"[FAIL] missing {INVENTORY_REL} (run with --write-inventory)", file=sys.stderr)
        return 1
    inv = json.loads(inv_path.read_text(encoding="utf-8"))
    if inv.get("pub_fn_counts") != actual_counts:
        print(f"[FAIL] inventory count mismatch: expected {inv.get('pub_fn_counts')}, got {actual_counts}", file=sys.stderr)
        return 1

    # Verify every tracked 0.5.2/0.5.3 optimization symbol exists in L1.
    l1_all = set(actual_names["l1_aarch64_enc"]) | set(actual_names["l1_x86_64_enc"]) | set(count_pub_fns(root / "packages/kova_isa/x/isa/fixup.kova"))
    for opt_name, syms in inv.get("required_052_053_optimizations", {}).items():
        for sym in syms:
            if sym not in l1_all:
                print(f"[FAIL] missing L1 symbol {sym} required by {opt_name}", file=sys.stderr)
                return 1

    print(f"ISA inventory PASS: {actual_counts}")
    if args.inventory_only:
        return 0

    # Run parity tests inside a clean copy of packages/kova_isa/ so imports resolve via x.isa.
    kova_bin = find_kova(root, args.kova)
    env = os.environ.copy()
    env.setdefault("KOVA_SOURCE_ROOT", str(root))
    if "KOVA_BACKEND_RSP" not in env and Path("/tmp/bld-053-int/keel_backend_libs.rsp").is_file():
        env["KOVA_BACKEND_RSP"] = "/tmp/bld-053-int/keel_backend_libs.rsp"

    with tempfile.TemporaryDirectory(prefix="kova-isa-parity-") as tmp:
        pkg = Path(tmp) / "pkg"
        shutil.copytree(root / "packages/kova_isa", pkg)
        for rel in PARITY_TESTS:
            src = root / rel
            dst = pkg / "tests" / src.name
            shutil.copy2(src, dst)
            print(f"=== parity test {rel} ({kova_bin}) ===")
            proc = subprocess.run([kova_bin, "test", f"tests/{src.name}"], cwd=str(pkg), env=env)
            if proc.returncode != 0:
                print(f"[FAIL] {rel} exited {proc.returncode}", file=sys.stderr)
                return proc.returncode
    print("ISA parity PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
