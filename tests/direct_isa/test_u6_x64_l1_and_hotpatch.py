#!/usr/bin/env python3
"""Track U6 verification suite (ISA-6/7/10/11):
  1. Zero duplicate x86-64 encoding in `compiler/direct_x86_64/x64_isa.kova`.
  2. Preservation of 0.5.2/0.5.3 Direct Native optimizations (`lower_defer_block_isolated`,
     Win64 `__chkstk`, IAT indirect calls, GOTpcrel, atomics, i128, SSE2).
  3. Stage-1 safety of `compiler/direct_common/direct_hotpatch_image.kova` (L1-only, zero L2/L3).
  4. `.github/workflows/publish-kova-isa.yml` structure, triggers, and publish guards.
  5. Live `DirectHotpatchImage` lowering, allowlist validation, x86-64 reloc patching,
     AND live ARM64 W^X `DirectHotpatchImage -> x.isa.ExecImage -> RelocLinker -> ExecSlab`
     execution with bit-for-bit cross-layer digest parity!
  6. Boundary audits (`audit_isa_boundaries.py`, `audit_stage1_boundaries.py`).
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def find_kova() -> str:
    for cand in (
        os.environ.get("KOVA_BIN"),
        os.environ.get("KOVA"),
        "/tmp/bld-053-u6/kova",
        "/tmp/bld-053-int/kova",
        str(ROOT / "build/kova"),
    ):
        if cand and Path(cand).is_file():
            return cand
    return shutil.which("kova") or "/tmp/bld-053-int/kova"


def kova_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("KOVA_SOURCE_ROOT", str(ROOT))
    if "KOVA_BACKEND_RSP" not in env:
        for rsp in (
            "/tmp/bld-053-u6/keel_backend_libs.rsp",
            "/tmp/bld-053-int/keel_backend_libs.rsp",
        ):
            if Path(rsp).is_file():
                env["KOVA_BACKEND_RSP"] = rsp
                break
    return env


class TestU6X64L1AndHotpatch(unittest.TestCase):
    def test_zero_duplicate_encoding_in_x64_isa(self) -> None:
        path = ROOT / "compiler/direct_x86_64/x64_isa.kova"
        src = path.read_text(encoding="utf-8")
        lines = src.splitlines()
        self.assertLess(len(lines), 720, f"expected major reduction from 1196 lines, got {len(lines)}")
        self.assertIn("import x.isa.{", src)

        forbidden = (
            (r"\bself\.emit_u8\(0x", "hand-rolled opcode byte emit"),
            (r"\bbits\s*=\s*bits\s*\|\s*8\b", "duplicate REX.W bitfield math"),
            (r"\(\(\s*md\s*&\s*3\s*\)\s*<<\s*6\s*\)", "duplicate ModRM bitfield math"),
            (r"\(\(\s*scale_bits\s*&\s*3\s*\)\s*<<\s*6\s*\)", "duplicate SIB bitfield math"),
            (r"if\s+disp\s*==\s*0\s*&&\s*low\s*!=\s*5", "duplicate ModRM disp logic"),
            (r"\bself\.emit_u8\(0x41\)", "duplicate REX.B emit"),
            (r"\bself\.emit_u8\(0x66\)", "duplicate 0x66 prefix emit"),
            (r"\bself\.emit_u8\(0xF0\)", "duplicate LOCK prefix emit"),
        )
        for pat, desc in forbidden:
            self.assertIsNone(re.search(pat, src), f"{desc} still present in x64_isa.kova: {pat}")

        # Verify all 0.5.2/0.5.3 Direct Native functions are preserved.
        required_fns = (
            "emit_win64_chkstk_probe",
            "call_rip_indirect_sym",
            "mov_r64_rip_got_sym",
            "lock_cmpxchg",
            "lock_xadd",
            "xchg_mem",
            "mfence",
            "lfence",
            "sfence",
            "pause",
            "rep_movsb",
            "rep_stosb",
            "bsf_r64",
            "adc_rr64",
            "sbb_rr64",
            "mul_r64",
            "imul_r64",
            "shld_cl64",
            "shrd_cl64",
            "movaps_load",
            "movaps_store",
            "movdqu_load",
            "movdqu_store",
        )
        for name in required_fns:
            self.assertRegex(src, rf"\bpub\s+fn\s+{re.escape(name)}\b", f"missing {name}")

        # Verify defer SSA isolation optimization intact (inline saved_ssa snapshot/restore).
        lower_body = (ROOT / "compiler/direct_x86_64/x64_lower_body.kova").read_text(encoding="utf-8")
        self.assertIn("saved_ssa", lower_body)
        self.assertIn("ent.defer_block", lower_body)

    def test_direct_hotpatch_image_stage1_safe(self) -> None:
        raw = (ROOT / "compiler/direct_common/direct_hotpatch_image.kova").read_text(encoding="utf-8")
        # Strip // comments so header docs describing L3 interop do not false-positive.
        src = "\n".join(line.split("//", 1)[0] for line in raw.splitlines())
        for tok in (
            "ExecSlab",
            "ExecArena",
            "ExecImage",
            "RelocLinker",
            "PublishedCodeLease",
            "CodeBuffer",
            "exec_mem",
            "rt.atomic",
        ):
            self.assertNotIn(tok, src, f"Stage-1-forbidden symbol {tok!r} in direct_hotpatch_image.kova")
        self.assertIsNone(re.search(r"^\s*extern\b", src, re.M), "forbidden extern declaration in direct_hotpatch_image.kova")
        self.assertIn("import x.isa.{", src)
        self.assertIn("fixup_patch_relative_word", src)
        self.assertIn("UnwindRecord", src)
        self.assertIn("DirectHostImportTable", src)

    def test_publish_kova_isa_workflow_valid(self) -> None:
        wf_path = ROOT / ".github/workflows/publish-kova-isa.yml"
        self.assertTrue(wf_path.is_file(), "missing publish-kova-isa.yml")
        text = wf_path.read_text(encoding="utf-8")
        try:
            import yaml  # type: ignore

            doc = yaml.safe_load(text)
            self.assertIsInstance(doc, dict)
            triggers = doc.get("on", doc.get(True, {}))
            self.assertIn("pull_request", triggers)
            self.assertIn("workflow_dispatch", triggers)
            self.assertEqual(doc.get("permissions"), {"contents": "read"})
            jobs = doc.get("jobs", {})
            self.assertIn("verify-export", jobs)
        except ModuleNotFoundError:
            self.assertIn("pull_request:", text)
            self.assertIn("workflow_dispatch:", text)
            self.assertIn("contents: read", text)
        self.assertIn("packages/kova_isa/**", text)
        self.assertIn("scripts/export_kova_isa.py", text)
        self.assertIn("scripts/audit_isa_boundaries.py", text)
        self.assertIn("KOVA_ISA_EXPORT_TOKEN", text)
        self.assertIn("--verify --kova", text)
        self.assertIn("inputs.dry_run == false", text)
        self.assertIn("github.event_name == 'workflow_dispatch'", text)
        self.assertIn("refs/heads/main", text)

    def test_boundary_audits(self) -> None:
        for script in ("scripts/audit_isa_boundaries.py", "scripts/audit_stage1_boundaries.py"):
            proc = subprocess.run(
                ["python3", "-B", script],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"{script} failed:\n{proc.stdout}\n{proc.stderr}")

    def test_live_hotpatch_image_and_wx_exec(self) -> None:
        kova = find_kova()
        env = kova_env()
        self.assertTrue(Path(kova).is_file(), f"missing kova binary: {kova}")

        # Part A: Stage-1 `direct_hotpatch_image.kova` lowering, allowlist, x86-64 reloc patching,
        # and AArch64 image digest output.
        part_a = r'''
package test_u6_hotpatch_a

import stage1.direct_common.direct_hotpatch_image.{
    DirectHostImportTable, HotpatchExport, HotpatchImport, HotpatchImportKind,
    HotpatchReloc, HotpatchRelocTarget, HotpatchSection, HotpatchSymbol,
    lower_obj_to_hotpatch_image, relocate_hotpatch_image, validate_hotpatch_image,
}
import stage1.direct_common.direct_obj.{
    ObjRelocEntry, ObjRelocKind, ObjSection, ObjSymDef, ObjSymKind, ObjUnit,
    ObjUnwindInfo,
}
import stage1.direct_x86_64.x64_isa.{
    X64CodeBuf, reg_r12, reg_r13, reg_rax, reg_rbx, reg_rdi, reg_rsi, reg_rsp,
}
import stage1.storage.bytes.{DomainBytes}
import std.fmt.{fmt_u64}
import std.io.{println}
import x.isa.{
    RelocationKind, SP, Target, UnwindRecord, X0, X29, X30,
    a64_enc_add, a64_enc_bl_placeholder, a64_enc_ldp_post, a64_enc_ret,
    a64_enc_stp_pre,
}

fn push_u32_le(b: DomainBytes, w: u32) -> void {
    b.push_byte(builtin.truncate[u8](w & 255)) catch {}
    b.push_byte(builtin.truncate[u8]((w >> 8) & 255)) catch {}
    b.push_byte(builtin.truncate[u8]((w >> 16) & 255)) catch {}
    b.push_byte(builtin.truncate[u8]((w >> 24) & 255)) catch {}
}

fn read_u32_le(b: DomainBytes, off: i64) -> u32 {
    let b0 = builtin.to[u32](b.at(off) ?? 0)
    let b1 = builtin.to[u32](b.at(off + 1) ?? 0)
    let b2 = builtin.to[u32](b.at(off + 2) ?? 0)
    let b3 = builtin.to[u32](b.at(off + 3) ?? 0)
    return b0 | (b1 << 8) | (b2 << 16) | (b3 << 24)
}

@test("U6 x86-64 DirectHotpatchImage relocates call_sym and lea_rip_sym accurately")
fn test_u6_x64_hotpatch_reloc() -> void {
    let unit = ObjUnit.create() catch { assert_msg(false, "unit"); return }
    defer unit.destroy()
    let ro = DomainBytes.owned_with_capacity(8) catch { assert_msg(false, "ro"); return }
    defer ro.drop()
    push_u32_le(ro, 0x11223344)
    push_u32_le(ro, 0x55667788)
    let ro_sym = unit.define_data("k_const", false, true, 8, ro) catch { assert_msg(false, "ro_sym"); return }
    let imp_sym = unit.intern_sym("host_add")

    let code = X64CodeBuf.with_capacity(64) catch { assert_msg(false, "code"); return }
    defer code.destroy()
    // Offset 0: lea rax, [rip + k_const + 4] (7B; reloc at 3, addend = 0 after +4 norm)
    code.lea_rip_sym(reg_rax(), ro_sym, 4)
    // Offset 7: call host_add (5B; reloc at 8, addend = 0 after +4 norm)
    code.call_sym(imp_sym)
    code.ret()
    // Offset 13: helper stub (not called); sym 0=k_const, sym 1=host_add, sym 2=entry_x64
    let entry_sym = unit.define_func("entry_x64", true, 0, code.pos())
    assert(entry_sym == 2)
    unit.text.append_bytes(code.buf) catch { assert_msg(false, "copy text"); return }
    for i in 0..code.relocs.len() {
        unit.text_relocs.push(code.relocs.index_get(i))
    }

    // Fail-closed: empty allowlist MUST reject unallowlisted extern import!
    let empty_allow = DirectHostImportTable.create()
    defer empty_allow.destroy()
    assert(lower_obj_to_hotpatch_image(
        unit, Target.X86_64Linux, "entry_x64", 0xabc1, 0x99, 1000, 4096, empty_allow
    ).is_err())

    // Populate allowlist with host_add and verify exact relocation math.
    let allow = DirectHostImportTable.create()
    defer allow.destroy()
    assert(allow.allow("host_add", HotpatchImportKind.PureHelper, 0x1234, 0x10000100).is_ok())

    let img = lower_obj_to_hotpatch_image(
        unit, Target.X86_64Linux, "entry_x64", 0xabc1, 0x99, 1000, 4096, allow
    ) catch { assert_msg(false, "lower x64"); return }
    defer img.destroy()

    let base: u64 = 0x10000000
    let relocated = relocate_hotpatch_image(img, base, allow) catch { assert_msg(false, "reloc x64"); return }
    defer relocated.drop()

    // rodata is aligned to 16 bytes (text len = 13 -> rodata_off = 16).
    // lea reloc patch_off = 3, next_ip = 7, target = base + 16 + 4 = base + 20 -> disp = 13.
    assert_eq(read_u32_le(relocated, 3), 13)
    // call reloc patch_off = 8, next_ip = 12, target = base + 0x100 -> disp = 0x100 - 12 = 244.
    assert_eq(read_u32_le(relocated, 8), 244)

    // Also verify cmp_ri preserves 4-byte sign-extended imm8 short form for negative 16-bit imms.
    let cmp_neg = X64CodeBuf.with_capacity(32) catch { assert_msg(false, "cmp_neg"); return }
    defer cmp_neg.destroy()
    cmp_neg.cmp_ri(reg_rax(), -1, 16)
    assert_eq(cmp_neg.buf.len(), 4)
    assert_eq(cmp_neg.buf.at(0) ?? 0, 0x66)
    assert_eq(cmp_neg.buf.at(1) ?? 0, 0x83)
    assert_eq(cmp_neg.buf.at(2) ?? 0, 0xF8)
    assert_eq(cmp_neg.buf.at(3) ?? 0, 0xFF)
    cmp_neg.cmp_ri(reg_rax(), -200, 16)
    assert_eq(cmp_neg.buf.len(), 9)
    assert_eq(cmp_neg.buf.at(4) ?? 0, 0x66)
    assert_eq(cmp_neg.buf.at(5) ?? 0, 0x81)
    assert_eq(cmp_neg.buf.at(6) ?? 0, 0xF8)
    assert_eq(cmp_neg.buf.at(7) ?? 0, 0x38)
    assert_eq(cmp_neg.buf.at(8) ?? 0, 0xFF)

    // Digest tampering MUST fail closed.
    let mut bad_img = img
    bad_img.integrity_digest = bad_img.integrity_digest ^ 1
    assert(relocate_hotpatch_image(bad_img, base, allow).is_err())

    // Signature mismatch in allowlist MUST fail closed.
    let bad_allow = DirectHostImportTable.create()
    defer bad_allow.destroy()
    assert(bad_allow.allow("host_add", HotpatchImportKind.PureHelper, 0x9999, 0x10000100).is_ok())
    assert(relocate_hotpatch_image(img, base, bad_allow).is_err())

    // [P1-01] R12 as SIB index (REX.X=1), R12 as base (SIB escape), R13 disp=0 (disp8=0).
    let idx_buf = X64CodeBuf.with_capacity(32) catch { assert_msg(false, "idx_buf"); return }
    defer idx_buf.destroy()
    idx_buf.lea_indexed(reg_rax(), reg_rbx(), reg_r12(), 0, 0)
    assert_eq(idx_buf.buf.len(), 4)
    assert_eq(idx_buf.buf.at(0) ?? 0, 0x4A)
    assert_eq(idx_buf.buf.at(1) ?? 0, 0x8D)
    assert_eq(idx_buf.buf.at(2) ?? 0, 0x04)
    assert_eq(idx_buf.buf.at(3) ?? 0, 0x23)
    idx_buf.lea_mem(reg_rax(), reg_r12(), 0)
    assert_eq(idx_buf.buf.len(), 8)
    assert_eq(idx_buf.buf.at(4) ?? 0, 0x49)
    assert_eq(idx_buf.buf.at(5) ?? 0, 0x8D)
    assert_eq(idx_buf.buf.at(6) ?? 0, 0x04)
    assert_eq(idx_buf.buf.at(7) ?? 0, 0x24)
    idx_buf.lea_mem(reg_rax(), reg_r13(), 0)
    assert_eq(idx_buf.buf.len(), 12)
    assert_eq(idx_buf.buf.at(8) ?? 0, 0x49)
    assert_eq(idx_buf.buf.at(9) ?? 0, 0x8D)
    assert_eq(idx_buf.buf.at(10) ?? 0, 0x45)
    assert_eq(idx_buf.buf.at(11) ?? 0, 0x00)
    // RSP as SIB index MUST still trap to UD2 (0F 0B).
    idx_buf.lea_indexed(reg_rax(), reg_rbx(), reg_rsp(), 0, 0)
    assert_eq(idx_buf.buf.len(), 14)
    assert_eq(idx_buf.buf.at(12) ?? 0, 0x0F)
    assert_eq(idx_buf.buf.at(13) ?? 0, 0x0B)
}

@test("U6 P1-02..06 negative validation: bounds, addend overflow, unwind, imports")
fn test_u6_hotpatch_p1_negatives() -> void {
    let allow = DirectHostImportTable.create()
    defer allow.destroy()
    assert(allow.allow("host_ok", HotpatchImportKind.PureHelper, 0x42, 0x10000100).is_ok())

    // Build minimal valid x86-64 unit with a single 5-byte call + 1-byte ret (6 bytes total).
    let unit = ObjUnit.create() catch { assert_msg(false, "unit"); return }
    defer unit.destroy()
    let imp_sym = unit.intern_sym("host_ok")
    let code = X64CodeBuf.with_capacity(32) catch { assert_msg(false, "code"); return }
    defer code.destroy()
    code.call_sym(imp_sym)
    code.ret()
    let _ = unit.define_func("fn_ok", true, 0, code.pos())
    unit.text.append_bytes(code.buf) catch { assert_msg(false, "copy"); return }
    for i in 0..code.relocs.len() {
        unit.text_relocs.push(code.relocs.index_get(i))
    }

    let ok_img = lower_obj_to_hotpatch_image(
        unit, Target.X86_64Linux, "fn_ok", 0x1, 0x2, 100, 1024, allow
    ) catch { assert_msg(false, "base valid img"); return }
    defer ok_img.destroy()

    // [P1-02] Out-of-bounds entry offset & export offset rejected.
    let mut bad_entry = ok_img
    bad_entry.entry_offset = 6
    let _ = bad_entry.seal_digest()
    assert(validate_hotpatch_image(bad_entry, allow).is_err())
    assert(relocate_hotpatch_image(bad_entry, 0x10000000, allow).is_err())

    let orig_exp = ok_img.exports.index_get(0)
    let mut bad_exp = ok_img
    bad_exp.exports.index_set(0, HotpatchExport { name: "fn_ok", text_offset: 99, abi_signature: 1 })
    let _ = bad_exp.seal_digest()
    assert(validate_hotpatch_image(bad_exp, allow).is_err())
    bad_exp.exports.index_set(0, orig_exp)

    // [P1-03] OOB TextOffset and RodataOffset reloc targets rejected during relocation.
    let mut bad_trel = ok_img
    bad_trel.relocations.push(HotpatchReloc {
        section: HotpatchSection.Text, offset: 1, kind: RelocationKind.Rel32,
        target: HotpatchRelocTarget.TextOffset(6), addend: 0,
    })
    let _ = bad_trel.seal_digest()
    assert(relocate_hotpatch_image(bad_trel, 0x10000000, allow).is_err())
    let _ = bad_trel.relocations.pop()

    let mut bad_rrel = ok_img
    bad_rrel.relocations.push(HotpatchReloc {
        section: HotpatchSection.Text, offset: 1, kind: RelocationKind.Rel32,
        target: HotpatchRelocTarget.RodataOffset(0), addend: 0,
    })
    let _ = bad_rrel.seal_digest()
    assert(relocate_hotpatch_image(bad_rrel, 0x10000000, allow).is_err())
    let _ = bad_rrel.relocations.pop()

    // [P1-04] Addend INT64_MAX - 4 (9223372036854775803) accepted; INT64_MAX - 3 rejected!
    let add_ok_unit = ObjUnit.create() catch { assert_msg(false, "add_ok"); return }
    defer add_ok_unit.destroy()
    let s_ok = add_ok_unit.intern_sym("host_ok")
    let _ = add_ok_unit.define_func("fn_a", true, 0, 6)
    add_ok_unit.text.append_bytes(code.buf) catch { assert_msg(false, "copy"); return }
    add_ok_unit.text_relocs.push(ObjRelocEntry {
        offset: 1, sym_id: s_ok, kind: ObjRelocKind.X64Pc32, addend: 9223372036854775803,
    })
    let add_ok_res = lower_obj_to_hotpatch_image(
        add_ok_unit, Target.X86_64Linux, "fn_a", 0x1, 0x2, 100, 1024, allow
    )
    assert(add_ok_res.is_ok())
    match add_ok_res { Ok(i_ok) => i_ok.destroy(), Err(_) => {} }

    let add_ov_unit = ObjUnit.create() catch { assert_msg(false, "add_ov"); return }
    defer add_ov_unit.destroy()
    let s_ov = add_ov_unit.intern_sym("host_ok")
    let _ = add_ov_unit.define_func("fn_b", true, 0, 6)
    add_ov_unit.text.append_bytes(code.buf) catch { assert_msg(false, "copy"); return }
    add_ov_unit.text_relocs.push(ObjRelocEntry {
        offset: 1, sym_id: s_ov, kind: ObjRelocKind.X64Pc32, addend: 9223372036854775804,
    })
    assert(lower_obj_to_hotpatch_image(
        add_ov_unit, Target.X86_64Linux, "fn_b", 0x1, 0x2, 100, 1024, allow
    ).is_err())

    // [P1-03] Negative reloc offset rejected cleanly.
    let neg_rel_unit = ObjUnit.create() catch { assert_msg(false, "neg_rel"); return }
    defer neg_rel_unit.destroy()
    let _ = neg_rel_unit.define_func("fn_n", true, 0, 6)
    neg_rel_unit.text.append_bytes(code.buf) catch { assert_msg(false, "copy"); return }
    neg_rel_unit.text_relocs.push(ObjRelocEntry {
        offset: -1, sym_id: 0, kind: ObjRelocKind.X64Rel32, addend: -4,
    })
    assert(lower_obj_to_hotpatch_image(
        neg_rel_unit, Target.X86_64Linux, "fn_n", 0x1, 0x2, 100, 1024, allow
    ).is_err())

    // [P1-05] Reversed, negative-frame, overflowing-frame, OOB, and overlapping unwind records rejected.
    let uw_unit = ObjUnit.create() catch { assert_msg(false, "uw"); return }
    defer uw_unit.destroy()
    let _ = uw_unit.define_func("fn_u", true, 0, 6)
    uw_unit.text.append_bytes(code.buf) catch { assert_msg(false, "copy"); return }
    // Reversed
    uw_unit.unwind_infos.push(ObjUnwindInfo {
        func_sym_id: 0, begin_offset: 4, end_offset: 2, prolog_size: 0, frame_bytes: 16,
        saved_gpr_mask: 0, saved_xmm_mask: 0, uses_frame_ptr: false, frame_reg: 0,
        frame_offset: 0, uses_chkstk: false, ops_start: 0, ops_len: 0,
    })
    assert(lower_obj_to_hotpatch_image(uw_unit, Target.X86_64Linux, "fn_u", 1, 2, 100, 1024, allow).is_err())
    uw_unit.unwind_infos.clear()
    // Negative frame_bytes
    uw_unit.unwind_infos.push(ObjUnwindInfo {
        func_sym_id: 0, begin_offset: 0, end_offset: 4, prolog_size: 0, frame_bytes: -8,
        saved_gpr_mask: 0, saved_xmm_mask: 0, uses_frame_ptr: false, frame_reg: 0,
        frame_offset: 0, uses_chkstk: false, ops_start: 0, ops_len: 0,
    })
    assert(lower_obj_to_hotpatch_image(uw_unit, Target.X86_64Linux, "fn_u", 1, 2, 100, 1024, allow).is_err())
    uw_unit.unwind_infos.clear()
    // Overflowing frame_bytes alignment
    uw_unit.unwind_infos.push(ObjUnwindInfo {
        func_sym_id: 0, begin_offset: 0, end_offset: 4, prolog_size: 0, frame_bytes: 9223372036854775805,
        saved_gpr_mask: 0, saved_xmm_mask: 0, uses_frame_ptr: false, frame_reg: 0,
        frame_offset: 0, uses_chkstk: false, ops_start: 0, ops_len: 0,
    })
    assert(lower_obj_to_hotpatch_image(uw_unit, Target.X86_64Linux, "fn_u", 1, 2, 100, 1024, allow).is_err())
    uw_unit.unwind_infos.clear()
    // Past text.len()
    uw_unit.unwind_infos.push(ObjUnwindInfo {
        func_sym_id: 0, begin_offset: 0, end_offset: 7, prolog_size: 0, frame_bytes: 16,
        saved_gpr_mask: 0, saved_xmm_mask: 0, uses_frame_ptr: false, frame_reg: 0,
        frame_offset: 0, uses_chkstk: false, ops_start: 0, ops_len: 0,
    })
    assert(lower_obj_to_hotpatch_image(uw_unit, Target.X86_64Linux, "fn_u", 1, 2, 100, 1024, allow).is_err())
    uw_unit.unwind_infos.clear()
    // Overlapping intervals
    uw_unit.unwind_infos.push(ObjUnwindInfo {
        func_sym_id: 0, begin_offset: 0, end_offset: 4, prolog_size: 0, frame_bytes: 16,
        saved_gpr_mask: 0, saved_xmm_mask: 0, uses_frame_ptr: false, frame_reg: 0,
        frame_offset: 0, uses_chkstk: false, ops_start: 0, ops_len: 0,
    })
    uw_unit.unwind_infos.push(ObjUnwindInfo {
        func_sym_id: 0, begin_offset: 2, end_offset: 6, prolog_size: 0, frame_bytes: 16,
        saved_gpr_mask: 0, saved_xmm_mask: 0, uses_frame_ptr: false, frame_reg: 0,
        frame_offset: 0, uses_chkstk: false, ops_start: 0, ops_len: 0,
    })
    assert(lower_obj_to_hotpatch_image(uw_unit, Target.X86_64Linux, "fn_u", 1, 2, 100, 1024, allow).is_err())

    // [P1-06] Duplicate and unreferenced unallowlisted / mismatched imports rejected.
    let mut dup_imp = ok_img
    dup_imp.imports.push(HotpatchImport {
        id: 99, name: "host_ok", kind: HotpatchImportKind.PureHelper, abi_signature: 0x42,
    })
    let _ = dup_imp.seal_digest()
    assert(validate_hotpatch_image(dup_imp, allow).is_err())
    let _ = dup_imp.imports.pop()

    let mut unref_imp = ok_img
    unref_imp.imports.push(HotpatchImport {
        id: 100, name: "forbidden_unreferenced", kind: HotpatchImportKind.HostService, abi_signature: 1,
    })
    let _ = unref_imp.seal_digest()
    assert(validate_hotpatch_image(unref_imp, allow).is_err())
    let _ = unref_imp.imports.pop()

    // [R2] Internal text symbol at text.len() and rodata symbol at rodata.len() (empty rodata offset 0) rejected.
    let mut bad_tsym = ok_img
    bad_tsym.symbols.push(HotpatchSymbol {
        id: 201, name: "sym_at_text_end", section: HotpatchSection.Text, offset: 6,
    })
    let _ = bad_tsym.seal_digest()
    assert(validate_hotpatch_image(bad_tsym, allow).is_err())
    assert(relocate_hotpatch_image(bad_tsym, 0x10000000, allow).is_err())
    let _ = bad_tsym.symbols.pop()

    let mut bad_rsym = ok_img
    bad_rsym.symbols.push(HotpatchSymbol {
        id: 202, name: "sym_in_empty_rodata", section: HotpatchSection.Rodata, offset: 0,
    })
    let _ = bad_rsym.seal_digest()
    assert(validate_hotpatch_image(bad_rsym, allow).is_err())
    assert(relocate_hotpatch_image(bad_rsym, 0x10000000, allow).is_err())
    let _ = bad_rsym.symbols.pop()

    // [P1-02] AArch64 misaligned entry_offset rejected.
    let a64_u = ObjUnit.create() catch { assert_msg(false, "a64_u"); return }
    defer a64_u.destroy()
    let _ = a64_u.define_func("bad_align", true, 2, 4)
    push_u32_le(a64_u.text, a64_enc_ret())
    push_u32_le(a64_u.text, a64_enc_ret())
    assert(lower_obj_to_hotpatch_image(a64_u, Target.AArch64Darwin, "bad_align", 1, 2, 100, 1024, allow).is_err())
}

@test("U6 AArch64 DirectHotpatchImage matches deterministic digest contract")
fn test_u6_a64_hotpatch_digest() -> void {
    // Emit the EXACT 24-byte LR-preserving AArch64 image that Part B links & executes live!
    let unit = ObjUnit.create() catch { assert_msg(false, "unit"); return }
    defer unit.destroy()
    let _ = unit.define_func("entry_a64", true, 0, 16)
    let helper_id = unit.define_func("helper_a64", false, 16, 8)
    let stp = a64_enc_stp_pre(X29, X30, SP, -16) catch { assert_msg(false, "stp"); return }
    let ldp = a64_enc_ldp_post(X29, X30, SP, 16) catch { assert_msg(false, "ldp"); return }
    let doubled = a64_enc_add(X0, X0, X0) catch { assert_msg(false, "add"); return }
    // Offset 0: stp x29, x30, [sp, #-16]!
    // Offset 4: bl helper_a64
    // Offset 8: ldp x29, x30, [sp], #16
    // Offset 12: ret
    // Offset 16: add x0, x0, x0
    // Offset 20: ret
    push_u32_le(unit.text, stp)
    push_u32_le(unit.text, a64_enc_bl_placeholder())
    push_u32_le(unit.text, ldp)
    push_u32_le(unit.text, a64_enc_ret())
    push_u32_le(unit.text, doubled)
    push_u32_le(unit.text, a64_enc_ret())
    unit.text_relocs.push(ObjRelocEntry {
        offset: 4, sym_id: helper_id, kind: ObjRelocKind.Arm64Branch26, addend: 0,
    })

    let allow = DirectHostImportTable.create()
    defer allow.destroy()
    let img = lower_obj_to_hotpatch_image(
        unit, Target.AArch64Darwin, "entry_a64", 0x77, 0x1234, 5000, 8192, allow
    ) catch { assert_msg(false, "lower a64"); return }
    defer img.destroy()

    let base: u64 = 0x20000000
    let reloc = relocate_hotpatch_image(img, base, allow) catch { assert_msg(false, "reloc a64"); return }
    defer reloc.drop()
    // BL at offset 4 -> target 16 -> delta +12 bytes -> imm26 = 3 -> 0x94000003
    assert_eq(read_u32_le(reloc, 4), 0x94000003)
    println("U6_A64_DIGEST=" + fmt_u64(img.integrity_digest))

    // Mutable .data section MUST be rejected fail-closed.
    unit.data.push_byte(1) catch {}
    assert(lower_obj_to_hotpatch_image(
        unit, Target.AArch64Darwin, "entry_a64", 0x77, 0x1234, 5000, 8192, allow
    ).is_err())
}
'''
        with tempfile.TemporaryDirectory(prefix="kova-u6-hp-") as td:
            td_p = Path(td)
            ta = td_p / "test_u6_hotpatch_a.kova"
            ta.write_text(part_a, encoding="utf-8")
            proc_a = subprocess.run(
                [kova, "test", str(ta)],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc_a.returncode, 0, f"Part A failed:\n{proc_a.stdout}\n{proc_a.stderr}")
            m = re.search(r"U6_A64_DIGEST=(\d+)", proc_a.stdout)
            self.assertIsNotNone(m, f"missing U6_A64_DIGEST in:\n{proc_a.stdout}")
            digest_a = m.group(1)

            # Part B: Standalone `packages/kova_isa` L3 consumer verifying EXACT cross-layer digest
            # parity with Part A + live W^X execution on macOS ARM64 + lease retirement!
            if platform.system() == "Darwin" and platform.machine() == "arm64":
                pkg = td_p / "pkg"
                shutil.copytree(ROOT / "packages/kova_isa", pkg)
                part_b = f'''
package tests.u6_live_wx

import x.isa.{{
    ExecArena, ExecImage, ImageRelocTarget, ImageSection, LinkPolicy,
    RelocLinker, RelocationKind, RetireOutcome, SymbolAllowlist, Target,
    SP, X0, X29, X30,
    a64_enc_add, a64_enc_bl_placeholder, a64_enc_ldp_post, a64_enc_ret,
    a64_enc_stp_pre,
}}

fn push_u32_le(mut out: []mut u8, off: i64, w: u32) -> void {{
    out[off] = (w & 255) as u8
    out[off + 1] = ((w >> 8) & 255) as u8
    out[off + 2] = ((w >> 16) & 255) as u8
    out[off + 3] = ((w >> 24) & 255) as u8
}}

@test("U6 live ARM64 W^X: exact DirectHotpatchImage digest matches ExecImage executed via RelocLinker")
fn test_u6_live_wx_exec() -> void {{
    // Reconstruct the EXACT 24-byte LR-preserving image emitted by Part A and
    // assert digest parity on the EXACT image passed into link_and_publish!
    let mut exec_text: [u8; 24] = [0; 24]
    let stp = a64_enc_stp_pre(X29, X30, SP, -16) catch {{ assert_msg(false, "stp"); return }}
    let ldp = a64_enc_ldp_post(X29, X30, SP, 16) catch {{ assert_msg(false, "ldp"); return }}
    let doubled = a64_enc_add(X0, X0, X0) catch {{ assert_msg(false, "add"); return }}
    push_u32_le(exec_text, 0, stp)
    push_u32_le(exec_text, 4, a64_enc_bl_placeholder())
    push_u32_le(exec_text, 8, ldp)
    push_u32_le(exec_text, 12, a64_enc_ret())
    push_u32_le(exec_text, 16, doubled)
    push_u32_le(exec_text, 20, a64_enc_ret())

    let mut exec_img = ExecImage.new(Target.AArch64Darwin, 0, 0x1234)
    assert(exec_img.set_text(exec_text).is_ok())
    assert(exec_img.add_symbol(0, "entry_a64", ImageSection.Text, 0).is_ok())
    assert(exec_img.add_symbol(1, "helper_a64", ImageSection.Text, 16).is_ok())
    assert(exec_img.add_reloc(ImageSection.Text, 4, RelocationKind.B26, ImageRelocTarget.InternalSymbol(1), 0).is_ok())
    assert(exec_img.add_export("entry_a64", 0, 0x77).is_ok())
    assert_eq(exec_img.seal_digest(), {digest_a})

    let arena = ExecArena.new(65536) catch {{ assert_msg(false, "arena"); return }}
    let mut slab = arena.alloc_slab(65536) catch {{ assert_msg(false, "slab"); return }}
    let allow = SymbolAllowlist.new()
    let linker = RelocLinker.new(LinkPolicy.fail_closed_default())
    let mut lease = linker.link_and_publish(slab, exec_img, allow) catch {{ assert_msg(false, "link_and_publish"); return }}
    assert_eq(lease.digest(), {digest_a})
    assert_eq(lease.call1_i64(21), 42)
    assert_eq(lease.call1_i64(100), 200)
    match lease.retire(slab) {{
        Ok(outcome) => assert(outcome == RetireOutcome.Deferred),
        Err(_) => assert_msg(false, "retire"),
    }}
    lease.drain()
}}
'''
                tb = pkg / "tests" / "u6_live_wx_test.kova"
                tb.write_text(part_b, encoding="utf-8")
                proc_b = subprocess.run(
                    [kova, "test", "tests/u6_live_wx_test.kova"],
                    cwd=str(pkg),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(proc_b.returncode, 0, f"Part B failed:\n{proc_b.stdout}\n{proc_b.stderr}")


if __name__ == "__main__":
    unittest.main()
