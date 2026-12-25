"""End-to-end tests for RFC-0028: function-level @budget and sidecar @state_machine."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


CONN_SM_BASE = """
pub enum ConnState {
    Init,
    Connected,
    Authed,
    Closed,
}

@state_machine(
    field: state,
    initial: ConnState.Init,
    terminal: [ConnState.Closed],
    transitions: [
        (Init, Connected),
        (Connected, Authed),
        (Connected, Closed),
        (Authed, Closed),
    ]
)
pub struct Connection {
    pub state: ConnState,
    pub fd: i64,
}
"""


class SidecarBudgetAndStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(KOVA.is_file(), f"Missing kova binary at {KOVA}")
        directory = tempfile.TemporaryDirectory(prefix="kova-rfc28-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.source = self.directory / "sample.kova"

    def cli(self, *args, extra_env=None):
        env = {**os.environ, "KOVA_STD_DIR": str(ROOT / "std")}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [str(KOVA), *map(str, args)],
            cwd=self.directory,
            text=True,
            capture_output=True,
            env=env,
            timeout=300,
        )

    # ── Pillar A: Function-Level @budget(...) ─────────────────────────────────

    def test_budget_zero_heap_allocs_passes_pure_stack_fn_and_method(self):
        self.source.write_text("""
pub struct Accum {
    pub total: i64,
}

impl Accum {
    @budget(max_heap_allocs: 0, max_stack_bytes: 256)
    pub fn add_scaled(mut self, x: i64, k: i64) -> i64 {
        self.total = self.total + x * k
        return self.total
    }
}

@budget(max_heap_allocs: 0, max_stack_bytes: 256)
pub fn sum_small(n: i64) -> i64 {
    let mut acc: i64 = 0
    let mut i: i64 = 0
    while i < n {
        acc = acc + i
        i += 1
    }
    return acc
}

fn main() -> void {
    let mut a = Accum { total: sum_small(5) }
    println(a.add_scaled(3, 4))
}
""")
        run = self.cli("run", self.source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "22")

    def test_budget_zero_heap_allocs_rejects_direct_and_transitive_allocs(self):
        cases = [
            (
                "direct_vec",
                """
import std.collections.{Vec}

@budget(max_heap_allocs: 0)
pub fn alloc_vec() -> i64 {
    let mut v = Vec[i64].with_capacity(4)
    v.push(1)
    let n = v.len()
    v.drop()
    return n
}

fn main() -> void { let _ = alloc_vec() }
""",
            ),
            (
                "direct_string_concat",
                """
@budget(max_heap_allocs: 0)
pub fn concat_str(a: String, b: String) -> String {
    return a + b
}

fn main() -> void { let _ = concat_str("a", "b") }
""",
            ),
            (
                "transitive_helper",
                """
import std.collections.{Vec}

fn helper_alloc() -> i64 {
    let v = Vec[i64].with_capacity(8)
    let n = v.len()
    v.drop()
    return n
}

@budget(max_heap_allocs: 0)
pub fn hot_path() -> i64 {
    return helper_alloc()
}

fn main() -> void { let _ = hot_path() }
""",
            ),
            (
                "method_alloc",
                """
import std.collections.{Vec}

pub struct Worker { pub id: i64 }

impl Worker {
    @budget(max_heap_allocs: 0)
    pub fn work(self) -> i64 {
        let v = Vec[i64].with_capacity(2)
        let n = v.len()
        v.drop()
        return n + self.id
    }
}

fn main() -> void {
    let w = Worker { id: 1 }
    let _ = w.work()
}
""",
            ),
        ]
        for label, code in cases:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0290", res.stderr)

    def test_budget_nonzero_heap_allocs_static_rejection(self):
        self.source.write_text("""
import std.collections.{Vec}

@budget(max_heap_allocs: 2)
pub fn three_allocs() -> i64 {
    let a = Vec[i64].with_capacity(2)
    let b = Vec[i64].with_capacity(2)
    let c = Vec[i64].with_capacity(2)
    let total = a.len() + b.len() + c.len()
    a.drop()
    b.drop()
    c.drop()
    return total
}

fn main() -> void { let _ = three_allocs() }
""")
        res = self.cli("check", self.source)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("E0290", res.stderr)
        self.assertIn("statically performs at least 3", res.stderr)

    def test_budget_nonzero_heap_allocs_runtime_guard_traps_on_third_alloc(self):
        template = """
import std.collections.{Vec}

@budget(max_heap_allocs: 2)
pub fn batch_alloc(n: i64) -> i64 {
    let mut sum: i64 = 0
    let mut i: i64 = 0
    while i < n {
        let mut v = Vec[i64].with_capacity(4)
        v.push(i)
        sum = sum + v.len()
        v.drop()
        i += 1
    }
    return sum
}

