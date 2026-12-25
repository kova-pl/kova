"""Cross-package associated type slots and native dyn calls across suspension."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


class DynAbiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {
            **os.environ,
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KOVA_CACHE_DIR": str(self.root / "cache"),
            "KEEL_NOOP_FASTPATH": "0",
            "KEEL_FRONTEND_CACHE": "0",
        }
        for name in ("KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR", "KEEL_INSTALLED_ROOT"):
            self.env.pop(name, None)
        self.assertTrue(KOVA.is_file(), f"Set KOVA_BIN to Stage-1: {KOVA}")

    def write(self, name, contents):
        path = self.root / name
        path.write_text(contents, encoding="utf-8")
        return path

    def command(self, *args):
        result = subprocess.run(
            args, cwd=self.root, env=self.env, text=True, capture_output=True, timeout=240,
        )
        self.assertEqual(result.returncode, 0, "\n".join((result.stdout + result.stderr).splitlines()[-80:]))
        return result.stdout

    def executable(self):
        return self.root / ("app.exe" if os.name == "nt" else "app")

    def test_imported_mutable_method_borrows_both_places(self):
        provider = self.write("provider.kova", """package provider
pub struct Counter { pub value: i64 }
impl Counter {
    pub fn add(mut self, mut amount: i64) {
        self.value += amount
        amount += 1
    }
}
""")
        self.write("provider.bmeta", self.command(KOVA, "check", provider, "--emit-bmeta"))
        obj = self.root / "provider.o"
        definition = self.root / "definition.kir"
        self.command(KOVA, "build", provider, "--emit-obj", "--emit-cbpir", definition, "-o", obj)
        provider.unlink()
        consumer = self.write("consumer.kova", """package consumer
import provider.{Counter}
fn main() -> i64 {
    let mut counter = Counter { value: 40 }
    let mut amount: i64 = 2
    counter.add(mut amount)
    assert_eq(counter.value, 42)
    assert_eq(amount, 3)
    return 0
}
""")
        imported = self.root / "import.kir"
        self.command(KOVA, "build", consumer, f"--link-lib={obj}", "--emit-cbpir", imported,
                     "-o", self.executable())
        for kir, kind in ((definition, "FN"), (imported, "IMPORT")):
            text = kir.read_text()
            [symbol] = re.findall(rf"(?m)^{kind} (\S*add\.\$mut) .*ptr_mut:i64", text)
            self.assertIn(f"ATTR fn {symbol} borrow_mut_self", text)
        self.command(self.executable())

    def test_c_callback_round_trip(self):
        provider = self.write("provider.kova", """package provider
@repr(.c)
pub struct Hooks { pub run: extern "C" fn(i64) -> i64 }
pub fn echo(cb: extern "C" fn(i64) -> i64) -> extern "C" fn(i64) -> i64 {
    return cb
}
""")
        document = json.loads(self.command(KOVA, "check", provider, "--emit-bmeta"))
        provider.unlink()
        consumer = self.write("consumer.kova", """package consumer
import provider.{Hooks, echo}
fn load(h: Hooks) -> extern "C" fn(i64) -> i64 { return echo(h.run) }
""")
        self.write("provider.bmeta", json.dumps(document))
        self.command(KOVA, "check", consumer)
        for invalid in ('extern "X" fn(i64)->i64', '"C" fn(i64)->i64', 'extern "C" i64'):
            document["summary"]["fns"][0]["params"][0] = invalid
            self.write("provider.bmeta", json.dumps(document))
            result = subprocess.run([KOVA, "check", consumer], cwd=self.root, env=self.env,
                                    text=True, capture_output=True, timeout=240)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("E0891", result.stderr)

    def test_impl_identity_must_match_canonical_key(self):
        provider = self.write("provider.kova", """package provider
