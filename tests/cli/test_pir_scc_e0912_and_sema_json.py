"""Typed PIR publication and compiler tooling regressions for KOV-1486."""

import json
import subprocess
import unittest

from test_direct_x86_64_pir_diff import CompilerTest


TYPED_SOURCE = """package typed_window

import std.mem.{ByteSize, ArenaMgr}

@repr(.c)
struct Packet { tag: i8, data: [3]i16, }

@export("typed_widths")
fn widths(packet: Packet, n: usize, f: f32) -> u32 {
    if f > 0.0 { return 1 }
    return 0
}

pub fn characters(value: char) -> char { return value }

fn apply(callback: @no_suspend fn(i64) -> i64) -> i64 { return callback(40) }

@no_suspend
fn identity(value: i64) -> i64 { return value }

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(65536))
    defer arena.destroy()
    let bias = 2
    let adjust: fn(i64) -> i64 = |x: i64| x + bias
    return with (mem: arena) {
        let chosen = select { tick_ns(0) => 1, tick_ns(1_000_000) => 2 }
        match chosen {
            1 => adjust(40),
            _ => apply(identity),
        }
    }
}
"""

BORROW_SOURCE = """package recursive_borrow

extern "C" fn keel_coro_yield()

fn left(depth: i64) {
    if depth > 0 { right(depth - 1) }
}

fn right(depth: i64) {
    if depth == 0 { unsafe { keel_coro_yield() } }
    else { left(depth - 1) }
}

fn main() -> i64 {
    let values: [3]i64 = [0, 1, 2]
    let view = values[1..3]
    left(1)
    return view[0]
}
"""

ALLOC_SOURCE = """package recursive_alloc

@no_alloc
fn left(depth: i64, input: String) -> String {
    if depth == 0 { return input }
    return right(depth - 1, input)
}

fn right(depth: i64, input: String) -> String {
    if depth == 0 { return input + input }
    return left(depth - 1, input)
}

fn main() -> i64 { let _ = left(1, "x"); return 0 }
"""

PIR_ONLY_ALLOC_SOURCE = """package pir_only_alloc

@no_alloc
@no_suspend
extern "C" fn malloc(size: i64) -> i64

@no_alloc
fn allocate() -> i64 { return unsafe { malloc(8) } }

fn main() -> i64 { return allocate() }
"""

SCC_KIR = """KIR 2
EXT heap void
FN first i64 depth:i64
IF (bin == (var depth) (int 0))
RET (int 0)
ENDIF
LET next (closure:((i64)):(i64)) (CLOSURE (closure:((i64)):(i64)) second)
RET (INVOKE_NOSUSPEND (var next) (bin - (var depth) (int 1)))
ENDFN
FN second i64 depth:i64
IF (bin == (var depth) (int 0))
EXPR (call heap)
RET (int 0)
ENDIF
RET (call first (bin - (var depth) (int 1)))
ENDFN
ATTR fn second no_suspend
"""