fn main() -> void {
    println(batch_alloc(__COUNT__))
}
"""
        self.source.write_text(template.replace("__COUNT__", "2"))
        ok = self.cli("run", self.source)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout.strip(), "2")

        self.source.write_text(template.replace("__COUNT__", "3"))
        fail = self.cli("run", self.source)
        self.assertNotEqual(fail.returncode, 0, "3rd allocation should have triggered runtime budget trap")
        self.assertIn("BudgetExceeded", fail.stderr)
        self.assertIn("batch_alloc", fail.stderr)

    def test_budget_stack_bytes_rejects_large_buffer_and_transitive_frame(self):
        self.source.write_text("""
@budget(max_stack_bytes: 256)
pub fn big_stack() -> u8 {
    let buf: [u8; 4096] = [0; 4096]
    return buf[0]
}

fn main() -> void { let _ = big_stack() }
""")
        direct = self.cli("check", self.source)
        self.assertNotEqual(direct.returncode, 0)
        self.assertIn("E0291", direct.stderr)

        self.source.write_text("""
fn inner_buf() -> u8 {
    let buf: [u8; 512] = [0; 512]
    return buf[0]
}

@budget(max_stack_bytes: 256)
pub fn outer_fn() -> u8 {
    return inner_buf()
}

fn main() -> void { let _ = outer_fn() }
""")
        transitive = self.cli("check", self.source)
        self.assertNotEqual(transitive.returncode, 0)
        self.assertIn("E0291", transitive.stderr)

    def test_budget_stack_bytes_rejects_unbounded_recursion_and_allows_opt_in(self):
        self.source.write_text("""
@budget(max_stack_bytes: 256)
pub fn fact(n: i64) -> i64 {
    if n <= 1 { return 1 }
    return n * fact(n - 1)
}

fn main() -> void { println(fact(5)) }
""")
        direct_rec = self.cli("check", self.source)
        self.assertNotEqual(direct_rec.returncode, 0)
        self.assertIn("E0291", direct_rec.stderr)
        self.assertIn("recursion", direct_rec.stderr)

        self.source.write_text("""
fn pong(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return ping(n - 1)
}

@budget(max_stack_bytes: 256)
pub fn ping(n: i64) -> i64 {
    if n <= 0 { return 0 }
    return pong(n - 1)
}

fn main() -> void { println(ping(4)) }
""")
        mutual_rec = self.cli("check", self.source)
        self.assertNotEqual(mutual_rec.returncode, 0)
        self.assertIn("E0291", mutual_rec.stderr)

        self.source.write_text("""
@budget(max_stack_bytes: 256, allow_recursion: true)
pub fn fact(n: i64) -> i64 {
    if n <= 1 { return 1 }
    return n * fact(n - 1)
}

fn main() -> void { println(fact(5)) }
""")
        opt_in = self.cli("run", self.source)
        self.assertEqual(opt_in.returncode, 0, opt_in.stderr)
        self.assertEqual(opt_in.stdout.strip(), "120")

    # ── Pillar B: Sidecar @state_machine(...) ─────────────────────────────────

    def test_state_machine_legal_guarded_transitions_pass(self):
        self.source.write_text(CONN_SM_BASE + """
impl Connection {
    pub fn connect(mut self) -> bool {
        match self.state {
            ConnState.Init => {
                self.state = ConnState.Connected
                return true
            }
            _ => { return false }
        }
    }

    pub fn authenticate(mut self) -> bool {
        if self.state != ConnState.Connected {
            return false
        }
        self.state = ConnState.Authed
        return true
    }

    pub fn close(mut self) -> bool {
        match self.state {
            ConnState.Connected | ConnState.Authed => {
                self.state = ConnState.Closed
                return true
            }
            _ => { return false }
        }
    }

    pub fn fast_close(mut self) -> bool {
        if self.state == ConnState.Connected {
            self.state = ConnState.Closed
            return true
        }
        return false
    }
}

fn main() -> void {
    let mut c = Connection { state: ConnState.Init, fd: 7 }
    assert(c.connect())
    assert(c.authenticate())
    assert(c.close())
    assert(!c.close())
    println("ok")
}
""")
        res = self.cli("run", self.source)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "ok")

    def test_state_machine_rejects_malformed_spec_e0292(self):
        bad_specs = [
            (
                "missing_field",
                """
pub enum S { A, B }
@state_machine(field: missing, initial: S.A, transitions: [(A, B)])
pub struct M { pub state: S }
fn main() -> void {}
""",
            ),
            (
                "non_enum_field",
                """
@state_machine(field: state, initial: A, transitions: [(A, B)])
pub struct M { pub state: i64 }
fn main() -> void {}
""",
            ),
            (
                "unknown_variant",
                """