pub trait Label { fn label(self) -> i64 }
pub struct Item[T] { pub n: T }
impl Label for Item[i64] { fn label(self) -> i64 { return self.n } }
""")
        document = json.loads(self.command(KOVA, "check", provider, "--emit-bmeta"))
        provider.unlink()
        consumer = self.write("consumer.kova", "package consumer\nimport provider.{Item, Label}\n")
        self.write("provider.bmeta", json.dumps(document))
        self.command(KOVA, "check", consumer)
        [record] = document["summary"]["impls"]
        trait, term = record["canonical_key"]
        for change in ({"trait": "provider.Other"}, {"type": "provider.Other"},
                       {"type_pkg": "other"}, {"trait_pkg": "other"}, {"impl_pkg": "other"},
                       {"type": "provider.Item[u64]", "name": "impl provider.Label for provider.Item[u64]"},
                       {"type_pkg": "$builtin", "canonical_key": [trait, [record["type"], []]]},
                       {"canonical_key": [trait, [term[0], [["u64", []]]]]},
                       {"canonical_key": [trait, ["$pkg.8_provider5_Other", []]]}):
            with self.subTest(change=change):
                if "canonical_key" in change:
                    digest = 14695981039346656037
                    for byte in json.dumps(change["canonical_key"], separators=(",", ":")).encode():
                        digest = ((digest ^ byte) * 1099511628211) % (1 << 64)
                    change["canonical_key_hash"] = f"{digest:016x}"
                document["summary"]["impls"] = [{**record, **change}]
                self.write("provider.bmeta", json.dumps(document))
                result = subprocess.run([KOVA, "check", consumer], cwd=self.root, env=self.env,
                                        text=True, capture_output=True, timeout=240)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("E0891", result.stderr)

    def test_impl_flattened_type_leaves_are_complete_types(self):
        provider = self.write("provider.kova", """package provider
pub trait Label { fn label(self) -> i64 }
pub struct Item[T] { pub n: T }
impl Label for Item[i64] { fn label(self) -> i64 { return self.n } }
""")
        document = json.loads(self.command(KOVA, "check", provider, "--emit-bmeta"))
        provider.unlink()
        consumer = self.write("consumer.kova", "package consumer\nimport provider.{Item, Label}\n")
        [record] = document["summary"]["impls"]
        trait, term = record["canonical_key"]
        valid = ("*const i64", "[]mut provider.Item[i64]", "[4]*mut u8",
                 "(i64,provider.Item[bool])", "fn(i64)->bool",
                 'extern "C" fn(*const u8)->i64',
                 "@bmeta.no_block @pure @no_alloc @no_suspend fn(mut i64)->void",
                 "[]provider.Item[true]", "[]provider.Item[18446744073709551615]",
                 "[]provider.Item['é']", "[]provider.Item['\\n']",
                 "[]dyn provider.Label[Item=provider.Item[i64]]", "[]Option[Result[i64,bool]]",
                 "[]ref mut $0")
        invalid = ("@bmeta.no_panic fn()->void", "*garbage", "*const ", "*mut []", "[]", "[x]i64", "[4]",
                   "[]provider..Item", "[]provider.Item[i64,]", "(i64,)",
                   "fn(i64)->", "*const i64 trailing", "[]provider.Item[01]",
                   "[]provider.Item[18446744073709551616]", "[]provider.Item['ab']",
                   "[]Option[i64,bool]", "[]Result[i64]", "[]dyn provider.Label[B=i64,A=bool]",
                   "@pure @pure fn()->void", 'extern "X" fn()->void')
        for leaf in valid + invalid:
            with self.subTest(leaf=leaf):
                key = [trait, [term[0], [[leaf, []]]]]
                digest = 14695981039346656037
                for byte in json.dumps(key, separators=(",", ":"), ensure_ascii=False).encode():
                    digest = ((digest ^ byte) * 1099511628211) % (1 << 64)
                receiver = f"provider.Item[{leaf}]"
                document["summary"]["impls"] = [{**record, "type": receiver,
                    "name": f"impl provider.Label for {receiver}", "canonical_key": key,
                    "canonical_key_hash": f"{digest:016x}"}]
                self.write("provider.bmeta", json.dumps(document))
                result = subprocess.run([KOVA, "check", consumer], cwd=self.root, env=self.env,
                                        text=True, capture_output=True, timeout=240)
                if leaf in valid:
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("E0891", result.stderr)

    def test_associated_type_order_survives_metadata_only_import(self):
        provider = self.write("provider.kova", """\
package provider

pub trait Pair {
    type Zeta;
    type Alpha;
    fn zeta(self) -> Self.Zeta
    fn alpha(self) -> Self.Alpha
}
struct Source { zeta_value: i64, alpha_value: bool }
impl Pair for Source {
    type Zeta = i64;
    type Alpha = bool;
    fn zeta(self) -> Self.Zeta { return self.zeta_value }
    fn alpha(self) -> Self.Alpha { return self.alpha_value }
}
@export("provider_result")
fn provider_probe() -> i64 {
    let value: dyn Pair[Zeta = i64, Alpha = bool] = Source { zeta_value: 73, alpha_value: true }
    assert(value.alpha())
    return value.zeta()
}
""")
        document = json.loads(self.command(KOVA, "check", provider, "--emit-bmeta"))
        [pair] = document["summary"]["traits"]
        self.assertEqual(
            {row["name"]: row["decl_index"] for row in pair["associated_types"]},
            {"Zeta": 0, "Alpha": 1},
        )
        provider_kir = self.root / "provider.kir"
        obj = self.root / "provider.o"
        self.command(KOVA, "build", provider, "--emit-obj", "--emit-cbpir", provider_kir, "-o", obj)
        provider.unlink()

        consumer = self.write("consumer.kova", """\
