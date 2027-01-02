#!/usr/bin/env python3
"""Track V4 Cutover Integration Tests:
Verifies live wiring of Compiler v2 VerifyCores (`ag2_reloc_bounds`, `cursor_bounds`,
`alloc_sizing`), AG2 (`atom_graph`, `reloc_planner`), and PIR (`def_pir`,
`cgu_plan_summary`, `pass_contract`) into the live Direct Native backend
(`direct_common`, `direct_aarch64`, `direct_x86_64`), plus `--backend=direct-strict`
B10 50-package checksum parity and multi-target Direct Native object emission.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
B10_DIR = REPO_ROOT / "benchmarks" / "b10_monorepo_incremental"
sys.path.insert(0, str(B10_DIR))
import generators  # type: ignore  # noqa: E402


def find_kova() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    candidates = [Path(env_bin)] if env_bin else [
        Path("/tmp/bld-v4/kova"),
        REPO_ROOT / "build" / "kova",
        Path("/tmp/bld-053-int/kova"),
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand.resolve()
    raise FileNotFoundError(f"kova binary not found (tried {candidates})")


def make_env(kova: Path, cache_dir: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for k in (
        "KOVA_NO_CACHE", "KEEL_NO_CACHE", "KOVA_NOOP_FASTPATH",
        "KEEL_LOCAL_CACHE_DIR", "KEEL_FRONTEND_CACHE", "KEEL_CGU_CACHE",
    ):
        env.pop(k, None)
    env["LC_ALL"] = "C"
    env["KOVA_SOURCE_ROOT"] = str(REPO_ROOT)
    env["KOVA_STD_DIR"] = str(REPO_ROOT / "std")
    rt_lib = kova.parent / "libkova_rt.a"
    if rt_lib.is_file():
        env["KOVA_RT_LIB"] = str(rt_lib)
    if cache_dir is not None:
        env["KEEL_CACHE_DIR"] = str(cache_dir)
        env["KEEL_GLOBAL_CACHE_DIR"] = str(cache_dir)
    return env


class TestV4StaticWiringAndBoundaries(unittest.TestCase):
    def test_01_live_imports_present(self) -> None:
        checks = {
            "compiler/v2/backend/atom_graph.kova": [
                "import stage1.v2.verify_cores.ag2_reloc_bounds.{patch_fits}",
                "import stage1.v2.verify_cores.alloc_sizing.{round_up_checked}",
                "import stage1.v2.verify_cores.cursor_bounds.{",
            ],
            "compiler/v2/backend/reloc_planner.kova": [
                "import stage1.v2.verify_cores.ag2_reloc_bounds.{",
                "import stage1.v2.verify_cores.alloc_sizing.{bump_aligned}",
                "arm64_b26_fits(",
                "arm64_adrp21_fits(",
                "x64_rel32_fits(",
            ],
            "compiler/v2/pir/def_pir.kova": [
                "import stage1.v2.verify_cores.cursor_bounds.{cursor_new, subslice}",
                "import stage1.v2.verify_cores.alloc_sizing.{checked_grow_capacity}",
            ],
            "compiler/v2/pir/cgu_plan_summary.kova": [
                "import stage1.v2.verify_cores.alloc_sizing.{Capacity, admit}",
                "import stage1.v2.verify_cores.cursor_bounds.{cursor_new, subslice}",
            ],
            "compiler/v2/pir/pass_contract.kova": [
                "import stage1.v2.verify_cores.cursor_bounds.{cursor_new, subslice}",
            ],
            "compiler/direct_common/direct_cbpir.kova": [
                "import stage1.v2.pir.cgu_plan_summary.{",
                "import stage1.v2.pir.def_pir.{Digest256, FramedHasher}",
                "import stage1.v2.pir.pass_contract.{",
                "import stage1.v2.verify_cores.alloc_sizing.{round_up_checked}",
                "import stage1.v2.verify_cores.cursor_bounds.{",
            ],
            "compiler/direct_common/direct_obj.kova": [
                "import stage1.v2.backend.atom_graph.{",
                "import stage1.v2.backend.reloc_planner.{",
                "import stage1.v2.verify_cores.ag2_reloc_bounds.{patch_fits}",
                "import stage1.v2.verify_cores.alloc_sizing.{round_up_checked}",
                "import stage1.v2.verify_cores.cursor_bounds.{cursor_new, subslice}",
            ],
            "compiler/direct_common/direct_hotpatch_reloc.kova": [
                "import stage1.v2.backend.reloc_planner.{",
                "import stage1.v2.verify_cores.ag2_reloc_bounds.{arm64_page_off12_fits, patch_fits}",
            ],
            "compiler/direct_common/direct_hotpatch_image.kova": [
                "import stage1.v2.verify_cores.ag2_reloc_bounds.{patch_fits}",
            ],
            "compiler/direct_aarch64/arm64_obj.kova": [
                "unit.validate_for_target(DirectTarget.MacOsArm64)?",
                "unit.validate_for_target(DirectTarget.LinuxAarch64)?",
                "import stage1.v2.verify_cores.ag2_reloc_bounds.{patch_fits}",
            ],
            "compiler/direct_aarch64/arm64_lower.kova": [
                "verify_cbpir_wire_contract()?",
            ],
            "compiler/direct_x86_64/x64_obj.kova": [
                "unit.validate_for_target(DirectTarget.LinuxX86_64)?",
                "unit.validate_for_target(DirectTarget.WindowsX86_64)?",
            ],
            "compiler/direct_x86_64/x64_lower.kova": [
                "verify_cbpir_wire_contract()?",
            ],
        }
        for rel, markers in checks.items():
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            for marker in markers:
                self.assertIn(marker, text, f"missing expected V4 live wiring {marker!r} in {rel}")

    def test_02_boundary_audits_and_ratchets_clean(self) -> None:
        for script in (
            "scripts/audit_stage1_boundaries.py",
            "scripts/audit_std_core_boundaries.py",
            "scripts/audit_isa_boundaries.py",
        ):
            proc = subprocess.run(
                [sys.executable, "-B", str(REPO_ROOT / script)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"{script} failed:\n{proc.stdout}\n{proc.stderr}")

        rproc = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "scripts/check_v2_ratchets.py"), "--mode", "baseline", "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(rproc.returncode, 0, f"ratchets failed:\n{rproc.stdout}\n{rproc.stderr}")
        data = json.loads(rproc.stdout)
        self.assertEqual(data["summary"]["failed"], 0, data)


class TestV4LiveRuntimeCutover(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova()

    def test_01_direct_obj_ag2_reloc_planner_and_verify_cores_runtime(self) -> None:
        driver = r'''
package v4_cutover_driver

import stage1.direct_common.direct_cbpir.{CbpirCursor, verify_cbpir_wire_contract}
import stage1.direct_common.direct_hotpatch_reloc.{relocate_slab, slab_layout}
import stage1.direct_common.direct_obj.{
    ObjRelocEntry, ObjRelocKind, ObjUnit, obj_align_up_checked, obj_validate_slice,
}
import stage1.direct_common.direct_types.{DirectTarget}
import stage1.storage.map.{DomainMap}
import stage1.v2.backend.atom_graph.{decode_ag2, encode_ag2}
import stage1.v2.backend.reloc_planner.{ExternalSymAddr, PlannerConfig}

fn push_u32_unit(unit: ObjUnit, w: u32) -> void {
    let _ = unit.text.push_byte(builtin.truncate[u8](w & 0xff))
    let _ = unit.text.push_byte(builtin.truncate[u8]((w >> 8) & 0xff))
    let _ = unit.text.push_byte(builtin.truncate[u8]((w >> 16) & 0xff))
    let _ = unit.text.push_byte(builtin.truncate[u8]((w >> 24) & 0xff))
}

fn main() {
    // 1. PassContract wire validation live check
    verify_cbpir_wire_contract() catch { assert_msg(false, "wire contract failed"); return }

    // 2. Z3-proved cursor_bounds + alloc_sizing live helpers
    assert(obj_validate_slice(16, 4, 12))
    assert(!obj_validate_slice(16, 12, 8))
    assert(!obj_validate_slice(16, -1, 4))
    let al = obj_align_up_checked(13, 8) catch { assert_msg(false, "align_up"); return }
    assert_eq(al, 16)
    let bad_al = obj_align_up_checked(13, 6)
    assert(bad_al.is_err())

    // 3. Build a real AArch64 ObjUnit (main -> bl callee; ret; callee -> ret)
    let unit = ObjUnit.create() catch { assert_msg(false, "create unit"); return }
    defer unit.destroy()
    push_u32_unit(unit, 0x94000000) // bl callee
    push_u32_unit(unit, 0xd65f03c0) // ret
    push_u32_unit(unit, 0xd65f03c0) // callee: ret
    let _main_id = unit.define_func("main", true, 0, 8)
    let callee_id = unit.define_func("callee", true, 8, 4)
    unit.text_relocs.push(ObjRelocEntry {
        offset: 0,
        sym_id: callee_id,
        kind: ObjRelocKind.Arm64Branch26,
        addend: 0,
    })

    // 4. Validate + lower to AG2 AtomGraph + wire roundtrip + RelocPlanner
    unit.validate_for_target(DirectTarget.MacOsArm64) catch { assert_msg(false, "validate arm64"); return }
    let cross_isa = unit.validate_for_target(DirectTarget.LinuxX86_64)
    assert(cross_isa.is_err())

    let g = unit.to_atom_graph(DirectTarget.MacOsArm64) catch { assert_msg(false, "to_ag2"); return }
    let wire = encode_ag2(g) catch { assert_msg(false, "encode_ag2"); return }
    let g2 = decode_ag2(wire.as_slice()) catch { assert_msg(false, "decode_ag2"); return }
    assert_eq(g2.atoms.len(), 1)
    assert_eq(g2.symbols.len(), 2)
    assert_eq(g2.relocations.len(), 1)

    let empty_exts: [0]ExternalSymAddr = []
    let cfg = PlannerConfig.default_16k(0x100000000)
    let plan = unit.plan_relocations_ag2(DirectTarget.MacOsArm64, empty_exts.as_slice(), cfg) catch {
        assert_msg(false, "plan_ag2"); return
    }
    assert(plan.writable_image.is_wx_clean())
    assert_eq(plan.patches.len(), 1)
    // BL +8 bytes = imm26(2) -> 0x94000002
    assert_eq(plan.patches[0].patched_value, 0x94000002)

    // 5. Direct hotpatch slab relocation powered by reloc_planner + ag2_reloc_bounds
    let lay = slab_layout(unit, 16384) catch { assert_msg(false, "slab_layout"); return }
    assert(lay.size >= 16384)
    let resolved = DomainMap[String, i64].with_capacity(4)
    defer resolved.drop()
    let slab = relocate_slab(unit, 16384, 0x100000000, resolved) catch {
        assert_msg(false, "relocate_slab"); return
    }
    defer slab.drop()
    assert_eq(slab.at(0) ?? 0, 0x02)
    assert_eq(slab.at(3) ?? 0, 0x94)

    // 6. Fail-closed rejection of out-of-bounds relocation patch via ag2_reloc_bounds.patch_fits
    let bad = ObjUnit.create() catch { assert_msg(false, "bad unit"); return }
    defer bad.destroy()
    push_u32_unit(bad, 0xd65f03c0)
    let s0 = bad.define_func("f", true, 0, 4)
    bad.text_relocs.push(ObjRelocEntry {
        offset: 4, // out of 4-byte .text!
        sym_id: s0,
        kind: ObjRelocKind.Arm64Branch26,
        addend: 0,
    })
    assert(bad.validate_for_target(DirectTarget.MacOsArm64).is_err())

    // 7. Fail-closed rejection of truncated CBPIR via cursor_bounds
    assert(CbpirCursor.open_raw(0, 64).is_err())

    println("V4_CUTOVER_RUNTIME_OK")
}
'''
        with tempfile.TemporaryDirectory(prefix="v4-runtime-") as td:
            td_p = Path(td)
            src = td_p / "v4_driver.kova"
            src.write_text(driver, encoding="utf-8")
            proc = subprocess.run(
                [str(self.kova), "run", str(src)],
                cwd=REPO_ROOT,
                env=make_env(self.kova, td_p / "cache"),
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, f"driver failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("V4_CUTOVER_RUNTIME_OK", proc.stdout)

    def test_02_direct_strict_cross_target_object_emission(self) -> None:
        src_code = """\