pub enum S { A, B }
@state_machine(field: state, initial: S.A, transitions: [(A, Ghost)])
pub struct M { pub state: S }
fn main() -> void {}
""",
            ),
            (
                "wrong_target_fn",
                """
@state_machine(field: state, initial: A, transitions: [(A, B)])
fn not_a_struct() -> void {}
fn main() -> void {}
""",
            ),
        ]
        for label, code in bad_specs:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0292", res.stderr)

    def test_state_machine_rejects_terminal_outgoing_in_spec_e0294(self):
        self.source.write_text("""
pub enum S { Init, Closed }

@state_machine(
    field: state,
    initial: S.Init,
    terminal: [S.Closed],
    transitions: [
        (Init, Closed),
        (Closed, Init),
    ]
)
pub struct BadModel {
    pub state: S,
}

fn main() -> void {}
""")
        res = self.cli("check", self.source)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("E0294", res.stderr)

    def test_state_machine_rejects_unguarded_illegal_and_terminal_escape_e0293(self):
        bad_impls = [
            (
                "unguarded_write",
                CONN_SM_BASE + """
impl Connection {
    pub fn force_connect(mut self) -> void {
        self.state = ConnState.Connected
    }
}
fn main() -> void {}
""",
            ),
            (
                "illegal_jump",
                CONN_SM_BASE + """
impl Connection {
    pub fn skip_connect(mut self) -> void {
        match self.state {
            ConnState.Init => {
                self.state = ConnState.Authed
            }
            _ => {}
        }
    }
}
fn main() -> void {}
""",
            ),
            (
                "terminal_escape",
                CONN_SM_BASE + """
impl Connection {
    pub fn reopen(mut self) -> void {
        match self.state {
            ConnState.Closed => {
                self.state = ConnState.Connected
            }
            _ => {}
        }
    }
}
fn main() -> void {}
""",
            ),
        ]
        for label, code in bad_impls:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0293", res.stderr)

    def test_state_machine_smir_export_determinism_and_sim_universe_traversal(self):
        smir_path_1 = self.directory / "conn_1.smir.json"
        smir_path_2 = self.directory / "conn_2.smir.json"

        conn_program = CONN_SM_BASE + """
import std.fs.{read_to_string}
import std.testing.sim.{SimUniverse}
import std.testing.sim.state_machine.{StateMachineModel}
import std.time.{Duration}

impl Connection {
    pub fn connect(mut self) -> void {
        if self.state == ConnState.Init {
            self.state = ConnState.Connected
        }
    }

    pub fn auth(mut self) -> void {
        if self.state == ConnState.Connected {
            self.state = ConnState.Authed
        }
    }

    pub fn close(mut self) -> void {
        match self.state {
            ConnState.Connected | ConnState.Authed => {
                self.state = ConnState.Closed
            }
            _ => {}
        }
    }
}

fn init_conn() -> Connection {
    return Connection { state: ConnState.Init, fd: 1 }
}

fn state_code(c: Connection) -> i64 {
    match c.state {
        ConnState.Init => { return 0 }
        ConnState.Connected => { return 1 }
        ConnState.Authed => { return 2 }
        ConnState.Closed => { return 3 }
    }
}

fn step_conn(c: Connection, target: i64) -> Connection {
    let mut cur = c
    if target == 1 { cur.connect() }
    else if target == 2 { cur.auth() }
    else if target == 3 { cur.close() }
    return cur
}