package consumer
import provider.{Pair}

extern "C" fn provider_result() -> i64

struct Local { value: i64 }
impl Pair for Local {
    type Zeta = i64;
    type Alpha = bool;
    fn zeta(self) -> Self.Zeta { return self.value }
    fn alpha(self) -> Self.Alpha { return self.value == 73 }
}
fn read(value: dyn Pair[Alpha = bool, Zeta = i64]) -> i64 {
    let zeta: i64 = value.zeta()
    let alpha: bool = value.alpha()
    assert(alpha)
    return zeta
}
fn main() -> i64 {
    let value: dyn Pair[Alpha = bool, Zeta = i64] = Local { value: 73 }
    assert_eq(read(value), 73)
    assert_eq(unsafe { provider_result() }, 73)
    return 0
}
""")
        # Exercise explicit ordinals with rows out of order and the legacy
        # reader with a v1 document whose rows are already in source order.
        pair["associated_types"].sort(key=lambda row: row["name"])
        legacy = dict(document, version=1, summary={
            **document["summary"],
            "traits": [{**pair, "associated_types": [{"name": "Zeta"}, {"name": "Alpha"}]}],
        })
        consumer_kir = self.root / "consumer.kir"
        executable = self.executable()
        for metadata in (document, legacy):
            with self.subTest(version=metadata["version"]):
                self.write("provider.bmeta", json.dumps(metadata))
                self.command(KOVA, "build", consumer, f"--link-lib={obj}",
                             "--emit-cbpir", consumer_kir, "-o", executable)
                pattern = r"(?m)^TRAIT (\$dyn\.Pair\$\S+)"
                provider_contracts = re.findall(pattern, provider_kir.read_text(encoding="utf-8"))
                self.assertEqual(len(provider_contracts), 1)
                self.assertEqual(re.findall(pattern, consumer_kir.read_text(encoding="utf-8")), provider_contracts)
                self.command(executable)

    def test_metadata_only_import_rejects_invalid_associated_type_indices(self):
        provider = self.write("provider.kova", """\
package provider