PIR_DRIVER = """package verify_pir_scc

import stage1.llvm_kir_parse.{lkp_parse_kir, lkp_free_module}
import stage1.pir.kpir_codec.{kpir_decode, kpir_encode}
import stage1.pir.lkp_to_pir.{
    LKP_PIR_BLOCK_REF, LKP_PIR_EXPR_REF, LKP_PIR_INTRINSIC, LKP_PIR_TYPE_BASE, PirVerification,
    lkp_pir_verify, lkp_to_pir_lowered,
}
import stage1.pir.pir_bytes.{pir_read_word}
import stage1.pir.pir_grammar.{PIR_CALL}
import stage1.pir.pir_model.{PIR_LITERAL, PIR_NONE, PIR_SYMBOL, PIR_VALUE, PirOperand, PirReadPools}
import stage1.pir.pir_verify_scc.{PIR_EFFECT_ALLOC, PIR_EFFECT_SUSPEND, PirEffectContract, pir_text}
import stage1.storage.map.{DomainSet}
import stage1.storage.vec.{DomainVec}
import std.bytes.bytesize.{ByteSize}
import std.fs.{OsFs}
import std.process.{env_get}

fn operand(pools: PirReadPools, at: i64) -> PirOperand {
    return pools.operands.index_get(builtin.to[i64](pools.extra_u32_pool.index_get(at)))
}

fn word(pools: PirReadPools, arg: PirOperand) -> u64 {
    return pir_read_word(pools.content.byte_string(), builtin.to[i64](arg.lo), 8)
}

fn typed_forms(text: String) -> bool {
    let parsed = lkp_parse_kir(text) catch { return false }
    defer lkp_free_module(parsed)
    let pir = lkp_to_pir_lowered(parsed, "typed.kova") catch { return false }
    defer pir.destroy()
    let pools = pir.read_pools()
    let mut captures = false
    let mut matches = false
    let mut selects = false
    let mut scoped = false
    for pod in pools.pods {
        let start = builtin.to[i64](pod.insts_start)
        for i in start..(start + builtin.to[i64](pod.insts_len)) {
            let row = pools.insts.index_get(i)
            if row.opcode != PIR_CALL { continue }
            let at = builtin.to[i64](row.op0)
            let target = operand(pools, at)
            if target.kind != PIR_SYMBOL || target.type_id != builtin.truncate[u32](LKP_PIR_INTRINSIC) { continue }
            let name = pir_text(pools, target.lo, target.hi) catch { return false }
            let count = word(pools, operand(pools, at + 1))
            if name == "CLOSURE" && count == 3 {
                let signature = operand(pools, at + 2)
                let entry = operand(pools, at + 3)
                let capture = operand(pools, at + 4)
                captures = captures || (signature.kind == PIR_LITERAL && signature.hi == 0 &&
                    signature.type_id >= builtin.truncate[u32](LKP_PIR_TYPE_BASE) &&
                    signature.type_id == row.type_id && row.type_id != PIR_NONE &&
                    entry.hi > 0 && capture.kind == PIR_VALUE)
            }
            if name == "match_expr" && count == 4 && row.type_id != PIR_NONE {
                matches = matches || (operand(pools, at + 3).kind == PIR_VALUE &&
                    operand(pools, at + 4).type_id == builtin.truncate[u32](LKP_PIR_EXPR_REF) &&
                    operand(pools, at + 5).type_id == builtin.truncate[u32](LKP_PIR_EXPR_REF))
            }
            if name == "/lkp/select_fair" && count == 3 {
                let dispatch = operand(pools, at + 3)
                let wait = operand(pools, at + 4)
                if wait.kind != PIR_VALUE || wait.lo >= pod.insts_len { return false }
                let wait_row = pools.insts.index_get(start + builtin.to[i64](wait.lo))
                if wait_row.opcode != PIR_CALL || wait_row.type_id != wait.type_id { return false }
                let callee = operand(pools, builtin.to[i64](wait_row.op0))
                let wait_name = pir_text(pools, callee.lo, callee.hi) catch { return false }
                selects = selects || (dispatch.type_id == builtin.truncate[u32](LKP_PIR_BLOCK_REF) &&
                    wait_name == "SELECT_WAIT_FAIR")
            }
            if name == "with_expr" && count == 3 {
                scoped = scoped || (operand(pools, at + 3).type_id == builtin.truncate[u32](LKP_PIR_EXPR_REF) &&
                    operand(pools, at + 4).type_id == builtin.truncate[u32](LKP_PIR_BLOCK_REF))
            }
        }
    }
    return captures && matches && selects && scoped
}

@io
fn main() -> i64 {
    let fs = OsFs.open(env_get("KOVA_PIR_DIFF_DIR") ?? "") catch { return 1 }
    defer fs.destroy()
    let text = fs.read_to_string("scc.kir", ByteSize.b(4096)) catch { return 2 }
    let parsed = lkp_parse_kir(text) catch { return 3 }
    defer lkp_free_module(parsed)
    let pir = lkp_to_pir_lowered(parsed, "scc.kova") catch { return 4 }
    defer pir.destroy()
    assert(!pir.is_publishable())
    assert(pir.fn_hir_high_watermark() > 0)
    assert(pir.fn_hir_high_watermark() < 2097152)
    let contracts = DomainVec[PirEffectContract].new()
    defer contracts.drop()
    let views = DomainSet[String].create()
    defer views.drop()
    contracts.push(PirEffectContract { symbol: "first", forbidden: PIR_EFFECT_ALLOC })
    contracts.push(PirEffectContract { symbol: "heap", roots: PIR_EFFECT_ALLOC })
    let rejected = lkp_pir_verify(parsed, pir, views, Some(contracts)) catch { return 5 }
    match rejected {
        PirVerification.Effect(issue) => {
            assert(issue.symbol == "first")
            assert(issue.effects == PIR_EFFECT_ALLOC)
        },
        _ => { return 6 },
    }
    assert(!pir.is_publishable())
    for pod in pir.pools().pods {
        assert((pod.effect_mask & (PIR_EFFECT_ALLOC | PIR_EFFECT_SUSPEND)) == PIR_EFFECT_ALLOC)
    }
    let _updated = contracts.set(0, PirEffectContract { symbol: "first" })
    let verified = lkp_pir_verify(parsed, pir, views, Some(contracts)) catch { return 7 }
    match verified { PirVerification.Published => {}, _ => { return 8 }, }
    assert(pir.is_publishable())
    let encoded = kpir_encode(pir) catch { return 10 }
    defer encoded.drop()
    let decoded = kpir_decode(encoded) catch { return 11 }
    defer decoded.destroy()
    let _restore = contracts.set(0, PirEffectContract { symbol: "first", forbidden: PIR_EFFECT_ALLOC })
    let roundtrip = lkp_pir_verify(parsed, decoded, views, Some(contracts)) catch { return 12 }
    match roundtrip {
        PirVerification.Effect(issue) => {
            assert(issue.symbol == "first")
            assert(issue.effects == PIR_EFFECT_ALLOC) // E0219
        },
        _ => { return 13 },
    }
    assert(!decoded.is_publishable())
    let typed = fs.read_to_string("typed.kir", ByteSize.b(2097152)) catch { return 9 }
    assert(typed_forms(typed))
    return 0
}
"""