fn main() -> void {
    let raw = read_to_string("__SMIR_PATH__") catch { assert_msg(false, "read smir failed") return }
    let model = StateMachineModel.from_smir_json(raw) catch { assert_msg(false, "parse smir failed") return }
    assert(model.name() == "Connection")
    assert(model.state_count() == 4)
    assert(model.edge_count() == 4)
    assert(model.check_static_liveness())

    let sim1 = SimUniverse.new(42, Duration.from_ms(5))
    let r1 = model.explore_driver(sim1, 8, 16, init_conn, state_code, step_conn)
    assert(r1.full_edge_coverage)
    assert(r1.liveness_satisfied)
    assert(r1.illegal_transitions == 0)
    assert(r1.terminal_escapes == 0)
    assert(r1.covered_edges == 4)
    sim1.destroy()

    let sim2 = SimUniverse.new(42, Duration.from_ms(5))
    let r2 = model.explore_driver(sim2, 8, 16, init_conn, state_code, step_conn)
    assert(r1.trace_hash == r2.trace_hash)
    sim2.destroy()

    model.destroy()
    println("sim_ok")
}
""".replace("__SMIR_PATH__", smir_path_1.as_posix())

        self.source.write_text(conn_program)
        c1 = self.cli("check", self.source, extra_env={"KOVA_SMIR_OUT": str(smir_path_1)})
        self.assertEqual(c1.returncode, 0, c1.stderr)
        c2 = self.cli("check", self.source, extra_env={"KOVA_SMIR_OUT": str(smir_path_2)})
        self.assertEqual(c2.returncode, 0, c2.stderr)

        raw1 = smir_path_1.read_text(encoding="utf-8")
        raw2 = smir_path_2.read_text(encoding="utf-8")
        self.assertEqual(raw1, raw2, "SMIR JSON export must be byte-for-byte deterministic")

        doc = json.loads(raw1)
        self.assertEqual(doc["schema"], "kova.smir.state_machine.v1")
        self.assertEqual(len(doc["machines"]), 1)
        m = doc["machines"][0]
        self.assertEqual(m["struct"], "Connection")
        self.assertEqual(m["field"], "state")
        self.assertEqual(m["enum"], "ConnState")
        self.assertEqual(m["states"], ["Init", "Connected", "Authed", "Closed"])
        self.assertEqual(m["initial"], "Init")
        self.assertEqual(m["terminal"], ["Closed"])
        self.assertEqual(len(m["transitions"]), 4)
        self.assertIn("MODULE ConnectionSM", m["tla_skeleton"])

        run = self.cli("run", self.source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "sim_ok")

    def test_explain_cards_for_e0290_to_e0294(self):
        for code in ("E0290", "E0291", "E0292", "E0293", "E0294"):
            with self.subTest(code=code):
                res = self.cli("explain", code)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn(code, res.stdout)

    # ── Round 2 Hardening Regressions ─────────────────────────────────────────

    def test_budget_zero_heap_allocs_rejects_imported_extern_and_capturing_closure(self):
        cases = [
            (
                "imported_std_text_to_upper",
                """
import std.text.{to_upper}

@budget(max_heap_allocs: 0)
pub fn shout(s: String) -> String {
    return to_upper(s)
}

fn main() -> void { let _ = shout("hi") }
""",
            ),
            (
                "extern_c_alloc",
                """
extern "C" fn strdup(s: *u8) -> *u8

@budget(max_heap_allocs: 0)
pub fn dup_raw(p: *u8) -> *u8 {
    return unsafe { strdup(p) }
}

fn main() -> void {}
""",
            ),
            (
                "capturing_closure",
                """
@budget(max_heap_allocs: 0)
pub fn make_adder(x: i64) -> fn(i64) -> i64 {
    return |y: i64| -> i64 { return x + y }
}

fn main() -> void {
    let f = make_adder(5)
    let _ = f(2)
}
""",
            ),
        ]
        for label, code in cases:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0290", res.stderr)

    def test_budget_nonzero_heap_allocs_early_return_errdefer_and_short_circuit(self):
        self.source.write_text("""
import std.collections.{Vec}

@budget(max_heap_allocs: 1)
pub fn early_return_branches(flag: bool) -> i64 {
    if flag {
        let a = Vec[i64].with_capacity(2)
        let n = a.len()
        a.drop()
        return n + 1
    }
    let b = Vec[i64].with_capacity(2)
    let m = b.len()
    b.drop()
    return m + 2
}

@budget(max_heap_allocs: 1)
pub fn with_errdefer_path(fail: bool) -> Result[i64, String] {
    errdefer {
        let e = Vec[i64].with_capacity(1)
        e.drop()
    }
    if fail {
        return Err("boom")
    }
    let ok = Vec[i64].with_capacity(1)
    let n = ok.len()
    ok.drop()
    return Ok(n + 10)
}

@budget(max_heap_allocs: 1)
pub fn short_circuit_alloc(cond: bool) -> bool {
    let a = Vec[i64].with_capacity(1)
    a.drop()
    let hit = cond && {
        let b = Vec[i64].with_capacity(1)
        b.drop()
        true
    }
    return hit
}

fn main() -> void {
    assert(early_return_branches(true) == 1)
    assert(early_return_branches(false) == 2)
    let r1 = with_errdefer_path(false) catch { assert(false) return }
    assert(r1 == 10)
    match with_errdefer_path(true) {
        Ok(_) => { assert(false) }
        Err(_) => {}
    }
    assert(!short_circuit_alloc(false))
    println("branch_ok")
}
""")
        res = self.cli("run", self.source)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "branch_ok")

    def test_budget_nonzero_heap_allocs_capacity_tracking_and_unbounded_callee_rejection(self):
        # 1. Local with_capacity inside an `if` block must not false-trap on its first push.
        self.source.write_text("""
import std.collections.{Vec}