pub trait Pair {
    type Zeta;
    type Alpha;
}
""")
        document = json.loads(self.command(KOVA, "check", provider, "--emit-bmeta"))
        [pair] = document["summary"]["traits"]
        zeta, alpha = pair["associated_types"]
        provider.unlink()
        consumer = self.write("consumer.kova", "package consumer\nimport provider.{Pair}\n")

        for case, rows in (
            ("duplicate", [zeta, {**alpha, "decl_index": zeta["decl_index"]}]),
            ("partial", [{"name": zeta["name"]}, alpha]),
            ("negative", [zeta, {**alpha, "decl_index": -1}]),
            ("out of range", [zeta, {**alpha, "decl_index": 2}]),
            ("null", [zeta, {**alpha, "decl_index": None}]),
            ("string", [zeta, {**alpha, "decl_index": str(alpha["decl_index"])}]),
        ):
            with self.subTest(case=case):
                pair["associated_types"] = rows
                self.write("provider.bmeta", json.dumps(document))
                result = subprocess.run(
                    [KOVA, "check", consumer], cwd=self.root, env=self.env,
                    text=True, capture_output=True, timeout=240,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("invalid associated-type indices for `Pair`", result.stderr)

    def assert_vtable_thunk_abi(self, ir):
        vtable = "$vtable.Calculator.Direct"
        entries = []
        ssa_value = r"%[\w.]+"
        methods = (("calculate", "dispatch", ("i64", "i64")),
                   ("read_base", "dispatch_no_suspend", ()))
        for slot, (method, caller, argument_types) in enumerate(methods):
            with self.subTest(method=method):
                impl_name = f"kova_fn_$impl.Calculator.Direct.{method}"
                impl = f'@"{impl_name}"'
                thunk = f'@"keel_vthunk_{vtable}_{impl_name}"'
                entries.append(f"ptr {thunk}")

                impl_params = ", ".join(f"{ty} {ssa_value}" for ty in ("%struct.Direct", *argument_types))
                definition = re.search(
                    rf"(?m)^define i64 {re.escape(impl)}\({impl_params}\) #(\d+)(?: !dbg !\d+)? \{{$", ir,
                )
                self.assertIsNotNone(definition, f"Missing native definition for {impl}")
                attributes = definition[1]
                group = re.search(rf"(?m)^attributes #{attributes} = (.+)$", ir)
                self.assertIsNotNone(group, f"Missing attribute group #{attributes}")
                self.assertEqual(group[1], '{ nounwind "keel.no_suspend" }')

                # Adapt the erased slot receiver and forward all other arguments unchanged.
                args = [f"{ty} %arg{i}" for i, ty in enumerate(argument_types, 1)]
                thunk_params = ", ".join(["ptr %self", *args])
                forwarded = ", ".join(["%struct.Direct %receiver", *args])
                adapter = re.search(rf"(?ms)^define [^\n]*{re.escape(thunk)}\(.*?^\}}", ir)
                self.assertIsNotNone(adapter, f"Missing vtable thunk {thunk}")
                self.assertEqual(adapter[0], (
                    f"define internal i64 {thunk}({thunk_params}) #{attributes} {{\n"
                    "entry:\n"
                    "  %receiver = load %struct.Direct, ptr %self, align 1\n"
                    f"  %result = call i64 {impl}({forwarded})\n"
                    "  ret i64 %result\n"
                    "}"
                ))

                dispatch = re.search(rf"(?ms)^define i64 @kova_fn_{caller}\(.*?^\}}", ir)
                self.assertIsNotNone(dispatch, f"Missing native definition for {caller}")
                slot_args = ", ".join(f"{ty} {ssa_value}" for ty in ("ptr", *argument_types))
                # Only the slot contract authorizes a synchronous call.
                # Both implementations happen to be synchronous here.
                call_attr = ""
                if method == "read_base":
                    sync = re.search(r'(?m)^attributes #(\d+) = \{ "keel\.dyn_sync" \}$', ir)
                    self.assertIsNotNone(sync, "missing verified dynamic call attribute")
                    call_attr = f" #{sync[1]}"
                self.assertRegex(dispatch[0], (
                    rf"(?m)^  (?P<slot_ptr>{ssa_value}) = getelementptr inbounds ptr, ptr {ssa_value},"
                    rf" i64 {slot}(?:, [^\n]*)?\n"
                    rf"  (?P<callee>{ssa_value}) = load ptr, ptr (?P=slot_ptr), [^\n]*\n"
                    rf"(?:  [^\n]*\n)*?  {ssa_value} = call i64 (?P=callee)\({slot_args}\){call_attr}(?:, [^\n]*)?$"
                ))

        table = re.search(rf'(?m)^@"{re.escape(vtable)}" = .*constant \[2 x ptr\] (.+)$', ir)
        self.assertIsNotNone(table, f"Missing vtable {vtable}")
        self.assertEqual(table[1], f"[{', '.join(entries)}]")

    def test_no_suspend_impl_dispatches_from_native_and_suspending_callers(self):
        source = self.write("dispatch.kova", """\
package dispatch
import std.time.{Deadline}
import std.task.{TaskMgr}

extern "C" fn keel_coro_yield()

pub trait Calculator {
    fn calculate(self, multiplier: i64, offset: i64) -> i64
    @no_suspend
    fn read_base(self) -> i64
}
struct Direct { base: i64 }
impl Calculator for Direct {
    @no_suspend
    fn calculate(self, multiplier: i64, offset: i64) -> i64 {
        return self.base * multiplier + offset
    }
    @no_suspend
    fn read_base(self) -> i64 { return self.base }
}

fn dispatch(value: dyn Calculator, multiplier: i64, offset: i64) -> i64 {
    return value.calculate(multiplier, offset)
}

@no_suspend
fn dispatch_no_suspend(value: dyn Calculator) -> i64 {
    return value.read_base()
}

fn across_yield(value: dyn Calculator) -> i64 {
    let before = dispatch(value, 5, 3)
    unsafe { keel_coro_yield() }
    return before + dispatch(value, 3, 2)
}

fn main() -> i64 {
    let value: dyn Calculator = Direct { base: 13 }
    assert_eq(dispatch(value, 7, 4), 95)
    assert_eq(dispatch_no_suspend(value), 13)
    let manager = TaskMgr.isolated(2, 0)
    defer manager.destroy()
    // Transfer a proven concrete payload. Erase only inside the child.
    // The dyn object is still live across the actual coroutine yield.
    let payload = Direct { base: 13 }
    manager.spawn(move || {
        let local: dyn Calculator = payload
        assert_eq(across_yield(local), 109)
    }) catch { assert(false) }
    assert(manager.join(Deadline.none()))
    return 0
}
""")
        executable = self.executable()
        for mode, optimization in (("stackful", "--opt=0"), ("stackless", "--release")):
            with self.subTest(mode=mode):
                ir = self.command(KOVA, "check", source, "--emit-llvm", "--opt=0", f"--coro-mode={mode}")
                self.assert_vtable_thunk_abi(ir)
                self.command(KOVA, "build", source, f"--coro-mode={mode}", optimization, "-o", executable)
                self.command(executable)


    def test_stackless_mut_array_arg_evaluated_once_across_suspending_arg(self):
        source = self.write("mut_arr_susp.kova", """\
