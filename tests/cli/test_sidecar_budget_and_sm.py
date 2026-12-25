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


if __name__ == "__main__":
    unittest.main()