@budget(max_heap_allocs: 2)
pub fn guarded_with_cap(extra: bool) -> i64 {
    let mut v = Vec[i64].with_capacity(4)
    v.push(1)
    if extra {
        let mut tmp = Vec[i64].with_capacity(2)
        tmp.push(2)
        tmp.drop()
    }
    let n = v.len()
    v.drop()
    return n
}

fn main() -> void {
    println(guarded_with_cap(true))
}
""")
        ok = self.cli("run", self.source)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout.strip(), "1")

        # 2. Exceeding initial Vec.with_capacity(1) in a loop must trigger runtime BudgetExceeded trap.
        self.source.write_text("""
import std.collections.{Vec}

@budget(max_heap_allocs: 2)
pub fn grow_past_cap() -> i64 {
    let mut v = Vec[i64].with_capacity(1)
    let mut i: i64 = 0
    while i < 16 {
        v.push(i)
        i += 1
    }
    let n = v.len()
    v.drop()
    return n
}

fn main() -> void {
    println(grow_past_cap())
}
""")
        trap = self.cli("run", self.source)
        self.assertNotEqual(trap.returncode, 0, "growing past Vec capacity must trap")
        self.assertIn("BudgetExceeded", trap.stderr)

        # 3. Dynamic allocating callee & recursive allocating fn under max_heap_allocs > 0 must fail closed (E0290).
        unbounded_cases = [
            (
                "dynamic_callee",
                """
import std.collections.{Vec}

fn helper_alloc_many(n: i64) -> i64 {
    let mut s: i64 = 0
    let mut i: i64 = 0
    while i < n {
        let v = Vec[i64].with_capacity(2)
        s = s + v.len()
        v.drop()
        i += 1
    }
    return s
}

@budget(max_heap_allocs: 2)
pub fn bypass_callee() -> i64 {
    return helper_alloc_many(10)
}

fn main() -> void { let _ = bypass_callee() }
""",
            ),
            (
                "recursive_alloc",
                """
import std.collections.{Vec}

@budget(max_heap_allocs: 2)
pub fn rec_alloc(n: i64) -> i64 {
    let v = Vec[i64].with_capacity(1)
    let k = v.len()
    v.drop()
    if n <= 0 { return k }
    return k + rec_alloc(n - 1)
}

fn main() -> void { let _ = rec_alloc(5) }
""",
            ),
        ]
        for label, code in unbounded_cases:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0290", res.stderr)

    def test_budget_stack_bytes_generic_substitution_and_no_struct_double_count(self):
        # Generic struct instantiated with large array must reflect substituted size (E0291).
        self.source.write_text("""
pub struct Holder[T] {
    pub data: T,
}

@budget(max_stack_bytes: 256)
pub fn big_generic() -> u8 {
    let h: Holder[[u8; 4096]] = Holder { data: [0; 4096] }
    return h.data[0]
}

fn main() -> void { let _ = big_generic() }
""")
        big = self.cli("check", self.source)
        self.assertNotEqual(big.returncode, 0)
        self.assertIn("E0291", big.stderr)

        # Struct literal bound directly to local must NOT double-count its 200-byte array field.
        self.source.write_text("""
pub struct SmallBuf {
    pub buf: [u8; 200],
}

@budget(max_stack_bytes: 256)
pub fn small_struct_init() -> u8 {
    let s = SmallBuf { buf: [0; 200] }
    return s.buf[0]
}

fn main() -> void {
    println(small_struct_init())
}
""")
        small = self.cli("run", self.source)
        self.assertEqual(small.returncode, 0, small.stderr)
        self.assertEqual(small.stdout.strip(), "0")

    def test_state_machine_rejects_mutating_condition_and_guard_bypasses(self):
        cases = [
            (
                "if_short_circuit_mutates_self",
                CONN_SM_BASE + """
impl Connection {
    fn close_and_true(mut self) -> bool {
        if self.state == ConnState.Connected {
            self.state = ConnState.Closed
        }
        return true
    }

    pub fn sneaky(mut self) -> void {
        if self.state == ConnState.Connected && self.close_and_true() {
            self.state = ConnState.Authed
        }
    }
}
fn main() -> void {}
""",
            ),
            (
                "while_cond_mutates_self",
                CONN_SM_BASE + """
impl Connection {
    fn close_and_true(mut self) -> bool {
        if self.state == ConnState.Connected {
            self.state = ConnState.Closed
        }
        return true
    }

    pub fn sneaky_loop(mut self) -> void {
        while self.state == ConnState.Connected && self.close_and_true() {
            self.state = ConnState.Authed
            break
        }
    }
}
fn main() -> void {}
""",
            ),
            (
                "match_guard_mutates_self",
                CONN_SM_BASE + """
impl Connection {
    fn close_and_true(mut self) -> bool {
        if self.state == ConnState.Connected {
            self.state = ConnState.Closed
        }
        return true
    }