package mut_arr_susp
import std.time.{Deadline}
import std.task.{TaskMgr}

extern "C" fn keel_coro_yield()

fn next_idx(mut calls: i64) -> i64 {
    calls += 1
    return calls - 1
}

fn susp_delta() -> i64 {
    unsafe { keel_coro_yield() }
    return 5
}

fn bump_mut_and_susp(mut slot: i64, delta: i64) {
    unsafe { keel_coro_yield() }
    slot += delta
}

fn run_case() {
    let mut arr: [4]i64 = [100, 200, 300, 400]
    let mut calls: i64 = 0
    bump_mut_and_susp(mut arr[next_idx(mut calls)], susp_delta())
    assert_eq(calls, 1)
    assert_eq(arr[0], 105)
    assert_eq(arr[1], 200)
}

fn main() -> i64 {
    let mgr = TaskMgr.isolated(2, 0)
    defer mgr.destroy()
    assert(mgr.spawn(move || { run_case() }).is_ok())
    assert(mgr.join(Deadline.none()))
    return 0
}
""")
        executable = self.executable()
        for opt in ("--opt=0", "--opt=2"):
            with self.subTest(opt=opt):
                self.command(KOVA, "build", source, "--coro-mode=stackless", "--verify-llvm", opt, "-o", executable)
                self.command(executable)

    def test_stackless_set_and_update_with_suspending_lvalue_address(self):
        source = self.write("set_update_susp_lval.kova", """\
package set_update_susp_lval
import std.time.{Deadline}
import std.task.{TaskMgr}

extern "C" fn keel_coro_yield()

fn susp_idx(mut calls: i64, idx: i64) -> i64 {
    calls += 1
    unsafe { keel_coro_yield() }
    return idx
}

fn susp_val(v: i64) -> i64 {
    unsafe { keel_coro_yield() }
    return v
}

fn run_case() {
    let mut arr: [4]i64 = [1, 2, 3, 4]
    let mut c1: i64 = 0
    let base: i64 = 19
    arr[susp_idx(mut c1, 1)] = base + 1
    assert_eq(c1, 1)
    assert_eq(arr[1], 20)

    let mut c2: i64 = 0
    arr[susp_idx(mut c2, 1)] += susp_val(22)
    assert_eq(c2, 1)
    assert_eq(arr[1], 42)
}

fn main() -> i64 {
    let mgr = TaskMgr.isolated(2, 0)
    defer mgr.destroy()
    assert(mgr.spawn(move || { run_case() }).is_ok())
    assert(mgr.join(Deadline.none()))
    return 0
}
""")
        executable = self.executable()
        for opt in ("--opt=0", "--opt=2"):
            with self.subTest(opt=opt):
                self.command(KOVA, "build", source, "--coro-mode=stackless", "--verify-llvm", opt, "-o", executable)
                self.command(executable)

    def test_stackless_dyn_call_side_effect_order_receiver_then_args(self):
        source = self.write("dyn_call_order.kova", """\
package dyn_call_order
import std.time.{Deadline}
import std.task.{TaskMgr}

extern "C" fn keel_coro_yield()

trait Adder {
    fn add_scaled(self, a: i64, b: i64) -> i64
}

struct Scale { k: i64 }

impl Adder for Scale {
    fn add_scaled(self, a: i64, b: i64) -> i64 {
        unsafe { keel_coro_yield() }
        return self.k * a + b
    }
}

fn make_recv(mut order: [4]i64, mut step: i64) -> dyn Adder {
    order[step] = 1
    step += 1
    unsafe { keel_coro_yield() }
    return Scale { k: 10 }
}

fn make_arg1(mut order: [4]i64, mut step: i64) -> i64 {
    order[step] = 2
    step += 1
    unsafe { keel_coro_yield() }
    return 4
}

fn make_arg2(mut order: [4]i64, mut step: i64) -> i64 {
    order[step] = 3
    step += 1
    unsafe { keel_coro_yield() }
    return 2
}

