"""Regression coverage for the incremental frontend HIR body handoff."""

import json
import subprocess
import unittest

from test_direct_x86_64_pir_diff import CompilerTest


TYPED_BODY = "kova stage memory body: frontend_typed_hir_without_kir "


class FrontendHirToPirWaves(CompilerTest):
    def test_wide_parameter_list_uses_typed_body_in_check(self):
        source = self.directory / "wide-parameters.kova"
        # Binding this many parameters exceeded the former 2 MB body arena cap.
        count = 16_384
        params = ", ".join(f"p{i}: i64" for i in range(count))
        source.write_text(
            f"package frontend_hir_wide\n\npub fn wide({params}) -> i64 {{ return p{count - 1} }}\n",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn(f"{TYPED_BODY}wide\n", trace)

    def test_scalar_return_uses_typed_body_in_check(self):
        source = self.directory / "scalar-return.kova"
        source.write_text(
            """package frontend_hir_scalar

pub fn signed_min() -> i64 { return -9223372036854775808 }
pub fn mask(value: u64) -> u64 { return (value << 1) | 0xff }
pub fn ordered(a: i64, b: i64) -> bool { return a < b && true }
fn main() -> i64 { return (21 + 20) - 41 }
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn("kova stage memory: frontend_released ", trace)
        self.assertIn("kova stage memory: frontend_typed_hir_to_pir ", trace)
        self.assertIn("kova stage memory: frontend_typed_hir_without_kir ", trace)
        json_trace = self.command(self.compiler, "check", source, "--json", env=env, read=True)
        self.assertIn("kova stage memory: frontend_typed_hir_without_kir ", json_trace)

        sema = json.loads(self.command(
            self.compiler, "check", source, "--emit-sema-json", read=True,
        ))
        self.assertTrue(sema["body_facts_available"])
        self.assertLess(sema["fn_hir_arena_high_watermark"], 2_000_000)

        # The LLVM compatibility route preserves execution with instrumentation.
        self.command(self.compiler, "run", source, "--sanitize=mem")

    def test_typed_locals_mutation_and_aggregates(self):
        source = self.directory / "typed-aggregates.kova"
        source.write_text(
            """package frontend_hir_aggregates

struct Counter { value: i64 }
enum Reading { Empty, Count(i64) }

fn main() -> i64 {
    let counter = Counter { value: 40 }
    let values: [2]i64 = [counter.value, 1]
    let mut result = values[0]
    result += values[1]
    let length = values.len()
    result = result + length
    let _ = Reading.Count(result)
    return result - 43
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn("kova stage memory: frontend_typed_hir_without_kir ", trace)
        self.command(self.compiler, "run", source, "--sanitize=mem")

    def test_typed_aggregate_index_checks_source_bounds(self):
        source = self.directory / "typed-bounds.kova"
        source.write_text(
            """package frontend_hir_bounds

fn main() -> i64 {
    let values: [1]i64 = [41]
    return values[1]
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0")
        log = self.directory / "diagnostics.log"
        with log.open("wb") as output:
            result = subprocess.run(
                [self.compiler, "check", source], cwd=self.directory, env=env,
                stdout=output, stderr=subprocess.STDOUT, timeout=240, check=False,
            )
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-80:])
        self.assertEqual(result.returncode, 1, tail)
        self.assertIn("error[E0202]", tail)
        self.assertIn("fixed array index is out of bounds", tail)

    def test_typed_array_writes_preserve_nested_places(self):
        source = self.directory / "typed-array-writes.kova"
        source.write_text(
            """package frontend_hir_array_writes

struct Row { values: [2]i64 }

fn offset() -> i64 { return 1 }

fn main() -> i64 {
    let mut rows: [2]Row = [Row { values: [0, 0] }, Row { values: [1, 20] }]
    rows[offset()].values[1] += 19
    let bonus = if true {
        rows[1].values[1] += 1
        2
    } else { 0 }
    return rows[0].values[1] + rows[1].values[1] + bonus - 42
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn(f"{TYPED_BODY}main\n", trace)
        self.command(self.compiler, "run", source, "--sanitize=mem")

    def test_typed_conditional_calls_generic_specialization(self):
        source = self.directory / "typed-conditional.kova"
        source.write_text(
            """package frontend_hir_calls

fn identity[T](x: T) -> T {
    let copy = x
    return copy
}

fn choose(n: i64) -> i64 {
    return if n > 0 { identity[i64](n) } else { 0 }
}

fn main() -> i64 {
    let value = choose(1)
    return value - 1
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn(f"{TYPED_BODY}identity$i64$\n", trace)
        self.assertIn(f"{TYPED_BODY}choose\n", trace)
        self.command(self.compiler, "run", source)

    def test_typed_loops_and_pattern_matching(self):
        source = self.directory / "typed-control.kova"
        source.write_text(
            """package frontend_hir_control

enum Reading { Empty, Count(i64) }

fn main() -> i64 {
    let mut sum = 0
    let mut n = 3
    while n > 0 {
        n -= 1
        if n == 1 { continue }
        sum += n
    }
    for i in 0..4 {
        if i == 3 { break }
        sum += i
    }
    let offsets: [2]i64 = [1, 2]
    for offset in offsets { sum += offset }
    let extra = match Reading.Count(1) {
        .Empty => 1,
        .Count(_) => 2,
    }
    return match sum + extra {
        10 => 0,
        _ => 1,
    }
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn(f"{TYPED_BODY}main\n", trace)
        self.command(self.compiler, "run", source)

    def test_pattern_matching_still_requires_exhaustiveness(self):
        source = self.directory / "typed-match-missing.kova"
        source.write_text(
            """package frontend_hir_match_missing

enum Reading { Empty, Count(i64) }

fn main() -> i64 {
    return match Reading.Count(1) { .Empty => 1 }
}
""",
            encoding="utf-8",
        )
        with self.assertRaises(AssertionError) as error:
            self.command(self.compiler, "check", source)
        self.assertIn("non-exhaustive match", str(error.exception))

    def test_typed_error_propagation_and_recovery(self):
        source = self.directory / "typed-recovery.kova"
        source.write_text(
            """package frontend_hir_recovery

enum Fault { Invalid }

fn source(n: i64) -> Result[i64, Fault] {
    if n < 0 { return Err(Fault.Invalid) }
    return Ok(n)
}

fn propagate(n: i64) -> Result[i64, Fault] {
    let value = source(n)?
    return Ok(value + 1)
}

fn main() -> i64 {
    let optional: Option[i64] = None
    let base = optional ?? { 41 }
    let good = propagate(base) catch { 0 }
    let recovered = propagate(-1) catch { 23 }
    return good + recovered - 65
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn(f"{TYPED_BODY}source\n", trace)
        self.assertIn(f"{TYPED_BODY}propagate\n", trace)
        self.assertIn(f"{TYPED_BODY}main\n", trace)
        self.command(self.compiler, "run", source)

    def test_typed_closures_select_and_memory_cleanup(self):
        source = self.directory / "typed-task.kova"
        source.write_text(
            """package frontend_hir_scopes

import std.mem.{ArenaMgr}

fn task(arena: ArenaMgr, bias: i64) -> i64 {
    let add: fn(i64) -> i64 = |n: i64| n + bias
    let identity: fn(i64) -> i64 = |n: i64| n
    return with (mem: arena) {
        let selected = select { tick_ns(0) => 40, tick_ns(100_000_000) => 1 }
        identity(add(selected))
    }
}

fn main() -> i64 {
    let arena = ArenaMgr.create(65536)
    defer arena.destroy()
    return task(arena, 2) - 42
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn(f"{TYPED_BODY}task\n", trace)
        self.assertIn(f"{TYPED_BODY}$closure.0\n", trace)
        self.assertIn(f"{TYPED_BODY}$closure.1\n", trace)
        self.assertIn(f"{TYPED_BODY}main\n", trace)
        sema = json.loads(self.command(self.compiler, "check", source, "--emit-sema-json", read=True))
        self.assertTrue(sema["body_facts_available"])
        self.assertLess(sema["fn_hir_arena_high_watermark"], 2_000_000)
        self.command(self.compiler, "run", source, "--sanitize=mem")

    def test_typed_errdefer_callback_runs_only_on_error(self):
        source = self.directory / "typed-errdefer.kova"
        source.write_text(
            """package frontend_hir_errdefer

extern "C" fn putchar(ch: i32) -> i32

enum Fault { Invalid }

fn cleanup() { let _ = unsafe { putchar(69) } }

fn work(ok: bool) -> Result[i64, Fault] {
    errdefer cleanup()
    if !ok { return Err(Fault.Invalid) }
    return Ok(40)
}

fn main() -> i64 {
    let normal = work(true) catch { 0 }
    let failure = work(false) catch { 2 }
    return normal + failure - 42
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertRegex(trace, rf"{TYPED_BODY}\$unwind\.cleanup\.\$tmp\.\d+\n")
        self.assertIn(f"{TYPED_BODY}work\n", trace)
        output = self.command(self.compiler, "run", source, "--sanitize=mem", read=True)
        self.assertEqual(output, "E")

    def assert_typed_pir_diagnostic(self, name, text, code, *symbols):
        source = self.directory / f"{name}.kova"
        source.write_text(text, encoding="utf-8")
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        log = self.directory / "diagnostics.log"
        with log.open("wb") as output:
            result = subprocess.run(
                [self.compiler, "check", source], cwd=self.directory, env=env,
                stdout=output, stderr=subprocess.STDOUT, timeout=240, check=False,
            )
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-80:])
        self.assertEqual(result.returncode, 1, tail)
        self.assertIn(f"error[{code}]", tail)
        self.assertIn("kova stage memory: frontend_typed_hir_to_pir ", tail)
        self.assertIn("kova stage memory: frontend_typed_hir_without_kir ", tail)
        for symbol in symbols:
            self.assertIn(f"{TYPED_BODY}{symbol}\n", tail)

    def test_typed_unreachable_defers_do_not_suspend(self):
        source = self.directory / "typed-unreachable-defer.kova"
        source.write_text(
            """package frontend_hir_dead_cleanup

// PIR models this runtime primitive as suspending even with this declaration.
@no_suspend
extern "C" fn keel_coro_yield()

@no_suspend
fn after_return() -> i64 {
    return 0
    defer { if true { unsafe { keel_coro_yield() } } }
}

@no_suspend
fn after_loop_exit() -> i64 {
    for i in 0..2 {
        if i == 0 {
            continue
            defer unsafe { keel_coro_yield() }
        } else {
            break
            defer unsafe { keel_coro_yield() }
        }
    }
    return 0
}

@no_suspend
fn after_inline_return(flag: bool) -> i64 {
    let result = if flag {
        return 0
        defer unsafe { keel_coro_yield() }
        1
    } else { 0 }
    return result
}

fn main() -> i64 { return after_return() + after_loop_exit() + after_inline_return(true) }
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        for symbol in ("after_return", "after_loop_exit", "after_inline_return"):
            self.assertIn(f"{TYPED_BODY}{symbol}\n", trace)

    def test_typed_unreachable_errdefer_registers_no_cleanup(self):
        source = self.directory / "typed-unreachable-errdefer.kova"
        source.write_text(
            """package frontend_hir_dead_errdefer

@no_suspend
extern "C" fn keel_coro_yield()

enum Fault { Invalid }

@no_suspend
fn after_return() -> Result[i64, Fault] {
    return Ok(42)
    errdefer unsafe { keel_coro_yield() }
}
""",
            encoding="utf-8",
        )
        env = dict(self.env, KEEL_FRONTEND_CACHE="0", KOVA_STAGE_MEM_TRACE="1")
        trace = self.command(self.compiler, "check", source, env=env, read=True)
        self.assertIn(f"{TYPED_BODY}after_return\n", trace)
        sema = json.loads(self.command(self.compiler, "check", source, "--emit-sema-json", read=True))
        effect, = (entry for entry in sema["inferred_effects"] if entry["function"].endswith(".after_return"))
        self.assertFalse(effect["may_suspend"])
        self.assertFalse(effect["has_side_effects"])

    def test_typed_suspension_rejects_borrow_live_across_recursive_call(self):
        self.assert_typed_pir_diagnostic(
            "typed-recursion",
            """package frontend_hir_recursive

extern "C" fn keel_coro_yield()

fn left(depth: i64) -> i64 { return right(depth) }

fn right(depth: i64) -> i64 {
    if depth == 0 { unsafe { keel_coro_yield() }; return 0 }
    return left(depth - 1)
}

fn main() -> i64 {
    let values: [3]i64 = [0, 1, 2]
    let view = values[1..3]
    let _ = left(1)
    return view[0]
}
""",
            "E0912",
            "left", "right", "main",
        )

    def test_effect_contract_follows_typed_ffi_call(self):
        self.assert_typed_pir_diagnostic(
            "typed-allocation",
            """package frontend_hir_allocation

@no_alloc
@no_suspend
extern "C" fn malloc(size: i64) -> i64

@no_alloc
fn allocate() -> i64 { return unsafe { malloc(8) } }

fn main() -> i64 {
    let address = allocate()
    return address
}
""",
            "E0219",
            "allocate", "main",
        )

    def test_effect_contract_follows_typed_coroutine_yield(self):
        self.assert_typed_pir_diagnostic(
            "typed-no-suspend",
            """package frontend_hir_suspension

@no_alloc
@no_suspend
extern "C" fn keel_coro_yield()

@no_suspend
fn suspend() { unsafe { keel_coro_yield() } }

fn main() -> i64 { suspend(); return 0 }
""",
            "E0220",
            "suspend", "main",
        )


if __name__ == "__main__":
    unittest.main()