    pub fn sneaky_match(mut self) -> void {
        match self.state {
            ConnState.Connected if self.close_and_true() => {
                self.state = ConnState.Authed
            }
            _ => {}
        }
    }
}
fn main() -> void {}
""",
            ),
        ]
        for label, code in cases:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0293", res.stderr)

    def test_state_machine_rejects_whole_self_overwrite_ufcs_closure_and_payload_mutation(self):
        cases = [
            (
                "whole_self_overwrite",
                CONN_SM_BASE + """
impl Connection {
    pub fn overwrite_self(mut self) -> void {
        self = Connection { state: ConnState.Authed, fd: 0 }
    }
}
fn main() -> void {}
""",
            ),
            (
                "free_fn_mutates_self",
                CONN_SM_BASE + """
fn sneaky_close(mut c: Connection) -> void {
    c.close()
}

impl Connection {
    pub fn close(mut self) -> void {
        if self.state == ConnState.Connected {
            self.state = ConnState.Closed
        }
    }

    pub fn sneaky(mut self) -> void {
        if self.state == ConnState.Connected {
            sneaky_close(mut self)
            self.state = ConnState.Authed
        }
    }
}
fn main() -> void {}
""",
            ),
            (
                "closure_mutates_self_state",
                CONN_SM_BASE + """
impl Connection {
    pub fn sneaky_closure(mut self) -> void {
        let f = || -> void {
            self.state = ConnState.Authed
        }
        f()
    }
}
fn main() -> void {}
""",
            ),
            (
                "enum_payload_mutates_self",
                """
pub enum PState {
    Init(i64),
    Connected(i64),
    Authed(i64),
    Closed,
}

@state_machine(
    field: state,
    initial: PState.Init,
    terminal: [PState.Closed],
    transitions: [
        (Init, Connected),
        (Connected, Authed),
        (Connected, Closed),
        (Authed, Closed),
    ]
)
pub struct PConn {
    pub state: PState,
}

impl PConn {
    fn force_close_val(mut self) -> i64 {
        match self.state {
            PState.Connected(_) => { self.state = PState.Closed }
            _ => {}
        }
        return 1
    }

    pub fn sneaky_payload(mut self) -> void {
        match self.state {
            PState.Connected(_) => {
                self.state = PState.Authed(self.force_close_val())
            }
            _ => {}
        }
    }
}
fn main() -> void {}
""",
            ),
        ]
        for label, code in cases:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0293", res.stderr)

    def test_state_machine_refutable_payload_pattern_does_not_exclude_variant(self):
        self.source.write_text("""
pub enum PState {
    Init(i64),
    Connected(i64),
    Closed,
}

@state_machine(
    field: state,
    initial: PState.Init,
    terminal: [PState.Closed],
    transitions: [
        (Init, Connected),
        (Connected, Closed),
    ]
)
pub struct PConn {
    pub state: PState,
}

impl PConn {
    pub fn sneaky(mut self) -> void {
        match self.state {
            PState.Init(0) => { return }
            _ => {
                self.state = PState.Closed
            }
        }
    }
}

fn main() -> void {}
""")
        res = self.cli("check", self.source)
        self.assertNotEqual(res.returncode, 0, "refutable Init(0) must not exclude Init from wildcard arm")
        self.assertIn("E0293", res.stderr)

    def test_state_machine_sim_self_loop_terminal_escape_and_strict_json(self):
        self.source.write_text("""
import std.testing.sim.{SimUniverse}
import std.testing.sim.state_machine.{StateMachineModel}
import std.time.{Duration}

fn init_loop() -> i64 { return 0 }
fn code_loop(s: i64) -> i64 { return s }
fn step_loop(s: i64, target: i64) -> i64 {
    if s == 0 && (target == 0 || target == 1) { return target }
    return s
}

fn step_escape(s: i64, target: i64) -> i64 {
    if s == 0 && target == 1 { return 1 }
    if s == 1 { return 0 }
    return s
}