fn run_case() {
    let mut order: [4]i64 = [0, 0, 0, 0]
    let mut step: i64 = 0
    let res = make_recv(mut order, mut step).add_scaled(
        make_arg1(mut order, mut step),
        make_arg2(mut order, mut step),
    )
    assert_eq(step, 3)
    assert_eq(order[0], 1)
    assert_eq(order[1], 2)
    assert_eq(order[2], 3)
    assert_eq(res, 42)
}

fn main() -> i64 {
    let mgr = TaskMgr.isolated(2, 0)
    defer mgr.destroy()
    assert(mgr.spawn(move || { run_case() }).is_ok())
    assert(mgr.join(Deadline.none()))
    return 0
}
""")
        executable = self.executable()
        for opt in ("--opt=0", "--opt=2"):
            with self.subTest(opt=opt):
                self.command(KOVA, "build", source, "--coro-mode=stackless", "--verify-llvm", opt, "-o", executable)
                self.command(executable)

    def test_stackless_set_and_update_left_to_right_order_across_suspend(self):
        source = self.write("set_update_ltr.kova", """\
package set_update_ltr
import std.time.{Deadline}
import std.task.{TaskMgr}

extern "C" fn keel_coro_yield()

fn lhs_idx(mut order: [4]i64, mut step: i64, idx: i64) -> i64 {
    order[step] = 1
    step += 1
    unsafe { keel_coro_yield() }
    return idx
}

fn rhs_val(mut order: [4]i64, mut step: i64, v: i64) -> i64 {
    order[step] = 2
    step += 1
    unsafe { keel_coro_yield() }
    return v
}

fn bump_idx(mut idx: i64, v: i64) -> i64 {
    idx += 1
    unsafe { keel_coro_yield() }
    return v
}

fn run_case() {
    let mut arr: [4]i64 = [10, 20, 30, 40]
    let mut order1: [4]i64 = [0, 0, 0, 0]
    let mut step1: i64 = 0
    arr[lhs_idx(mut order1, mut step1, 1)] = rhs_val(mut order1, mut step1, 77)
    assert_eq(step1, 2)
    assert_eq(order1[0], 1)
    assert_eq(order1[1], 2)
    assert_eq(arr[1], 77)

    let mut order2: [4]i64 = [0, 0, 0, 0]
    let mut step2: i64 = 0
    arr[lhs_idx(mut order2, mut step2, 2)] += rhs_val(mut order2, mut step2, 12)
    assert_eq(step2, 2)
    assert_eq(order2[0], 1)
    assert_eq(order2[1], 2)
    assert_eq(arr[2], 42)

    let mut idx: i64 = 0
    arr[idx] = bump_idx(mut idx, 99)
    assert_eq(idx, 1)
    assert_eq(arr[0], 99)
    assert_eq(arr[1], 77)

    let mut x: i64 = 5
    x += bump_idx(mut x, 10)
    assert_eq(x, 15)
}

fn main() -> i64 {
    let mgr = TaskMgr.isolated(2, 0)
    defer mgr.destroy()
    assert(mgr.spawn(move || { run_case() }).is_ok())
    assert(mgr.join(Deadline.none()))
    return 0
}
""")
        executable = self.executable()
        for opt in ("--opt=0", "--opt=2"):
            with self.subTest(opt=opt):
                self.command(KOVA, "build", source, "--coro-mode=stackless", "--verify-llvm", opt, "-o", executable)
                self.command(executable)

    def test_stackless_mut_ptr_local_and_ptr_field_place_addr(self):
        source = self.write("mut_ptr_and_field.kova", """\
package mut_ptr_and_field
import std.time.{Deadline}
import std.task.{TaskMgr}

extern "C" fn keel_coro_yield()

struct Inner { x: i64 }
struct Holder { p: *mut Inner }

fn retarget(mut p: *mut i64, target: *mut i64) {
    unsafe { keel_coro_yield() }
    p = target
}

fn susp_val(v: i64) -> i64 {
    unsafe { keel_coro_yield() }
    return v
}

fn bump_field(mut v: i64, delta: i64) {
    unsafe { keel_coro_yield() }
    v += delta
}

@no_suspend
fn sync_retarget(mut p: *mut i64, target: *mut i64) {
    p = target
}

fn forward_mut_ptr_to_sync(mut p: *mut i64, target: *mut i64) {
    unsafe { keel_coro_yield() }
    sync_retarget(mut p, target)
    assert_eq(unsafe { *p }, 99)
}

@no_suspend
fn write_via_ptr(p: *mut i64, v: i64) {
    unsafe { *p = v }
}

fn forward_addr_local_borrow_mut_across_suspend(mut x: i64) {
    write_via_ptr(unsafe { builtin.stack_addr(x) }, susp_val(88))
}

