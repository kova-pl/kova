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


if __name__ == "__main__":
    unittest.main()