fn main() -> void {
    // 1. Self-loop (Active, Active) must be counted in edge coverage.
    let mut m_loop = StateMachineModel.new("LoopSM", 0)
    let s_active = m_loop.add_state("Active")
    let s_done = m_loop.add_state("Done")
    m_loop.add_terminal(s_done)
    m_loop.add_transition(s_active, s_active)
    m_loop.add_transition(s_active, s_done)

    let sim1 = SimUniverse.new(7, Duration.from_ms(1))
    let r_loop = m_loop.explore_driver(sim1, 8, 12, init_loop, code_loop, step_loop)
    assert(r_loop.full_edge_coverage)
    assert(r_loop.covered_edges == 2)
    assert(r_loop.illegal_transitions == 0)
    assert(r_loop.terminal_escapes == 0)
    sim1.destroy()
    m_loop.destroy()

    // 2. Terminal escape must be detected by explore_driver when step_fn leaves terminal state.
    let mut m_esc = StateMachineModel.new("EscSM", 0)
    let e0 = m_esc.add_state("Init")
    let e1 = m_esc.add_state("Closed")
    m_esc.add_terminal(e1)
    m_esc.add_transition(e0, e1)

    let sim2 = SimUniverse.new(11, Duration.from_ms(1))
    let r_esc = m_esc.explore_driver(sim2, 4, 8, init_loop, code_loop, step_escape)
    assert(r_esc.terminal_escapes > 0)
    sim2.destroy()
    m_esc.destroy()

    // 3. Strict SMIR JSON parsing rejects truncated object, unknown terminal, unknown transition.
    let truncated = "{\\"schema\\":\\"kova.smir.state_machine.v1\\",\\"machines\\":[{\\"struct\\":\\"M\\",\\"field\\":\\"s\\",\\"enum\\":\\"E\\",\\"states\\":[\\"A\\"],\\"initial\\":\\"A\\",\\"terminal\\":[],\\"transitions\\":[]"
    match StateMachineModel.from_smir_json(truncated) {
        Ok(_) => { assert_msg(false, "truncated json must fail") }
        Err(_) => {}
    }

    let bad_term = "{\\"schema\\":\\"kova.smir.state_machine.v1\\",\\"machines\\":[{\\"struct\\":\\"M\\",\\"field\\":\\"s\\",\\"enum\\":\\"E\\",\\"states\\":[\\"A\\"],\\"initial\\":\\"A\\",\\"terminal\\":[\\"Ghost\\"],\\"transitions\\":[]}]}"
    match StateMachineModel.from_smir_json(bad_term) {
        Ok(_) => { assert_msg(false, "unknown terminal must fail") }
        Err(_) => {}
    }

    let bad_trans = "{\\"schema\\":\\"kova.smir.state_machine.v1\\",\\"machines\\":[{\\"struct\\":\\"M\\",\\"field\\":\\"s\\",\\"enum\\":\\"E\\",\\"states\\":[\\"A\\"],\\"initial\\":\\"A\\",\\"terminal\\":[],\\"transitions\\":[{\\"from\\":\\"A\\",\\"to\\":\\"Ghost\\"}]}]}"
    match StateMachineModel.from_smir_json(bad_trans) {
        Ok(_) => { assert_msg(false, "unknown transition state must fail") }
        Err(_) => {}
    }

    println("sim_hardening_ok")
}
""")
        res = self.cli("run", self.source)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "sim_hardening_ok")

    def test_state_machine_while_exit_narrowing_and_invalid_annotation_targets(self):
        # Nit 1: while-loop without break narrows post-loop state to loop-exit condition.
        self.source.write_text(CONN_SM_BASE + """
impl Connection {
    pub fn ensure_connected_then_auth(mut self) -> void {
        while self.state != ConnState.Connected {
            match self.state {
                ConnState.Init => { self.state = ConnState.Connected }
                _ => { return }
            }
        }
        self.state = ConnState.Authed
    }
}

fn main() -> void {
    let mut c = Connection { state: ConnState.Init, fd: 1 }
    c.ensure_connected_then_auth()
    println("while_ok")
}
""")
        ok = self.cli("run", self.source)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout.strip(), "while_ok")

        # Nit 2a: @state_machine on impl method -> E0292.
        self.source.write_text("""
pub struct Boxed { pub v: i64 }
impl Boxed {
    @state_machine(field: v, initial: A, transitions: [(A, B)])
    pub fn bad(self) -> void {}
}
fn main() -> void {}
""")
        bad_sm = self.cli("check", self.source)
        self.assertNotEqual(bad_sm.returncode, 0)
        self.assertIn("E0292", bad_sm.stderr)

        # Nit 2b: @budget on struct -> E0290.
        self.source.write_text("""
@budget(max_heap_allocs: 0)
pub struct NotAFn { pub v: i64 }
fn main() -> void {}
""")
        bad_budget = self.cli("check", self.source)
        self.assertNotEqual(bad_budget.returncode, 0)
        self.assertIn("E0290", bad_budget.stderr)

    # ── Round 3 Hardening Regressions ─────────────────────────────────────────

    def test_state_machine_while_orelse_catch_break_and_written_mask(self):
        cases = [
            (
                "while_orelse_break",
                CONN_SM_BASE + """
impl Connection {
    pub fn sneaky(mut self) -> void {
        while self.state != ConnState.Connected {
            let opt: Option[i64] = None
            let _ = opt ?? { break }
        }
        self.state = ConnState.Authed
    }
}
fn main() -> void {}
""",
            ),
            (
                "while_catch_break",
                CONN_SM_BASE + """