fn run_case() {
    let mut a: i64 = 10
    let mut b: i64 = 99
    let mut p: *mut i64 = unsafe { builtin.stack_addr(a) }
    let tb: *mut i64 = unsafe { builtin.stack_addr(b) }
    retarget(mut p, tb)
    assert_eq(a, 10)
    assert_eq(b, 99)
    assert_eq(unsafe { *p }, 99)

    let mut p2: *mut i64 = unsafe { builtin.stack_addr(a) }
    forward_mut_ptr_to_sync(mut p2, tb)
    assert_eq(a, 10)
    assert_eq(b, 99)
    assert_eq(unsafe { *p2 }, 99)

    let mut local_x: i64 = 5
    write_via_ptr(unsafe { builtin.stack_addr(local_x) }, susp_val(77))
    assert_eq(local_x, 77)
    forward_addr_local_borrow_mut_across_suspend(mut local_x)
    assert_eq(local_x, 88)

    let mut inner = Inner { x: 1 }
    let mut h = Holder { p: unsafe { builtin.stack_addr(inner) } }
    h.p.x = susp_val(42)
    assert_eq(inner.x, 42)
    h.p.x += susp_val(8)
    assert_eq(inner.x, 50)
    bump_field(mut h.p.x, susp_val(5))
    assert_eq(inner.x, 55)
    write_via_ptr(unsafe { builtin.stack_addr(h.p.x) }, susp_val(91))
    assert_eq(inner.x, 91)
}

fn main() -> i64 {
    let mgr = TaskMgr.isolated(2, 0)
    defer mgr.destroy()
    assert(mgr.spawn(move || { run_case() }).is_ok())
    assert(mgr.join(Deadline.none()))
    return 0
}
""")
        executable = self.executable()
        for opt in ("--opt=0", "--opt=2"):
            with self.subTest(opt=opt):
                self.command(KOVA, "build", source, "--coro-mode=stackless", "--verify-llvm", opt, "-o", executable)
                self.command(executable)

    def test_stackless_addr_local_value_id_collision_and_raw_ssa_alloca(self):
        source = self.write("addr_local_and_alloca.kova", """\
package addr_local_and_alloca
import stage1.pir.cbpir_format.{
    CBPIR_BLKF_ENTRY, CBPIR_CONST_INT, CBPIR_FN_MAY_SUSPEND, CBPIR_MOD_CORO_SPLIT_DONE,
    CBPIR_MOD_HAS_CORO, CBPIR_NONE, CBPIR_OP_ADDR_LOCAL, CBPIR_OP_ALLOCA, CBPIR_OP_CONST,
    CBPIR_OP_JUMP, CBPIR_OP_LET, CBPIR_OP_LOAD, CBPIR_OP_RETURN, CBPIR_OP_STORE,
    CBPIR_OP_SUSPEND_YIELD, CBPIR_TY_I64, CBPIR_TY_PTR_MUT, CBPIR_TY_VOID,
    CbpirBlock, CbpirFuncDecl, CbpirInst, CbpirInternPool, CbpirPod, CbpirType,
    cbpir_validate_blob,
}
import stage1.pir.cbpir_verify.{cbpir_verify}
import stage1.pir.pir_coro_split.{pir_coro_split_blob}

fn prim_ty(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0,
    }
}