class PirSccAndTooling(CompilerTest):
    def source(self, name, text):
        result = self.directory / name
        result.write_text(text, encoding="utf-8")
        return result

    def check_failure(self, source, code, *flags):
        log = self.directory / "rejected.log"
        with log.open("wb") as output:
            run = subprocess.run(
                [self.compiler, "check", source, *flags], cwd=self.directory,
                env=self.env, stdout=output, stderr=subprocess.STDOUT,
                timeout=240, check=False,
            )
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-80:])
        self.assertNotEqual(run.returncode, 0, tail)
        self.assertIn(code, tail)
        return tail

    def test_recursive_borrow_and_effect_contract_diagnostics(self):
        borrow = self.source("borrow.kova", BORROW_SOURCE)
        self.check_failure(borrow, "E0912", "--emit-sema-json")
        before = self.source("before.kova", BORROW_SOURCE.replace(
            "    left(1)\n    return view[0]", "    let value = view[0]\n    left(1)\n    return value",
        ))
        self.command(self.compiler, "check", before, "--emit-sema-json")
        allocation = self.source("allocation.kova", ALLOC_SOURCE)
        self.check_failure(allocation, "E0219")

    def test_completion_wait_until_may_suspend(self):
        prefix = """import std.time.{Deadline}
import std.sync.{Completion}

fn wait_for_completion(ready: Completion) {
    ready.wait_until(Deadline.at_ns(1_000_000)) catch {}
}
"""
        no_suspend = self.source("completion_contract.kova", prefix + """
@no_suspend
pub fn must_not_suspend(ready: Completion) { wait_for_completion(ready) }

fn main() {}
""")
        self.check_failure(no_suspend, "E0220")
        borrow = prefix + """
fn main() -> i64 {
    let values: [3]i64 = [0, 1, 2]
    let view = values[1..3]
    wait_for_completion(Completion.create())
    return view[0]
}
"""
        self.check_failure(self.source("completion_borrow.kova", borrow), "E0912")
        before = self.source("completion_before.kova", borrow.replace(
            "    wait_for_completion(Completion.create())\n    return view[0]",
            "    let value = view[0]\n    wait_for_completion(Completion.create())\n    return value",
        ))
        self.command(self.compiler, "check", before)

    def test_tcp_accept_and_reactor_destroy_may_suspend(self):
        for module, receiver, call in (
            ("net", "TcpListener", "let _accepted = resource.accept() catch { return }"),
            ("io", "Reactor", "resource.destroy()"),
        ):
            with self.subTest(receiver=receiver):
                prefix = f"""import std.{module}.{{{receiver}}}

fn wait(resource: {receiver}) {{ {call} }}
"""
                contract = self.source(f"{module}_contract.kova", prefix + f"""
@no_suspend
@io
pub fn must_not_suspend(resource: {receiver}) {{ wait(resource) }}

fn main() {{}}
""")
                self.check_failure(contract, "E0220")
                borrow = self.source(f"{module}_borrow.kova", prefix + f"""
@io
pub fn read_after_wait(resource: {receiver}) -> i64 {{
    let values: [3]i64 = [0, 1, 2]
    let view = values[1..3]
    wait(resource)
    return view[0]
}}

fn main() {{}}
""")
                self.check_failure(borrow, "E0912")

    def test_plain_check_runs_pir_on_allocation_only_kir(self):
        allocation = self.source("pir-allocation.kova", PIR_ONLY_ALLOC_SOURCE)
        self.assertIn("effect contract violated in", self.check_failure(allocation, "E0219"))

    def test_typed_error_manager_scope_can_suspend_and_return_a_value(self):
        source = self.source("typed_error_scope.kova", """
import std.err.{ServiceErrMgr, StrictErrMgr}

fn suspendable_value() -> i64 {
    return select { tick_ns(0) => 42 }
}

fn main() {
    let service = ServiceErrMgr.new()
    defer service.destroy()
    let strict = StrictErrMgr.new()
    defer strict.destroy()

    let answer = with (err: service) { suspendable_value() }
    assert_eq(answer, 42)
    let other = with (err: strict) { suspendable_value() }
    assert_eq(other, 42)
}
""")
        kir = self.directory / "typed_error_scope.kir"
        self.command(self.compiler, "check", source)
        self.command(self.compiler, "build", source, "-o", self.directory / "typed_error_scope",
                     f"--emit-cbpir={kir}")
        forms = kir.read_text()
        for manager in ("ServiceErrMgr", "StrictErrMgr"):
            self.assertIn(f"$impl.ErrorManager.{manager}.decide", forms)
        self.assertNotIn("(call keel_rt_trap_try_call", forms)
        self.command(self.directory / "typed_error_scope")

    def test_effect_masks_and_no_alloc_violation_survive_kpir_roundtrip(self):
        source = self.source("typed.kova", TYPED_SOURCE)
        kir = self.directory / "typed.kir"
        self.command(self.compiler, "emit-header", source, "-o", self.directory / "typed.h", f"--emit-cbpir={kir}")
        self.source("scc.kir", SCC_KIR)
        driver = self.source("scc.kova", PIR_DRIVER)
        binary = self.directory / "verify-scc"
        self.command(self.compiler, "build", driver, "-o", binary,
                     env=dict(self.env, KEEL_KIR_LOCS="0"))
        self.command(binary)

    def test_arena_peak_tracks_largest_body_across_many_functions(self):
        def peak(function_count):
            bodies = ["package hir_arena_window"]
            for index in range(function_count):
                bodies.append(f"fn probe_{index}(input: i64) -> i64 {{")
                value = "input"
                for step in range(80):
                    binding = f"value_{step}"
                    bodies.append(f"    let {binding} = {value} + 1")
                    value = binding
                tail = f"probe_{index + 1}({value})" if index + 1 < function_count else value
                bodies.extend((f"    return {tail}", "}"))
            bodies.append("fn main() -> i64 { return probe_0(0) }")
            source = self.source(f"window_{function_count}.kova", "\n".join(bodies))
            snapshot = json.loads(self.command(self.compiler, "check", source, "--emit-sema-json", read=True))
            self.assertTrue(snapshot["body_facts_available"])
            self.assertEqual(sum(".probe_" in row["function"] for row in snapshot["inferred_effects"]), function_count)
            return snapshot["fn_hir_arena_high_watermark"]

        small = peak(4)
        wide = peak(64)
        self.assertGreater(small, 0)
        self.assertLess(wide, 2 * 1024 * 1024)
        self.assertLessEqual(wide, small + 64 * 1024)

    def test_semantic_analysis_and_header_parity(self):
        source = self.source("typed.kova", TYPED_SOURCE)
        flags = (self.compiler, "check", source, "--emit-sema-json")
        snapshot = json.loads(self.command(*flags, read=True))
        self.assertEqual(snapshot, json.loads(self.command(*flags, read=True)))
        self.assertTrue(snapshot["body_facts_available"])
        self.assertLess(0, snapshot["fn_hir_arena_high_watermark"])
        self.assertLess(snapshot["fn_hir_arena_high_watermark"], 2 * 1024 * 1024)
        types = {entry.get("type") for entry in snapshot["symbols"]}
        self.assertTrue({"i8", "[3]i16", "usize", "f32", "char"} <= types, types)
        self.assertIn("fn(Packet, usize, f32) -> u32", types)
        self.assertTrue(any(entry["function"].endswith(".main") and entry["may_suspend"]
                            for entry in snapshot["inferred_effects"]))

        analysis = self.directory / "analysis.json"
        self.command(self.compiler, "check", source, f"--emit-analysis={analysis}")
        functions = json.loads(analysis.read_bytes())["functions"]
        self.assertTrue(next(entry for entry in functions if entry["name"] == "main")["effects"]["may_suspend"])
        callback = next(entry for entry in functions if entry["name"] == "apply")["effects"]
        sema_callback = next(entry for entry in snapshot["inferred_effects"] if entry["function"].endswith(".apply"))
        self.assertFalse(callback["may_suspend"])
        for field in ("may_suspend", "may_allocate", "has_side_effects"):
            self.assertEqual(sema_callback[field], callback[field])
        arena_used = next(entry for entry in functions if entry["link_name"] == "$method.ArenaMgr.used")
        self.assertFalse(arena_used["effects"]["may_suspend"])

        header = self.directory / "typed.h"
        kir = self.directory / "typed.kir"
        self.command(self.compiler, "emit-header", source, "-o", header, f"--emit-cbpir={kir}")
        forms = kir.read_text()
        for term in ("(CLOSURE ", "(match_expr ", "(SELECT_WAIT_FAIR ", "(with_expr ", "(INVOKE_NOSUSPEND "):
            self.assertIn(term, forms)
        content = header.read_text()
        self.assertRegex(content, r"int8_t tag;")
        self.assertRegex(content, r"int16_t data\[3\];")
        self.assertRegex(content, r"uint32_t typed_widths\([^;]*size_t n, float f\);")


if __name__ == "__main__":
    unittest.main()