fn fail_res() -> Result[i64, String] { return Err("e") }

impl Connection {
    pub fn sneaky(mut self) -> void {
        while self.state != ConnState.Connected {
            let _ = fail_res() catch { break }
        }
        self.state = ConnState.Authed
    }
}
fn main() -> void {}
""",
            ),
            (
                "while_orelse_written_mask_escape",
                """
pub enum S { Active, Closed }

@state_machine(
    field: state,
    initial: S.Active,
    terminal: [S.Closed],
    transitions: [
        (Active, Active),
        (Active, Closed),
    ]
)
pub struct Worker { pub state: S }

impl Worker {
    pub fn sneaky(mut self, n: i64) -> void {
        if self.state != S.Active { return }
        let mut i: i64 = 0
        while i < n {
            self.state = S.Active
            let opt: Option[i64] = None
            let _ = opt ?? {
                self.state = S.Closed
                0
            }
            i += 1
        }
    }
}
fn main() -> void {}
""",
            ),
        ]
        for label, code in cases:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0293", res.stderr)

    def test_state_machine_passing_mut_self_closure_to_fn_invalidates_guard(self):
        cases = [
            (
                "closure_arg_in_if_body",
                CONN_SM_BASE + """
fn run_cb(mut f: fn() -> void) -> void { f() }

impl Connection {
    pub fn sneaky(mut self) -> void {
        let mut f = || -> void {
            if self.state == ConnState.Connected {
                self.state = ConnState.Closed
            }
        }
        if self.state == ConnState.Connected {
            run_cb(mut f)
            self.state = ConnState.Authed
        }
    }
}
fn main() -> void {}
""",
            ),
            (
                "closure_arg_in_short_circuit_cond",
                CONN_SM_BASE + """
fn run_bool(mut f: fn() -> void) -> bool {
    f()
    return true
}

impl Connection {
    pub fn sneaky(mut self) -> void {
        let mut f = || -> void {
            if self.state == ConnState.Connected {
                self.state = ConnState.Closed
            }
        }
        if self.state == ConnState.Connected && run_bool(mut f) {
            self.state = ConnState.Authed
        }
    }
}
fn main() -> void {}
""",
            ),
        ]
        for label, code in cases:
            with self.subTest(label=label):
                self.source.write_text(code)
                res = self.cli("check", self.source)
                self.assertNotEqual(res.returncode, 0, f"{label} unexpectedly passed")
                self.assertIn("E0293", res.stderr)

    def test_budget_stack_bytes_nested_compound_generic_instantiation(self):
        self.source.write_text("""
pub struct Inner[U] {
    pub buf: U,
}

pub struct OuterArr[T] {
    pub inner: Inner[[T; 4096]],
}

@budget(max_stack_bytes: 256)
pub fn read_outer(o: OuterArr[u8]) -> u8 {
    let copy = o
    return copy.inner.buf[0]
}

fn main() -> void {}
""")
        res = self.cli("check", self.source)
        self.assertNotEqual(res.returncode, 0, "nested compound generic [T; 4096] must be rejected")
        self.assertIn("E0291", res.stderr)

    def test_budget_nonzero_heap_allocs_reassignment_invalidation_and_branch_merge(self):
        # 1. Reassigning a preallocated Vec to Vec.new() must invalidate its old capacity and trap on push.
        self.source.write_text("""
import std.collections.{Vec}

@budget(max_heap_allocs: 1)
pub fn reassign_bypass() -> i64 {
    let mut v = Vec[i64].with_capacity(4)
    v.drop()
    v = Vec[i64].new()
    v.push(1)
    let n = v.len()
    v.drop()
    return n
}

fn main() -> void {
    println(reassign_bypass())
}
""")
        trap = self.cli("run", self.source)
        self.assertNotEqual(trap.returncode, 0, "reassigned Vec.new().push(1) must trap BudgetExceeded")
        self.assertIn("BudgetExceeded", trap.stderr)

        # 2. Mutually exclusive if/else branches must not false-trap on the else path.
        self.source.write_text("""
import std.collections.{Vec}

@budget(max_heap_allocs: 1)
pub fn branch_push(flag: bool) -> i64 {
    let mut v = Vec[i64].with_capacity(1)
    if flag {
        v.push(10)
    } else {
        v.push(20)
    }
    let n = v.len()
    v.drop()
    return n
}

fn main() -> void {
    assert(branch_push(true) == 1)
    assert(branch_push(false) == 1)
    println("branch_merge_ok")
}
""")
        ok = self.cli("run", self.source)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout.strip(), "branch_merge_ok")


if __name__ == "__main__":
    unittest.main()