fn verify_addr_local_value_id_collision() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let t_void = pool.intern_type("void", prim_ty(CBPIR_TY_VOID))?
    let t_i64 = pool.intern_type("i64", prim_ty(CBPIR_TY_I64))?
    let t_ptr_i64 = pool.intern_type("*mut i64", CbpirType {
        kind: CBPIR_TY_PTR_MUT, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: t_i64, second: CBPIR_NONE, extra_start: 0, extra_len: 0,
    })?
    // First interned symbol gets SymbolId 0, intentionally colliding with ValueId 0.
    let s_local = pool.intern_sym("x_sym0")?
    assert_eq(s_local as i64, 0)
    let s_fn = pool.intern_sym("addr_local_collision_coro")?
    let c11 = pool.intern_const_scalar(11, CBPIR_CONST_INT, t_i64)?
    let c99 = pool.intern_const_scalar(99, CBPIR_CONST_INT, t_i64)?

    // inst 0 (ValueId 0): CONST 99 (rvalue whose address is taken via ADDR_LOCAL(op0=0, op1=1))
    // inst 1: CONST 11
    // inst 2: LET s_local(SymbolId 0) = inst 1
    // inst 3: ADDR_LOCAL op0=0, op1=1 (ValueId 0, NOT SymbolId 0!)
    // inst 4: SUSPEND_YIELD
    // inst 5: LOAD(inst 3)
    // inst 6: RETURN(inst 5)
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: t_i64, op0: c99, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 1, type_id: t_i64, op0: c11, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_LET, flags: 0, result_id: 2, type_id: t_i64, op0: s_local, op1: 1, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_ADDR_LOCAL, flags: 0, result_id: 3, type_id: t_ptr_i64, op0: 0, op1: 1, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_SUSPEND_YIELD, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_LOAD, flags: 0, result_id: 5, type_id: t_i64, op0: 3, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 5, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    let b0 = pool.push_extra(2)?; let _ = pool.push_extra(3)?
    let _ = pool.push_extra(4)?; let _ = pool.push_extra(6)?
    pool.blocks.push(CbpirBlock { insts_start: b0, insts_len: 4, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY })

    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn, link_sym: s_fn, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: CBPIR_FN_MAY_SUSPEND, pod_index: 0, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 0, blocks_start: 0, blocks_len: 1, insts_start: 0, insts_len: 7,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE,
        entry_block: 0, reserved: 0,
    })

    let pre = pool.serialize(CBPIR_MOD_HAS_CORO, CBPIR_NONE, CBPIR_NONE, false)?
    defer pre.drop()
    let split = pir_coro_split_blob(pre)?
    defer split.drop()
    let hdr = cbpir_validate_blob(split)?
    assert_msg((hdr.module_flags & CBPIR_MOD_CORO_SPLIT_DONE) != 0, "split done flag set")
    let rep = cbpir_verify(split)?
    rep.destroy()
    return Ok(void)
}

fn verify_raw_ssa_alloca_across_suspend() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let t_void = pool.intern_type("void", prim_ty(CBPIR_TY_VOID))?
    let t_i64 = pool.intern_type("i64", prim_ty(CBPIR_TY_I64))?
    let t_ptr_i64 = pool.intern_type("*mut i64", CbpirType {
        kind: CBPIR_TY_PTR_MUT, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: t_i64, second: CBPIR_NONE, extra_start: 0, extra_len: 0,
    })?
    let s_fn = pool.intern_sym("raw_ssa_alloca_coro")?
    let c42 = pool.intern_const_scalar(42, CBPIR_CONST_INT, t_i64)?

    // Raw-SSA pod (has CBPIR_OP_JUMP so plan.is_raw_ssa == true):
    //   bb0:
    //     0: ALLOCA i64 -> *mut i64
    //     1: CONST 42
    //     2: STORE(0, 1)
    //     3: JUMP bb1
    //   bb1:
    //     4: SUSPEND_YIELD
    //     5: LOAD(0) -> i64
    //     6: RETURN(5)
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_ALLOCA, flags: 0, result_id: 0, type_id: t_ptr_i64, op0: t_i64, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 1, type_id: t_i64, op0: c42, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_STORE, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 0, op1: 1, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_JUMP, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_SUSPEND_YIELD, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_LOAD, flags: 0, result_id: 5, type_id: t_i64, op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 5, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    let b0 = pool.push_extra(0)?; let _ = pool.push_extra(1)?
    let _ = pool.push_extra(2)?; let _ = pool.push_extra(3)?
    let b1 = pool.push_extra(4)?; let _ = pool.push_extra(5)?
    let _ = pool.push_extra(6)?
    pool.blocks.push(CbpirBlock { insts_start: b0, insts_len: 4, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY })
    pool.blocks.push(CbpirBlock { insts_start: b1, insts_len: 3, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: 0 })

    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn, link_sym: s_fn, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: CBPIR_FN_MAY_SUSPEND, pod_index: 0, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 0, blocks_start: 0, blocks_len: 2, insts_start: 0, insts_len: 7,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE,
        entry_block: 0, reserved: 0,
    })

    let pre = pool.serialize(CBPIR_MOD_HAS_CORO, CBPIR_NONE, CBPIR_NONE, true)?
    defer pre.drop()
    let split = pir_coro_split_blob(pre)?
    defer split.drop()
    let hdr = cbpir_validate_blob(split)?
    assert_msg((hdr.module_flags & CBPIR_MOD_CORO_SPLIT_DONE) != 0, "split done flag set")
    let rep = cbpir_verify(split)?
    rep.destroy()
    return Ok(void)
}

fn main() -> i64 {
    assert(verify_addr_local_value_id_collision().is_ok())
    assert(verify_raw_ssa_alloca_across_suspend().is_ok())
    return 0
}
""")
        self.command(KOVA, "run", source)

if __name__ == "__main__":
    unittest.main()