fn helper(x: i64) -> i64 {
    return x * 3 + 7
}
@export("v4_smoke")
pub fn v4_smoke(x: i64) -> i64 {
    return helper(x) + 1
}
fn main() -> i64 {
    return v4_smoke(10) - 38
}
"""
        targets = [
            ("aarch64-apple-darwin", b"\xcf\xfa\xed\xfe"),       # MH_MAGIC_64
            ("aarch64-unknown-linux-gnu", b"\x7fELF"),           # ELF64
            ("x86_64-unknown-linux-gnu", b"\x7fELF"),            # ELF64
            ("x86_64-pc-windows-msvc", struct.pack("<H", 0x8664)),  # PE/COFF AMD64
        ]
        with tempfile.TemporaryDirectory(prefix="v4-direct-obj-") as td:
            td_p = Path(td)
            src = td_p / "smoke.kova"
            src.write_text(src_code, encoding="utf-8")
            env = make_env(self.kova, td_p / "cache")
            for triple, magic in targets:
                out_obj = td_p / f"smoke_{triple}.o"
                proc = subprocess.run(
                    [
                        str(self.kova), "build", str(src),
                        f"--target={triple}", "--backend=direct-strict", "--emit-obj",
                        "-o", str(out_obj),
                    ],
                    cwd=td_p,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(
                    proc.returncode, 0,
                    f"--backend=direct-strict --target={triple} failed:\n{proc.stdout}\n{proc.stderr}",
                )
                raw = out_obj.read_bytes()
                self.assertTrue(
                    raw.startswith(magic),
                    f"target {triple} bad object header: got {raw[:8]!r}, expected prefix {magic!r}",
                )

    def test_03_b10_50pkg_direct_strict_checksum_parity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="v4-b10-50-") as td:
            base = Path(td)
            cache = base / "cache"
            env = make_env(self.kova, cache)
            graph = generators.package_graph(50)
            leaf = generators.leaf_packages(graph)[-1]
            ws = generators.write_workspace("keel", base / "wt50", graph)
            expected_orig = generators.expected_checksum(graph)
            expected_edited = generators.expected_checksum(graph, edited_leaf=leaf)

            exe = base / "b10_50_direct"
            build1 = subprocess.run(
                [str(self.kova), "build", str(ws.root), "--backend=direct-strict", "-o", str(exe)],
                cwd=ws.root,
                env=env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertEqual(
                build1.returncode, 0,
                f"B10 50-pkg direct-strict cold build failed:\n{build1.stdout[-2000:]}\n{build1.stderr[-2000:]}",
            )
            run1 = subprocess.run([str(exe)], cwd=ws.root, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(run1.returncode, 0, run1.stderr)
            self.assertEqual(generators.verify_checksum(run1.stdout, expected_orig, "b10-50-cold"), expected_orig)

            generators.edit_leaf_body(ws, leaf)
            build2 = subprocess.run(
                [str(self.kova), "build", str(ws.root), "--backend=direct-strict", "-o", str(exe)],
                cwd=ws.root,
                env=env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertEqual(
                build2.returncode, 0,
                f"B10 50-pkg direct-strict leaf-edit build failed:\n{build2.stdout[-2000:]}\n{build2.stderr[-2000:]}",
            )
            run2 = subprocess.run([str(exe)], cwd=ws.root, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(run2.returncode, 0, run2.stderr)
            self.assertEqual(generators.verify_checksum(run2.stdout, expected_edited, "b10-50-leaf"), expected_edited)


if __name__ == "__main__":
    unittest.main()
