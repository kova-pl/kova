#!/usr/bin/env python3
"""KOV-1871: Ghost erasure, non-interference, layout/drop/binary parity, and CGU reuse tests."""

from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""


def find_kova_bin() -> Path:
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for rel in (
        "build/local-dev/kova",
        "build/macos-arm64-release/stage1-bin/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/stage1-bin/kova",
        "build/linux-x64-release/kova",
        "build/windows-x64-release/kova.exe",
        "build/kova",
        "build/kova.exe",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand
    raise FileNotFoundError("Could not locate compiled `kova` binary; set KOVA_BIN")


def find_z3_bin() -> str | None:
    z3_env = os.environ.get("Z3_BIN")
    if z3_env and shutil.which(z3_env):
        return shutil.which(z3_env)
    return shutil.which("z3")


def find_objdump_bin() -> str | None:
    llvm_dir = os.environ.get("KOVA_TEST_LLVM_BIN")
    if llvm_dir:
        for name in ("llvm-objdump", "llvm-objdump.exe"):
            cand = Path(llvm_dir) / name
            if cand.is_file():
                return str(cand)
    for name in ("llvm-objdump", "objdump"):
        found = shutil.which(name)
        if found:
            return found
    return None


def parse_zero_kir_trace(stderr: str) -> dict[str, str]:
    for line in stderr.splitlines():
        if line.startswith("[zero-kir] "):
            out: dict[str, str] = {}
            for tok in line[len("[zero-kir] "):].split():
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    out[k] = v
            return out
    return {}


def parse_cbpir_sections(blob: bytes) -> list[tuple[int, int, int, int]]:
    assert len(blob) >= 64 + 14 * 24, f"CBPIR blob too small: {len(blob)}"
    magic, version = struct.unpack_from("<4sH", blob, 0)
    assert magic == b"CBPR" and version == 1, (magic, version)
    return [struct.unpack_from("<IIQQ", blob, 64 + idx * 24) for idx in range(14)]


def strip_llvm_debug_metadata(ir_text: str) -> list[str]:
    """Strip debug-only LLVM metadata lines/annotations while preserving all runtime IR."""
    out: list[str] = []
    for line in ir_text.splitlines():
        s = line.strip()
        if s.startswith("; ModuleID =") or s.startswith("source_filename ="):
            continue
        if re.match(r"^!\d+\s*=\s*(distinct\s+)?!DI", s) or s.startswith("!llvm.dbg.cu") or s.startswith("!llvm.module.flags"):
            continue
        if "call void @llvm.dbg." in s or "#dbg_" in s:
            continue
        cleaned = re.sub(r",\s*!dbg\s+!\d+", "", line)
        out.append(cleaned)
    return out


def extract_text_disasm(objdump_bin: str, obj_path: Path) -> str:
    res = subprocess.run(
        [objdump_bin, "-d", str(obj_path)],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
    )
    assert res.returncode == 0, f"objdump failed: {res.stderr}"
    lines = []
    for line in res.stdout.splitlines():
        if str(obj_path) in line or "file format" in line:
            continue
        lines.append(line)
    return "\n".join(lines).strip()


# ── Paired Fixtures Covering All 5 KOV-1871 Cases ─────────────────────────────

CASE1_PLAIN = """package kov1871_c1
@repr(.c)
pub struct CLayout {
    pub tag: u8,
    pub cap: u64,
    pub count: u32,
}
@repr(.transparent)
pub struct Wrap {
    pub inner: u64,
}
pub struct DefaultLayout {
    pub a: u64,
    pub b: u32,
    pub c: u64,
}
pub fn main() -> i64 {
    let sc = builtin.size_of[CLayout]()
    let ac = builtin.align_of[CLayout]()
    let oc_tag = builtin.offset_of[CLayout](tag)
    let oc_cap = builtin.offset_of[CLayout](cap)
    let oc_cnt = builtin.offset_of[CLayout](count)
    let sw = builtin.size_of[Wrap]()
    let aw = builtin.align_of[Wrap]()
    let ow = builtin.offset_of[Wrap](inner)
    let sd = builtin.size_of[DefaultLayout]()
    let ad = builtin.align_of[DefaultLayout]()
    let od_a = builtin.offset_of[DefaultLayout](a)
    let od_b = builtin.offset_of[DefaultLayout](b)
    let od_c = builtin.offset_of[DefaultLayout](c)
    println(f"C:{sc},{ac},{oc_tag},{oc_cap},{oc_cnt}")
    println(f"W:{sw},{aw},{ow}")
    println(f"D:{sd},{ad},{od_a},{od_b},{od_c}")
    let x = CLayout { tag: 7, cap: 64, count: 3 }
    let w = Wrap { inner: 99 }
    let d = DefaultLayout { a: 1, b: 2, c: 3 }
    return builtin.to[i64](x.tag) + builtin.lossy_to[i64](x.cap) + builtin.to[i64](x.count) + builtin.lossy_to[i64](w.inner) + builtin.lossy_to[i64](d.a + d.c) - 177
}
"""

CASE1_GHOST = """package kov1871_c1
import std.contracts.axioms.{GhostMap, GhostSet, PointsToBytes}
@repr(.c)
pub struct CLayout {
    @ghost pub g_head: GhostSet[u64],
    pub tag: u8,
    @ghost pub g_mid: GhostMap[u64, u64],
    pub cap: u64,
    @ghost pub g_perm: PointsToBytes,
    pub count: u32,
    @ghost pub g_tail: i64,
}
@repr(.transparent)
pub struct Wrap {
    @ghost pub g_tag: GhostSet[u64],
    pub inner: u64,
}
pub struct DefaultLayout {
    @ghost pub g0: i64,
    pub a: u64,
    @ghost pub g1: GhostSet[u64],
    pub b: u32,
    pub c: u64,
    @ghost pub g2: GhostMap[u64, i64],
}
pub fn main() -> i64 {
    let sc = builtin.size_of[CLayout]()
    let ac = builtin.align_of[CLayout]()
    let oc_tag = builtin.offset_of[CLayout](tag)
    let oc_cap = builtin.offset_of[CLayout](cap)
    let oc_cnt = builtin.offset_of[CLayout](count)
    let sw = builtin.size_of[Wrap]()
    let aw = builtin.align_of[Wrap]()
    let ow = builtin.offset_of[Wrap](inner)
    let sd = builtin.size_of[DefaultLayout]()
    let ad = builtin.align_of[DefaultLayout]()
    let od_a = builtin.offset_of[DefaultLayout](a)
    let od_b = builtin.offset_of[DefaultLayout](b)
    let od_c = builtin.offset_of[DefaultLayout](c)
    println(f"C:{sc},{ac},{oc_tag},{oc_cap},{oc_cnt}")
    println(f"W:{sw},{aw},{ow}")
    println(f"D:{sd},{ad},{od_a},{od_b},{od_c}")
    let x = CLayout {
        g_head: GhostSet[u64].empty(),
        tag: 7,
        g_mid: GhostMap[u64, u64].empty(0),
        cap: 64,
        g_perm: PointsToBytes { addr: 4096, len: 64, align: 8, alive: true, init: true },
        count: 3,
        g_tail: 123,
    }
    let w = Wrap { g_tag: GhostSet[u64].empty(), inner: 99 }
    let d = DefaultLayout { g0: 1, a: 1, g1: GhostSet[u64].empty(), b: 2, c: 3, g2: GhostMap[u64, i64].empty(0) }
    return builtin.to[i64](x.tag) + builtin.lossy_to[i64](x.cap) + builtin.to[i64](x.count) + builtin.lossy_to[i64](w.inner) + builtin.lossy_to[i64](d.a + d.c) - 177
}
"""

CASE2_PLAIN = """package kov1871_c2
pub fn accumulate(n: i64) -> i64 {
    let mut sum: i64 = 0
    let mut i: i64 = 0
    while i < n {
        sum = sum + i
        i = i + 1
    }
    let final_val = sum + 1
    return final_val
}
pub fn main() -> i64 {
    return accumulate(10) - 46
}
"""

CASE2_GHOST = """package kov1871_c2
import std.contracts.axioms.{GhostSet}
pub fn accumulate(n: i64) -> i64 {
    @ghost let mut seen = GhostSet[i64].empty()
    @ghost let limit: i64 = n
    let mut sum: i64 = 0
    @ghost let mut ghost_acc: i64 = 0
    let mut i: i64 = 0
    while i < n {
        sum = sum + i
        ghost {
            seen = seen.insert(i)
            ghost_acc = ghost_acc + i
            let _check: bool = ghost_acc == sum && i < limit
        }
        i = i + 1
    }
    @ghost let witness = (sum, seen)
    let final_val = sum + 1
    ghost {
        let _ok = witness.0 == sum
    }
    return final_val
}
pub fn main() -> i64 {
    return accumulate(10) - 46
}
"""

CASE3_PLAIN = """package kov1871_c3
pub fn maybe_value(flag: bool, x: i64) -> Option[i64] {
    if flag {
        return Some(x + 1)
    }
    return None
}
pub fn main() -> i64 {
    let a = match maybe_value(true, 41) { Some(v) => v, None => 0 }
    let b = match maybe_value(false, 99) { Some(v) => v, None => 0 }
    return (a + b) - 42
}
"""

CASE3_GHOST = """package kov1871_c3
import std.contracts.axioms.{GhostSet}
@ghost pub struct GhostNote { pub tag: i64 }
@ghost @pure @no_suspend
pub fn ghost_first_helper(x: i64) -> GhostSet[u64] {
    return GhostSet[u64].empty().insert(builtin.bitcast[u64](x))
}
@ghost @pure @no_suspend
pub fn ghost_compound_lemma(x: i64) -> (i64, bool) {
    let c = |v: i64| -> bool { return v >= 0 }
    return (x + 1, c(x))
}
@ghost @pure @no_suspend
pub fn ghost_note_check(n: GhostNote) -> bool {
    return n.tag >= 0
}
pub fn maybe_value(flag: bool, x: i64) -> Option[i64] {
    ghost {
        let _s = ghost_first_helper(x)
        let _pair = ghost_compound_lemma(x)
        let _ok = ghost_note_check(GhostNote { tag: x })
    }
    if flag {
        return Some(x + 1)
    }
    return None
}
pub fn main() -> i64 {
    let a = match maybe_value(true, 41) { Some(v) => v, None => 0 }
    let b = match maybe_value(false, 99) { Some(v) => v, None => 0 }
    return (a + b) - 42
}
"""

CASE4_PLAIN = """package kov1871_c4
pub struct Bounded {
    pub x: i64,
    pub max: i64,
}
pub fn step(b: Bounded) -> i64 {
    return b.x + 1
}
pub fn touch(b: Bounded) -> void {
    let _ = b.x
}
pub fn main() -> i64 {
    let b = Bounded { x: 4, max: 100 }
    touch(b)
    return step(b) - 5
}
"""

CASE4_GHOST = """package kov1871_c4
import std.contracts.axioms.{GhostSet}
@invariant(self.x >= 0 && self.x <= self.max)
pub struct Bounded {
    @ghost pub history: GhostSet[i64],
    pub x: i64,
    pub max: i64,
}
@requires(b.x >= 0 && b.x < b.max && b.max <= 1000)
@ensures(res => res == b.x + 1 && res <= b.max)
@trusted_premise(b.max <= 1000, reason: "caller bounded max")
pub fn step(b: Bounded) -> i64 {
    unsafe {
        @trusted_premise(b.x >= 0 && b.x < b.max, reason: "invariant holds on entry")
    }
    ghost {
        let _ = b.history.insert(b.x)
    }
    return b.x + 1
}
@ensures(true)
@ensures(b.history.insert(b.x).contains(b.x))
pub fn touch(b: Bounded) -> void {
    let _ = b.x
}
pub fn main() -> i64 {
    let b = Bounded { history: GhostSet[i64].empty(), x: 4, max: 100 }
    touch(b)
    return step(b) - 5
}
"""

CASE5_PLAIN = """package kov1871_c5
@unique
pub struct Tracked {
    pub id: i64,
}
impl Drop for Tracked {
    fn drop(move self) -> void {
        println(f"drop:{self.id}")
    }
}
pub struct Holder {
    pub a: Tracked,
    pub b: Tracked,
    pub opt: Option[Tracked],
}
fn consume(move t: Tracked) -> void {
    let _ = t
}
pub fn exercise() -> i64 {
    let mut sum: i64 = 0
    {
        let h = Holder { a: Tracked { id: 1 }, b: Tracked { id: 2 }, opt: Some(Tracked { id: 3 }) }
        let Holder { a, .. } = h
        sum = sum + a.id
        consume(move a)
    }
    {
        let mut h = Holder { a: Tracked { id: 10 }, b: Tracked { id: 20 }, opt: Some(Tracked { id: 30 }) }
        let moved_b = move h.b
        sum = sum + moved_b.id
        consume(move moved_b)
        if let Some(move o) = move h.opt {
            sum = sum + o.id
            consume(move o)
        }
        h.a = Tracked { id: 11 }
        h.b = Tracked { id: 21 }
        h.opt = Some(Tracked { id: 31 })
    }
    {
        let mut h = Holder { a: Tracked { id: 40 }, b: Tracked { id: 50 }, opt: None }
        consume(move h.b)
        h = Holder { a: Tracked { id: 41 }, b: Tracked { id: 51 }, opt: Some(Tracked { id: 61 }) }
        sum = sum + h.a.id
    }
    return sum
}
pub fn main() -> i64 {
    let total = exercise()
    return total - 92
}
"""

CASE5_GHOST = """package kov1871_c5
import std.contracts.axioms.{GhostMap, GhostSet}
@unique
pub struct Tracked {
    @ghost pub origin: i64,
    pub id: i64,
}
impl Drop for Tracked {
    fn drop(move self) -> void {
        println(f"drop:{self.id}")
    }
}
pub struct Holder {
    @ghost pub live_ids: GhostSet[i64],
    pub a: Tracked,
    @ghost pub tags: GhostMap[i64, i64],
    pub b: Tracked,
    pub opt: Option[Tracked],
    @ghost pub epoch: u64,
}
@ghost @pure @no_suspend
pub fn ghost_holder_ok(h: Holder) -> bool {
    return h.epoch >= 0
}
fn consume(move t: Tracked) -> void {
    let _ = t
}
pub fn exercise() -> i64 {
    @ghost let mut ghost_sum: i64 = 0
    let mut sum: i64 = 0
    {
        @ghost let g_pre = GhostSet[i64].empty().insert(1).insert(2).insert(3)
        let h = Holder {
            live_ids: g_pre,
            a: Tracked { origin: 1, id: 1 },
            tags: GhostMap[i64, i64].empty(0),
            b: Tracked { origin: 2, id: 2 },
            opt: Some(Tracked { origin: 3, id: 3 }),
            epoch: 1,
        }
        ghost { let _ = ghost_holder_ok(h) }
        let Holder { a, .. } = h
        sum = sum + a.id
        ghost { ghost_sum = ghost_sum + a.id }
        consume(move a)
    }
    {
        let mut h = Holder {
            live_ids: GhostSet[i64].empty(),
            a: Tracked { origin: 10, id: 10 },
            tags: GhostMap[i64, i64].empty(0),
            b: Tracked { origin: 20, id: 20 },
            opt: Some(Tracked { origin: 30, id: 30 }),
            epoch: 2,
        }
        let moved_b = move h.b
        sum = sum + moved_b.id
        ghost { h.live_ids = h.live_ids.remove(20) }
        consume(move moved_b)
        if let Some(move o) = move h.opt {
            sum = sum + o.id
            consume(move o)
        }
        h.a = Tracked { origin: 11, id: 11 }
        h.b = Tracked { origin: 21, id: 21 }
        h.opt = Some(Tracked { origin: 31, id: 31 })
        ghost { h.epoch = 3 }
    }
    {
        @ghost let note: (i64, bool) = (40, true)
        let mut h = Holder {
            live_ids: GhostSet[i64].empty(),
            a: Tracked { origin: 40, id: 40 },
            tags: GhostMap[i64, i64].empty(0),
            b: Tracked { origin: 50, id: 50 },
            opt: None,
            epoch: 4,
        }
        consume(move h.b)
        h = Holder {
            live_ids: GhostSet[i64].empty(),
            a: Tracked { origin: 41, id: 41 },
            tags: GhostMap[i64, i64].empty(0),
            b: Tracked { origin: 51, id: 51 },
            opt: Some(Tracked { origin: 61, id: 61 }),
            epoch: 5,
        }
        sum = sum + h.a.id
        ghost { let _ = note.0 + h.a.origin }
    }
    return sum
}
pub fn main() -> i64 {
    let total = exercise()
    return total - 92
}
"""

ALL_PAIRED_CASES = (
    ("case1_ghost_struct_fields", CASE1_PLAIN, CASE1_GHOST),
    ("case2_ghost_locals", CASE2_PLAIN, CASE2_GHOST),
    ("case3_ghost_helpers", CASE3_PLAIN, CASE3_GHOST),
    ("case4_contracts_trusted_premise", CASE4_PLAIN, CASE4_GHOST),
    ("case5_partial_moves_unique_drop", CASE5_PLAIN, CASE5_GHOST),
)


class TestVerifyGhostErasureKov1871(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.objdump = find_objdump_bin()

    def run_kova(
        self,
        args: list[str],
        *,
        env_override: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KEEL_", "KOVA_"))}
        env.update(
            KOVA_SOURCE_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
            KOVA_ZERO_KIR="1",
            KOVA_ZERO_KIR_TRACE="1",
        )
        if env_override:
            env.update(env_override)
        return subprocess.run(
            [str(self.kova), *args],
            cwd=cwd or ROOT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )

    def test_01_noninterference_rejects_every_ghost_channel(self) -> None:
        """All runtime-from-ghost read/branch/call/optic/ctor channels & reverse mutations fail with E0988."""
        bad_cases = [
            (
                "if_branch_on_ghost_local",
                "package ni1\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    @ghost let cond: bool = x > 0\n"
                "    if cond { return 1 } else { return 2 }\n"
                "}\n",
            ),
            (
                "if_branch_on_ghost_field",
                "package ni2\n"
                "pub struct S { pub x: i64, @ghost pub flag: bool }\n"
                "pub fn f(s: S) -> i64 { if s.flag { return s.x } else { return 0 } }\n",
            ),
            (
                "while_cond_on_ghost_local",
                "package ni3\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    @ghost let mut keep: bool = x > 0\n"
                "    while keep { return 1 }\n"
                "    return 0\n"
                "}\n",
            ),
            (
                "return_ghost_local",
                "package ni4\n"
                "pub fn f(x: i64) -> i64 { @ghost let g = x + 1; return g }\n",
            ),
            (
                "return_ghost_field",
                "package ni5\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f(s: S) -> i64 { return s.g }\n",
            ),
            (
                "arithmetic_mixing_runtime_and_ghost",
                "package ni6\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f(s: S) -> i64 { return s.x + s.g }\n",
            ),
            (
                "pass_ghost_local_to_runtime_side_effect_fn",
                "package ni7\n"
                "fn sink(v: i64) -> void { println(f\"{v}\") }\n"
                "pub fn f(x: i64) -> i64 { @ghost let g = x + 1; sink(g); return x }\n",
            ),
            (
                "pass_ghost_field_to_runtime_fn",
                "package ni8\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "fn sink(v: i64) -> void { println(f\"{v}\") }\n"
                "pub fn f(s: S) -> i64 { sink(s.g); return s.x }\n",
            ),
            (
                "match_on_ghost_local",
                "package ni9\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    @ghost let g = x\n"
                "    return match g { 0 => 1, _ => 2 }\n"
                "}\n",
            ),
            (
                "match_destructure_ghost_field",
                "package ni10\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f(s: S) -> i64 { return match s { S { g, .. } => g } }\n",
            ),
            (
                "call_ghost_helper_fn_in_runtime",
                "package ni11\n"
                "@ghost pub fn g_helper(x: i64) -> i64 { return x + 1 }\n"
                "pub fn f(x: i64) -> i64 { return g_helper(x) }\n",
            ),
            (
                "call_ghost_method_in_runtime",
                "package ni12\n"
                "pub struct S { pub x: i64 }\n"
                "impl S { @ghost pub fn g_meth(self) -> i64 { return self.x } }\n"
                "pub fn f(s: S) -> i64 { return s.g_meth() }\n",
            ),
            (
                "field_projection_optic_on_ghost_field",
                "package ni13\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f(s: S) -> i64 { let p = field(S.g); return p.get(s) }\n",
            ),
            (
                "call_callable_ghost_field_in_runtime",
                "package ni14\n"
                "pub struct S { pub x: i64, @ghost pub cb: fn() -> i64 }\n"
                "pub fn f(s: S) -> i64 { return s.cb() }\n",
            ),
            (
                "construct_ghost_struct_in_runtime",
                "package ni15\n"
                "@ghost pub struct GBox { pub x: i64 }\n"
                "pub fn f() -> i64 { GBox { x: 1 }; return 0 }\n",
            ),
            (
                "construct_ghost_enum_unit_variant_in_runtime",
                "package ni16\n"
                "@ghost pub enum GTag { A, B(i64) }\n"
                "pub fn f() -> i64 { return match GTag.A { GTag.A => 1, GTag.B(v) => v } }\n",
            ),
            (
                "construct_ghost_enum_payload_variant_in_runtime",
                "package ni17\n"
                "@ghost pub enum GTag { A, B(i64) }\n"
                "pub fn f() -> i64 { let _ = GTag.B(7); return 0 }\n",
            ),
            (
                "builtin_offset_of_ghost_field",
                "package ni18\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f() -> i64 { return builtin.offset_of[S](g) }\n",
            ),
            (
                "builtin_size_of_ghost_type_in_runtime",
                "package ni19\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub fn f() -> i64 { return builtin.size_of[GhostSet[u64]]() }\n",
            ),
            (
                "runtime_closure_captures_ghost_local",
                "package ni20\n"
                "pub fn f(x: i64) -> i64 {\n"
                "    @ghost let g = x + 1\n"
                "    let c = || -> i64 { return g }\n"
                "    return c()\n"
                "}\n",
            ),
            (
                "runtime_closure_accepts_ghost_param",
                "package ni21\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub fn f() -> i64 {\n"
                "    let _c = |s: GhostSet[u64]| -> i64 { return 0 }\n"
                "    return 0\n"
                "}\n",
            ),
            (
                "ghost_block_mutates_runtime_field",
                "package ni22\n"
                "pub struct S { pub x: i64, @ghost pub g: i64 }\n"
                "pub fn f(mut s: S) -> i64 { ghost { s.x = 99 }; return s.x }\n",
            ),
            (
                "ghost_block_returns_early",
                "package ni23\n"
                "pub fn f(x: i64) -> i64 { ghost { return 42 }; return x }\n",
            ),
            (
                "ghost_block_calls_mutating_method_on_runtime_receiver",
                "package ni24\n"
                "pub struct S { pub x: i64 }\n"
                "impl S { pub fn bump(mut self) -> void { self.x = self.x + 1 } }\n"
                "pub fn f(mut s: S) -> i64 { ghost { s.bump() }; return s.x }\n",
            ),
            (
                "runtime_fn_param_with_ghost_fnptr",
                "package ni25\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub fn f(cb: fn(GhostSet[u64]) -> i64) -> i64 { return 0 }\n",
            ),
            (
                "runtime_struct_field_fnptr_returning_ghost",
                "package ni26\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub struct Bad { pub cb: fn() -> GhostSet[u64] }\n"
                "pub fn f() -> i64 { return 0 }\n",
            ),
            (
                "builtin_size_of_fnptr_with_ghost",
                "package ni27\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub fn f() -> i64 { return builtin.size_of[fn(GhostSet[u64]) -> i64]() }\n",
            ),
            (
                "field_projection_on_ghost_struct",
                "package ni28\n"
                "@ghost pub struct GBox { pub x: i64 }\n"
                "pub fn f() -> i64 { let _p = field(GBox.x); return 0 }\n",
            ),
            (
                "ghost_block_field_set_mutates_runtime_struct",
                "package ni29\n"
                "pub struct S { pub x: i64 }\n"
                "pub fn f(mut s: S) -> i64 {\n"
                "    let p = field(S.x)\n"
                "    ghost { p.set(s, 99) }\n"
                "    return s.x\n"
                "}\n",
            ),
            (
                "ghost_block_field_borrow_mut_on_runtime_struct",
                "package ni30\n"
                "pub struct S { pub x: i64 }\n"
                "pub fn f(mut s: S) -> i64 {\n"
                "    let p = field(S.x)\n"
                "    ghost { let _r = p.borrow_mut(s) }\n"
                "    return s.x\n"
                "}\n",
            ),
            (
                "construct_ghost_enum_named_payload_in_runtime",
                "package ni31\n"
                "@ghost pub enum G { Named { x: i64 } }\n"
                "pub fn f() -> i64 { G.Named { x: 1 }; return 0 }\n",
            ),
            (
                "construct_generic_enum_with_ghost_targ_in_runtime",
                "package ni32\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub enum BoxE[T] { Empty, Full(T) }\n"
                "pub fn f() -> i64 { BoxE[GhostSet[u64]].Empty; return 0 }\n",
            ),
            (
                "construct_generic_struct_with_ghost_targ_in_runtime",
                "package ni33\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub struct BoxS[T] { pub v: i64 }\n"
                "pub fn f() -> i64 { BoxS[GhostSet[u64]] { v: 1 }; return 0 }\n",
            ),
            (
                "instantiate_non_ghost_generic_fn_with_ghost_targ",
                "package ni34\n"
                "import std.contracts.axioms.{GhostSet}\n"
                "pub fn sz[T]() -> i64 { return builtin.size_of[T]() }\n"
                "pub fn f() -> i64 { return sz[GhostSet[u64]]() }\n",
            ),
            (
                "meta_type_name_on_ghost_struct",
                "package ni35\n"
                "@ghost pub struct GBox { pub x: i64 }\n"
                "pub fn f() -> i64 { let _ = meta.type_name[GBox](); return 0 }\n",
            ),
        ]

        with tempfile.TemporaryDirectory(prefix="kov1871-ni-") as tmp:
            for name, src in bad_cases:
                with self.subTest(channel=name):
                    p = Path(tmp) / f"{name}.kova"
                    p.write_text(src, encoding="utf-8")
                    res = self.run_kova(["check", str(p)], env_override={"KOVA_NO_CACHE": "1"})
                    self.assertNotEqual(
                        res.returncode,
                        0,
                        f"{name} MUST be rejected at compile time:\nstdout={res.stdout}\nstderr={res.stderr}",
                    )
                    self.assertIn(
                        "E0988",
                        res.stderr + res.stdout,
                        f"{name} expected E0988 diagnostic, got:\nstdout={res.stdout}\nstderr={res.stderr}",
                    )

    def test_02_layout_offsets_and_sanitize_mem_drop_parity(self) -> None:
        """Paired builds match exact size_of/align_of/offset_of and --sanitize=mem drop sequences."""
        with tempfile.TemporaryDirectory(prefix="kov1871-layout-drop-") as tmp:
            t = Path(tmp)
            # Case 1: layout & field offsets (`@repr(.c)`, `@repr(.transparent)`, default)
            p_plain = t / "c1_plain.kova"
            p_ghost = t / "c1_ghost.kova"
            p_plain.write_text(CASE1_PLAIN, encoding="utf-8")
            p_ghost.write_text(CASE1_GHOST, encoding="utf-8")
            r1 = self.run_kova(["run", "--release", str(p_plain)], env_override={"KOVA_NO_CACHE": "1"})
            r2 = self.run_kova(["run", "--release", str(p_ghost)], env_override={"KOVA_NO_CACHE": "1"})
            self.assertEqual(r1.returncode, 0, f"case1 plain failed:\n{r1.stdout}\n{r1.stderr}")
            self.assertEqual(r2.returncode, 0, f"case1 ghost failed:\n{r2.stdout}\n{r2.stderr}")
            self.assertEqual(
                r1.stdout.strip(),
                r2.stdout.strip(),
                f"Layout/offset mismatch between plain and ghost:\nplain={r1.stdout}\nghost={r2.stdout}",
            )
            self.assertIn("C:24,8,0,8,16", r2.stdout)
            self.assertIn("W:8,8,0", r2.stdout)

            # Case 4 debug run (tests void-fn mixed runtime+ghost @ensures regression!)
            c4_ghost = t / "c4_ghost.kova"
            c4_ghost.write_text(CASE4_GHOST, encoding="utf-8")
            r4_dbg = self.run_kova(["run", str(c4_ghost)], env_override={"KOVA_NO_CACHE": "1"})
            self.assertEqual(r4_dbg.returncode, 0, f"case4 debug run failed:\n{r4_dbg.stdout}\n{r4_dbg.stderr}")

            # Case 5: partial moves on @unique + Drop + Option[Tracked] + @ghost fields under --sanitize=mem
            c5_plain = t / "c5_plain.kova"
            c5_ghost = t / "c5_ghost.kova"
            c5_plain.write_text(CASE5_PLAIN, encoding="utf-8")
            c5_ghost.write_text(CASE5_GHOST, encoding="utf-8")
            s1 = self.run_kova(["run", "--sanitize=mem", str(c5_plain)], env_override={"KOVA_NO_CACHE": "1"})
            s2 = self.run_kova(["run", "--sanitize=mem", str(c5_ghost)], env_override={"KOVA_NO_CACHE": "1"})
            self.assertEqual(s1.returncode, 0, f"case5 plain --sanitize=mem failed:\n{s1.stdout}\n{s1.stderr}")
            self.assertEqual(s2.returncode, 0, f"case5 ghost --sanitize=mem failed:\n{s2.stdout}\n{s2.stderr}")
            drops_plain = [ln.strip() for ln in s1.stdout.splitlines() if ln.strip().startswith("drop:")]
            drops_ghost = [ln.strip() for ln in s2.stdout.splitlines() if ln.strip().startswith("drop:")]
            self.assertEqual(
                drops_plain,
                drops_ghost,
                f"Drop sequence diverged:\nplain={drops_plain}\nghost={drops_ghost}",
            )
            self.assertEqual(
                sorted(drops_ghost),
                sorted([
                    "drop:1", "drop:2", "drop:3",
                    "drop:10", "drop:20", "drop:30",
                    "drop:11", "drop:21", "drop:31",
                    "drop:40", "drop:50", "drop:41", "drop:51", "drop:61",
                ]),
                f"Expected exact 14 live-object drops (0 leaks, 0 double-frees), got: {drops_ghost}",
            )

    def test_03_cbpir_llvm_ir_and_object_code_parity_across_all_5_cases(self) -> None:
        """All 5 paired cases produce byte-identical semantic CBPIR, identical LLVM IR, and identical .text disassembly."""
        with tempfile.TemporaryDirectory(prefix="kov1871-parity-") as tmp:
            t = Path(tmp)
            for name, plain_src, ghost_src in ALL_PAIRED_CASES:
                with self.subTest(fixture=name):
                    src_path = t / f"{name}.kova"
                    cb_plain = t / f"{name}_plain.cbpir"
                    cb_ghost = t / f"{name}_ghost.cbpir"
                    bin_plain = t / f"{name}_plain_bin{EXE}"
                    bin_ghost = t / f"{name}_ghost_bin{EXE}"

                    # 1. Paired CBPIR + executable build (--release)
                    src_path.write_text(plain_src, encoding="utf-8")
                    b1 = self.run_kova(
                        ["build", "--release", "--emit-cbpir", str(cb_plain), "-o", str(bin_plain), str(src_path)],
                        env_override={"KOVA_NO_CACHE": "1"},
                    )
                    self.assertEqual(b1.returncode, 0, f"{name} plain build failed:\n{b1.stdout}\n{b1.stderr}")

                    src_path.write_text(ghost_src, encoding="utf-8")
                    b2 = self.run_kova(
                        ["build", "--release", "--emit-cbpir", str(cb_ghost), "-o", str(bin_ghost), str(src_path)],
                        env_override={"KOVA_NO_CACHE": "1"},
                    )
                    self.assertEqual(b2.returncode, 0, f"{name} ghost build failed:\n{b2.stdout}\n{b2.stderr}")

                    raw1 = cb_plain.read_bytes()
                    raw2 = cb_ghost.read_bytes()
                    sec1 = parse_cbpir_sections(raw1)
                    sec2 = parse_cbpir_sections(raw2)
                    self.assertEqual(sec1, sec2, f"{name}: CBPIR section directory diverged:\nplain={sec1}\nghost={sec2}")
                    span_off = sec1[12][2]
                    span_end = span_off + sec1[12][3] * sec1[12][1]
                    self.assertEqual(
                        raw1[64:span_off],
                        raw2[64:span_off],
                        f"{name}: semantic CBPIR sections (STRTAB..CONSTTAB) diverged!",
                    )
                    self.assertEqual(
                        raw1[span_end:],
                        raw2[span_end:],
                        f"{name}: CBPIR trailing FILETAB diverged!",
                    )

                    # Verify both executables run cleanly with identical exit 0 and stdout.
                    exe1 = subprocess.run([str(bin_plain)], text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=30)
                    exe2 = subprocess.run([str(bin_ghost)], text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=30)
                    self.assertEqual(exe1.returncode, 0, f"{name} plain exe rc={exe1.returncode}")
                    self.assertEqual(exe2.returncode, 0, f"{name} ghost exe rc={exe2.returncode}")
                    self.assertEqual(exe1.stdout, exe2.stdout, f"{name} exe stdout diverged")

                    # 2. Paired LLVM IR (`check --emit-llvm --release --obs=off`)
                    src_path.write_text(plain_src, encoding="utf-8")
                    ir1 = self.run_kova(["check", "--emit-llvm", "--release", "--obs=off", str(src_path)], env_override={"KOVA_NO_CACHE": "1"})
                    self.assertEqual(ir1.returncode, 0, f"{name} plain --emit-llvm failed:\n{ir1.stderr}")

                    src_path.write_text(ghost_src, encoding="utf-8")
                    ir2 = self.run_kova(["check", "--emit-llvm", "--release", "--obs=off", str(src_path)], env_override={"KOVA_NO_CACHE": "1"})
                    self.assertEqual(ir2.returncode, 0, f"{name} ghost --emit-llvm failed:\n{ir2.stderr}")

                    norm_ir1 = strip_llvm_debug_metadata(ir1.stdout)
                    norm_ir2 = strip_llvm_debug_metadata(ir2.stdout)
                    if norm_ir1 != norm_ir2:
                        diff = "\n".join(list(difflib.unified_diff(norm_ir1, norm_ir2, lineterm="", n=2))[:40])
                        self.fail(f"{name}: emitted LLVM IR diverged after stripping debug metadata:\n{diff}")
                    # Verify zero ghost symbols leaked into emitted LLVM IR.
                    self.assertNotIn("GhostSet", ir2.stdout)
                    self.assertNotIn("GhostMap", ir2.stdout)
                    self.assertNotIn("ghost_first_helper", ir2.stdout)
                    self.assertNotIn("ghost_compound_lemma", ir2.stdout)
                    self.assertNotIn("ghost_holder_ok", ir2.stdout)

                    # 3. Paired native code disassembly.
                    #    Linux/macOS enforce the strict single-object
                    #    `build --release --obs=off --emit-obj` path. Windows cannot
                    #    merge multi-CGU objects because COFF has no `ld -r` and
                    #    `qbuild_merge_relocatable_obj` has no Windows/COFF branch, so
                    #    instead compare the identical linked executable `.text`
                    #    (same code bytes, just packaged in the final PE image).
                    if self.objdump:
                        if os.name == "nt":
                            dis1 = extract_text_disasm(self.objdump, bin_plain)
                            dis2 = extract_text_disasm(self.objdump, bin_ghost)
                            self.assertEqual(
                                dis1,
                                dis2,
                                f"{name}: linked executable .text disassembly diverged between plain and ghost builds!",
                            )
                        else:
                            obj1 = t / f"{name}_plain.o"
                            obj2 = t / f"{name}_ghost.o"
                            src_path.write_text(plain_src, encoding="utf-8")
                            ro1 = self.run_kova(
                                ["build", "--release", "--obs=off", "--emit-obj", "-o", str(obj1), str(src_path)],
                                env_override={"KOVA_NO_CACHE": "1"},
                            )
                            self.assertEqual(ro1.returncode, 0, f"{name} plain --emit-obj failed:\n{ro1.stderr}")
                            src_path.write_text(ghost_src, encoding="utf-8")
                            ro2 = self.run_kova(
                                ["build", "--release", "--obs=off", "--emit-obj", "-o", str(obj2), str(src_path)],
                                env_override={"KOVA_NO_CACHE": "1"},
                            )
                            self.assertEqual(ro2.returncode, 0, f"{name} ghost --emit-obj failed:\n{ro2.stderr}")
                            dis1 = extract_text_disasm(self.objdump, obj1)
                            dis2 = extract_text_disasm(self.objdump, obj2)
                            self.assertEqual(
                                dis1,
                                dis2,
                                f"{name}: executable .text disassembly diverged between plain and ghost builds!",
                            )

    def test_04_cgu_cache_reuse_after_proof_only_edits_and_verify_invalidation(self) -> None:
        """Proof/ghost-only edits reuse cached CGUs (cas_misses=0), runtime edits miss, and verify facts invalidate."""
        with tempfile.TemporaryDirectory(prefix="kov1871-cgu-") as tmp:
            t = Path(tmp)
            cache = t / "cache"
            cache.mkdir()
            cache_env = {
                "KOVA_CACHE_DIR": str(cache),
                "KEEL_GLOBAL_CACHE_DIR": str(cache),
            }
            src_path = t / "cgu_reuse.kova"
            out_bin = t / f"cgu_reuse_bin{EXE}"

            # 1. Cold build with baseline (Case 5 plain — @unique + Drop + partial moves)
            src_path.write_text(CASE5_PLAIN, encoding="utf-8")
            r_cold = self.run_kova(["build", "--release", str(src_path), "-o", str(out_bin)], env_override=cache_env)
            self.assertEqual(r_cold.returncode, 0, f"cold build failed:\n{r_cold.stdout}\n{r_cold.stderr}")
            tr_cold = parse_zero_kir_trace(r_cold.stderr)
            self.assertEqual(int(tr_cold["cas_hits"]), 0, r_cold.stderr)
            self.assertGreaterEqual(int(tr_cold["cas_misses"]), 1, r_cold.stderr)

            # 2. Warm rebuild after adding @ghost fields, @ghost locals, @ghost fn (incl. compound tuple),
            #    and ghost { ... } blocks -> MUST hit cached CGU with 0 misses!
            src_path.write_text(CASE5_GHOST, encoding="utf-8")
            r_warm1 = self.run_kova(["build", "--release", str(src_path), "-o", str(out_bin)], env_override=cache_env)
            self.assertEqual(r_warm1.returncode, 0, f"warm ghost-add build failed:\n{r_warm1.stdout}\n{r_warm1.stderr}")
            tr_warm1 = parse_zero_kir_trace(r_warm1.stderr)
            self.assertGreaterEqual(int(tr_warm1["cas_hits"]), 1, f"Expected CGU cache hit after adding @ghost:\n{r_warm1.stderr}")
            self.assertEqual(int(tr_warm1["cas_misses"]), 0, f"Expected 0 CGU misses after adding @ghost:\n{r_warm1.stderr}")

            # 3. Warm rebuild after editing ONLY proof annotations (@requires/@ensures/@trusted_premise + ghost helper body)
            case5_ghost_v2 = CASE5_GHOST.replace(
                "pub fn ghost_holder_ok(h: Holder) -> bool {\n    return h.epoch >= 0\n}",
                "pub fn ghost_holder_ok(h: Holder) -> bool {\n    let _chk = |k: i64| -> (i64, bool) { return (k, k >= 0) }\n    return h.epoch >= 0 && _chk(1).1\n}",
            ).replace(
                "pub fn exercise() -> i64 {\n",
                "@requires(true)\n@ensures(res => res >= 0)\npub fn exercise() -> i64 {\n    unsafe { @trusted_premise(true, reason: \"proof-only edit\") }\n",
            )
            src_path.write_text(case5_ghost_v2, encoding="utf-8")
            r_warm2 = self.run_kova(["build", "--release", str(src_path), "-o", str(out_bin)], env_override=cache_env)
            self.assertEqual(r_warm2.returncode, 0, f"warm proof-edit build failed:\n{r_warm2.stdout}\n{r_warm2.stderr}")
            tr_warm2 = parse_zero_kir_trace(r_warm2.stderr)
            self.assertGreaterEqual(int(tr_warm2["cas_hits"]), 1, f"Expected CGU cache hit after proof-only edit:\n{r_warm2.stderr}")
            self.assertEqual(int(tr_warm2["cas_misses"]), 0, f"Expected 0 CGU misses after proof-only edit:\n{r_warm2.stderr}")

            # 4. Runtime edit MUST bust CGU cache (sanity check against false cache hits!)
            case5_runtime_edit = case5_ghost_v2.replace("return total - 92", "return total - 91")
            src_path.write_text(case5_runtime_edit, encoding="utf-8")
            r_miss = self.run_kova(["build", "--release", str(src_path), "-o", str(out_bin)], env_override=cache_env)
            self.assertEqual(r_miss.returncode, 0, f"runtime edit build failed:\n{r_miss.stdout}\n{r_miss.stderr}")
            tr_miss = parse_zero_kir_trace(r_miss.stderr)
            self.assertGreaterEqual(int(tr_miss["cas_misses"]), 1, f"Runtime edit MUST miss CGU cache:\n{r_miss.stderr}")

            # 5. Multi-package CGU reuse: proof-only edit in dependency `lib0` keeps `app` GREEN
            #    AND hits cached CGU for `lib0` itself (`cas_hits=2, cas_misses=0`)!
            mp_cache = t / "mp_cache"
            mp_cache.mkdir()
            mp_env = {"KOVA_CACHE_DIR": str(mp_cache), "KEEL_GLOBAL_CACHE_DIR": str(mp_cache)}
            proj = t / "mp_proj"
            (proj / "src" / "lib0").mkdir(parents=True)
            (proj / "mod.kova").write_text(
                'Mod {\n    name: "mp_proj",\n    version: "0.1.0",\n    paths: ["src", "mod.kova"],\n}\n',
                encoding="utf-8",
            )
            (proj / "src" / "lib0" / "lib0.kova").write_text(
                "package mp_proj.lib0\n"
                "pub fn compute(x: i64) -> i64 {\n"
                "    @ghost let w: i64 = x + 1\n"
                "    ghost { let _ = w > 0 }\n"
                "    return x * 2 + 1\n"
                "}\n",
                encoding="utf-8",
            )
            (proj / "src" / "main.kova").write_text(
                "package mp_proj.app\n"
                "import lib0\n"
                "pub fn main() -> i64 { return compute(20) - 41 }\n",
                encoding="utf-8",
            )
            mp_bin = t / f"mp_bin{EXE}"
            mp_cold = self.run_kova(["build", "--release", str(proj), "-o", str(mp_bin)], env_override=mp_env)
            self.assertEqual(mp_cold.returncode, 0, mp_cold.stderr)
            tr_mp_cold = parse_zero_kir_trace(mp_cold.stderr)
            self.assertEqual(int(tr_mp_cold["cas_hits"]), 0, mp_cold.stderr)
            self.assertEqual(int(tr_mp_cold["cas_misses"]), 2, mp_cold.stderr)

            (proj / "src" / "lib0" / "lib0.kova").write_text(
                "package mp_proj.lib0\n"
                "@ghost fn helper(a: i64) -> (i64, bool) { return (a, a >= 0) }\n"
                "@requires(x >= 0 && x <= 100)\n"
                "@ensures(res => res == x * 2 + 1)\n"
                "pub fn compute(x: i64) -> i64 {\n"
                "    @ghost let w: i64 = x + 2\n"
                "    ghost { let _p = helper(w) }\n"
                "    unsafe { @trusted_premise(x >= 0, reason: \"non-negative\") }\n"
                "    return x * 2 + 1\n"
                "}\n",
                encoding="utf-8",
            )
            mp_warm = self.run_kova(["build", "--release", str(proj), "-o", str(mp_bin)], env_override=mp_env)
            self.assertEqual(mp_warm.returncode, 0, mp_warm.stderr)
            tr_mp_warm = parse_zero_kir_trace(mp_warm.stderr)
            self.assertEqual(int(tr_mp_warm["green"]), 1, mp_warm.stderr)
            self.assertEqual(int(tr_mp_warm["cas_hits"]), 2, mp_warm.stderr)
            self.assertEqual(int(tr_mp_warm["cas_misses"]), 0, mp_warm.stderr)

            # 6. Verify receipts / PCO facts STILL invalidate on proof-only edits (while CGUs stayed cached!)
            if self.z3:
                vf = t / "verify_inv.kova"
                f1 = t / "facts1.json"
                f2 = t / "facts2.json"
                v_src1 = (
                    "package kov1871_v_inv\n"
                    "@requires(x >= 0 && x <= 100)\n"
                    "@ensures(res => res == x + 1)\n"
                    "pub fn inc(x: i64) -> i64 {\n"
                    "    @ghost let witness: i64 = x\n"
                    "    ghost { assert(witness >= 0) }\n"
                    "    return x + 1\n"
                    "}\n"
                    "pub fn main() -> i64 { return inc(1) - 2 }\n"
                )
                v_src2 = (
                    "package kov1871_v_inv\n"
                    "@requires(x >= 0 && x <= 50)\n"
                    "@ensures(res => res == x + 1 && res <= 51)\n"
                    "pub fn inc(x: i64) -> i64 {\n"
                    "    @ghost let witness: i64 = x + 1\n"
                    "    ghost { assert(witness >= 1) }\n"
                    "    return x + 1\n"
                    "}\n"
                    "pub fn main() -> i64 { return inc(1) - 2 }\n"
                )
                v_cache = t / "v_cache"
                v_cache.mkdir()
                v_env = {"KOVA_CACHE_DIR": str(v_cache), "KEEL_GLOBAL_CACHE_DIR": str(v_cache)}
                v_bin = t / f"v_bin{EXE}"

                vf.write_text(v_src1, encoding="utf-8")
                bv1 = self.run_kova(["build", "--release", str(vf), "-o", str(v_bin)], env_override=v_env)
                self.assertEqual(bv1.returncode, 0, bv1.stderr)
                rv1 = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(f1), "--fn", "inc", str(vf)])
                self.assertEqual(rv1.returncode, 0, f"verify v1 failed:\n{rv1.stdout}\n{rv1.stderr}")

                vf.write_text(v_src2, encoding="utf-8")
                bv2 = self.run_kova(["build", "--release", str(vf), "-o", str(v_bin)], env_override=v_env)
                self.assertEqual(bv2.returncode, 0, bv2.stderr)
                tr_bv2 = parse_zero_kir_trace(bv2.stderr)
                self.assertGreaterEqual(int(tr_bv2["cas_hits"]), 1, bv2.stderr)
                self.assertEqual(int(tr_bv2["cas_misses"]), 0, bv2.stderr)

                rv2 = self.run_kova(["verify", "--solver", self.z3, "--emit-facts", str(f2), "--fn", "inc", str(vf)])
                self.assertEqual(rv2.returncode, 0, f"verify v2 failed:\n{rv2.stdout}\n{rv2.stderr}")

                fp1 = json.loads(f1.read_text(encoding="utf-8"))["functions"][0]["fn_hir_fingerprint"]
                fp2 = json.loads(f2.read_text(encoding="utf-8"))["functions"][0]["fn_hir_fingerprint"]
                self.assertNotEqual(
                    fp1,
                    fp2,
                    "Proof-only edit reused CGU cache AND MUST still invalidate verify HIR fingerprint!",
                )

    def test_05_regression_liveness_generic_abi_cross_pkg_meta_and_hir_id_invariance(self) -> None:
        """Regression tests for builtin targ liveness, generic struct/enum ABI, cross-pkg @ghost fields, meta.field_count, and closure/spread/for/field HIR-ID invariance."""
        with tempfile.TemporaryDirectory(prefix="kov1871-reg-") as tmp:
            t = Path(tmp)

            # 1. Builtin type-arg liveness + if-let pattern + generic struct/enum ABI + meta.field_count
            abi_plain = (
                "package kov1871_reg_abi\n"
                "@repr(.c)\n"
                "pub struct Wrap[T] {\n"
                "    pub inner: (T, bool),\n"
                "    pub tag: i64,\n"
                "}\n"
                "pub enum MyOpt[T] {\n"
                "    NoneV,\n"
                "    SomeV((T, bool, i64)),\n"
                "}\n"
                "pub struct Counted { pub x: i64 }\n"
                "pub fn read_tag(w: Wrap[i64]) -> i64 { return w.tag }\n"
                "pub fn opt_check(o: Option[(i64, i64)]) -> i64 {\n"
                "    if let Some(p) = o { return p.0 + p.1 }\n"
                "    return 0\n"
                "}\n"
                "pub fn main() -> i64 {\n"
                "    let s_tup = builtin.size_of[(i64, bool)]()\n"
                "    let s_opt = builtin.size_of[Option[u32]]()\n"
                "    let a_tup = builtin.align_of[(i64, i128)]()\n"
                "    let s_wrap = builtin.size_of[Wrap[i64]]()\n"
                "    let o_tag = builtin.offset_of[Wrap[i64]](tag)\n"
                "    let s_myopt = builtin.size_of[MyOpt[i64]]()\n"
                "    let fc = meta.field_count[Counted]()\n"
                "    let w = Wrap[i64] { inner: (7, true), tag: 42 }\n"
                "    let o: Option[(i64, i64)] = Some((10, 20))\n"
                "    let _m = MyOpt[i64].SomeV((1, true, 2))\n"
                "    println(f\"abi={s_tup},{s_opt},{a_tup},{s_wrap},{o_tag},{s_myopt},{fc},{read_tag(w)},{opt_check(o)}\")\n"
                "    if s_tup != 16 || s_opt != 8 || a_tup != 16 || s_wrap != 24 || o_tag != 16 || s_myopt < 24 || fc != 1 { return 1 }\n"
                "    return 0\n"
                "}\n"
            )
            abi_ghost = (
                "package kov1871_reg_abi\n"
                "@repr(.c)\n"
                "pub struct Wrap[T] {\n"
                "    @ghost pub g_pad: i64,\n"
                "    pub inner: (T, bool),\n"
                "    pub tag: i64,\n"
                "}\n"
                "pub enum MyOpt[T] {\n"
                "    NoneV,\n"
                "    SomeV((T, bool, i64)),\n"
                "}\n"
                "pub struct Counted { @ghost pub g: i64, pub x: i64 }\n"
                "@ghost pub fn pre_intern_2() -> (i64, bool) { return (1, true) }\n"
                "@ghost pub fn pre_intern_3() -> (i64, bool, i64) { return (1, false, 2) }\n"
                "pub fn read_tag(w: Wrap[i64]) -> i64 { return w.tag }\n"
                "pub fn opt_check(o: Option[(i64, i64)]) -> i64 {\n"
                "    @ghost let g_local: i64 = 1\n"
                "    ghost { let _ = g_local + pre_intern_2().0 + pre_intern_3().2 }\n"
                "    if let Some(p) = o { return p.0 + p.1 }\n"
                "    return 0\n"
                "}\n"
                "pub fn main() -> i64 {\n"
                "    @ghost let g_main: i64 = 9\n"
                "    ghost { let _ = g_main }\n"
                "    let s_tup = builtin.size_of[(i64, bool)]()\n"
                "    let s_opt = builtin.size_of[Option[u32]]()\n"
                "    let a_tup = builtin.align_of[(i64, i128)]()\n"
                "    let s_wrap = builtin.size_of[Wrap[i64]]()\n"
                "    let o_tag = builtin.offset_of[Wrap[i64]](tag)\n"
                "    let s_myopt = builtin.size_of[MyOpt[i64]]()\n"
                "    let fc = meta.field_count[Counted]()\n"
                "    let w = Wrap[i64] { g_pad: 0, inner: (7, true), tag: 42 }\n"
                "    let o: Option[(i64, i64)] = Some((10, 20))\n"
                "    let _m = MyOpt[i64].SomeV((1, true, 2))\n"
                "    println(f\"abi={s_tup},{s_opt},{a_tup},{s_wrap},{o_tag},{s_myopt},{fc},{read_tag(w)},{opt_check(o)}\")\n"
                "    if s_tup != 16 || s_opt != 8 || a_tup != 16 || s_wrap != 24 || o_tag != 16 || s_myopt < 24 || fc != 1 { return 1 }\n"
                "    return 0\n"
                "}\n"
            )
            abi_src = t / "reg_abi.kova"
            abi_src.write_text(abi_plain, encoding="utf-8")
            r_ap = self.run_kova(["run", "--release", str(abi_src)], env_override={"KOVA_NO_CACHE": "1"})
            self.assertEqual(r_ap.returncode, 0, f"abi_plain failed:\n{r_ap.stdout}\n{r_ap.stderr}")
            abi_src.write_text(abi_ghost, encoding="utf-8")
            r_ag = self.run_kova(["run", "--release", str(abi_src)], env_override={"KOVA_NO_CACHE": "1"})
            self.assertEqual(r_ag.returncode, 0, f"abi_ghost failed:\n{r_ag.stdout}\n{r_ag.stderr}")
            self.assertEqual(r_ap.stdout, r_ag.stdout, f"Generic ABI / builtin targ / meta.field_count diverged:\nplain={r_ap.stdout}\nghost={r_ag.stdout}")

            # 2. Cross-package @ghost struct fields: ABI parity, @repr(.transparent), non-interference, and warm .exports cache!
            xpkg_cache = t / "xpkg_cache"
            xpkg_cache.mkdir()
            xpkg_env = {"KOVA_CACHE_DIR": str(xpkg_cache), "KEEL_GLOBAL_CACHE_DIR": str(xpkg_cache)}
            xpkg = t / "xpkg_proj"
            (xpkg / "src" / "lib0").mkdir(parents=True)
            (xpkg / "mod.kova").write_text(
                'Mod {\n    name: "xpkg_proj",\n    version: "0.1.0",\n    paths: ["src", "mod.kova"],\n}\n',
                encoding="utf-8",
            )
            (xpkg / "src" / "lib0" / "lib0.kova").write_text(
                "package xpkg_proj.lib0\n"
                "@repr(.c)\n"
                "pub struct Shared {\n"
                "    @ghost pub g_head: i64,\n"
                "    pub x: i64,\n"
                "    pub y: i64,\n"
                "}\n"
                "@repr(.transparent)\n"
                "pub struct TWrap {\n"
                "    @ghost pub g: i64,\n"
                "    pub v: u64,\n"
                "}\n"
                "pub fn make_shared(x: i64, y: i64) -> Shared { return Shared { g_head: 0, x: x, y: y } }\n"
                "pub fn lib_shared_sz() -> i64 { return builtin.size_of[Shared]() }\n"
                "pub fn make_twrap(v: u64) -> TWrap { return TWrap { g: 0, v: v } }\n",
                encoding="utf-8",
            )
            (xpkg / "src" / "main.kova").write_text(
                "package xpkg_proj.app\n"
                "import lib0\n"
                "pub fn main() -> i64 {\n"
                "    let s = make_shared(10, 32)\n"
                "    let w = make_twrap(42)\n"
                "    let lsz = lib_shared_sz()\n"
                "    let asz = builtin.size_of[Shared]()\n"
                "    let ox = builtin.offset_of[Shared](x)\n"
                "    let oy = builtin.offset_of[Shared](y)\n"
                "    let twsz = builtin.size_of[TWrap]()\n"
                "    println(f\"xpkg={lsz},{asz},{ox},{oy},{s.x},{s.y},{twsz},{w.v}\")\n"
                "    if lsz != 16 || asz != 16 || ox != 0 || oy != 8 || s.x != 10 || s.y != 32 || twsz != 8 || w.v != 42 { return 1 }\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            xpkg_bin = t / f"xpkg_bin{EXE}"
            xb1 = self.run_kova(["build", "--release", str(xpkg), "-o", str(xpkg_bin)], env_override=xpkg_env)
            self.assertEqual(xb1.returncode, 0, f"xpkg cold build failed:\n{xb1.stdout}\n{xb1.stderr}")
            xe1 = subprocess.run([str(xpkg_bin)], text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=30)
            self.assertEqual(xe1.returncode, 0, f"xpkg run failed:\n{xe1.stdout}\n{xe1.stderr}")
            self.assertIn("xpkg=16,16,0,8,10,32,8,42", xe1.stdout)

            # Negative: importing app MUST NOT be able to read imported @ghost field `s.g_head` (including with warm .exports cache!).
            (xpkg / "src" / "main.kova").write_text(
                "package xpkg_proj.app\n"
                "import lib0\n"
                "pub fn main() -> i64 {\n"
                "    let s = make_shared(10, 32)\n"
                "    return s.g_head\n"
                "}\n",
                encoding="utf-8",
            )
            xbad = self.run_kova(["check", str(xpkg)], env_override=xpkg_env)
            self.assertNotEqual(xbad.returncode, 0, f"Cross-pkg read of @ghost field MUST fail:\n{xbad.stdout}\n{xbad.stderr}")
            self.assertIn("E0988", xbad.stdout + xbad.stderr)

            # 3. Closure ordinal, ..spread, custom-for, and field(...) HIR-ID invariance + CGU reuse!
            inv_plain = (
                "package kov1871_reg_inv\n"
                "pub struct Rec { pub x: i64, pub y: i64 }\n"
                "pub struct Bag { pub n: i64 }\n"
                "impl Bag {\n"
                "    pub fn len(self) -> i64 { return self.n }\n"
                "    pub fn index_get(self, i: i64) -> i64 { return i * 2 }\n"
                "}\n"
                "pub fn run_all(base: i64) -> i64 {\n"
                "    let add = |v: i64| -> i64 { return v + base }\n"
                "    let r1 = Rec { x: 1, y: 20 }\n"
                "    let r2 = Rec { x: 10, ..r1 }\n"
                "    let p = field(Rec.y)\n"
                "    let mut acc: i64 = add(p.get(r2) + r2.x)\n"
                "    let b = Bag { n: 3 }\n"
                "    for elem in b {\n"
                "        acc = acc + elem\n"
                "    }\n"
                "    return acc\n"
                "}\n"
                "pub fn main() -> i64 { return run_all(5) - 41 }\n"
            )
            inv_ghost = (
                "package kov1871_reg_inv\n"
                "pub struct Rec { @ghost pub g: i64, pub x: i64, pub y: i64 }\n"
                "pub struct Bag { pub n: i64 }\n"
                "impl Bag {\n"
                "    pub fn len(self) -> i64 { return self.n }\n"
                "    pub fn index_get(self, i: i64) -> i64 { return i * 2 }\n"
                "}\n"
                "@ghost pub fn ghost_before(k: i64) -> i64 {\n"
                "    let gc = |z: i64| -> i64 { return z + k }\n"
                "    return gc(1)\n"
                "}\n"
                "pub fn run_all(base: i64) -> i64 {\n"
                "    @ghost let g0: i64 = ghost_before(base)\n"
                "    ghost { let _gp = field(Rec.g); let _ = g0 }\n"
                "    let add = |v: i64| -> i64 { return v + base }\n"
                "    let r1 = Rec { g: 0, x: 1, y: 20 }\n"
                "    let r2 = Rec { x: 10, ..r1 }\n"
                "    let p = field(Rec.y)\n"
                "    let mut acc: i64 = add(p.get(r2) + r2.x)\n"
                "    @ghost let g1: i64 = 99\n"
                "    ghost { let _ = g1 }\n"
                "    let b = Bag { n: 3 }\n"
                "    for elem in b {\n"
                "        acc = acc + elem\n"
                "    }\n"
                "    return acc\n"
                "}\n"
                "pub fn main() -> i64 { return run_all(5) - 41 }\n"
            )
            inv_cache = t / "inv_cache"
            inv_cache.mkdir()
            inv_env = {"KOVA_CACHE_DIR": str(inv_cache), "KEEL_GLOBAL_CACHE_DIR": str(inv_cache)}
            inv_src = t / "reg_inv.kova"
            inv_bin = t / f"reg_inv_bin{EXE}"
            cb_p = t / "inv_plain.cbpir"
            cb_g = t / "inv_ghost.cbpir"

            inv_src.write_text(inv_plain, encoding="utf-8")
            bi1 = self.run_kova(["build", "--release", "--emit-cbpir", str(cb_p), "-o", str(inv_bin), str(inv_src)], env_override=inv_env)
            self.assertEqual(bi1.returncode, 0, f"inv_plain failed:\n{bi1.stdout}\n{bi1.stderr}")

            inv_src.write_text(inv_ghost, encoding="utf-8")
            bi2 = self.run_kova(["build", "--release", "--emit-cbpir", str(cb_g), "-o", str(inv_bin), str(inv_src)], env_override=inv_env)
            self.assertEqual(bi2.returncode, 0, f"inv_ghost failed:\n{bi2.stdout}\n{bi2.stderr}")
            tr_inv = parse_zero_kir_trace(bi2.stderr)
            self.assertGreaterEqual(int(tr_inv["cas_hits"]), 1, f"Ghost closure/spread/for/field MUST reuse CGU:\n{bi2.stderr}")
            self.assertEqual(int(tr_inv["cas_misses"]), 0, f"Ghost closure/spread/for/field MUST have 0 CGU misses:\n{bi2.stderr}")

            raw_p = cb_p.read_bytes()
            raw_g = cb_g.read_bytes()
            sp_p = parse_cbpir_sections(raw_p)
            sp_g = parse_cbpir_sections(raw_g)
            self.assertEqual(sp_p, sp_g, f"inv CBPIR sections diverged:\nplain={sp_p}\nghost={sp_g}")
            span_off = sp_p[12][2]
            self.assertEqual(raw_p[64:span_off], raw_g[64:span_off], "inv semantic CBPIR diverged!")

            ie = subprocess.run([str(inv_bin)], text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=30)
            self.assertEqual(ie.returncode, 0, f"inv_bin exited {ie.returncode}: {ie.stderr}")


if __name__ == "__main__":
    unittest.main()
