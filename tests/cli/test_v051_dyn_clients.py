"""M8 replacement tests for a fixed client and two private provider layouts."""

from pathlib import Path
import json
import os
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

INTERFACE = """package provider

pub struct Pair { pub left: i64, pub right: i64 }
pub trait Source {
    type Item;
    fn read(self, delta: i64) -> Self.Item
    fn tag(self) -> i64
}
"""

COMPACT = INTERFACE + """
struct Compact { value: i64 }
impl Source for Compact {
    type Item = Pair;
    fn read(self, delta: i64) -> Self.Item {
        return Pair { left: self.value, right: delta }
    }
    fn tag(self) -> i64 { return 1 }
}
pub fn make() -> dyn Source[Item = Pair] {
    return Compact { value: 40 }
}
"""

WIDE = INTERFACE + """
struct Wide { prefix: i64, value: i64, suffix: i64, guard: i64, marker: i64 }
impl Source for Wide {
    type Item = Pair;
    fn read(self, delta: i64) -> Self.Item {
        return Pair { left: self.value, right: self.prefix + self.suffix + delta }
    }
    fn tag(self) -> i64 { return self.guard - self.marker }
}
pub fn make() -> dyn Source[Item = Pair] {
    return Wide { prefix: 11, value: 17, suffix: 12, guard: 19, marker: 17 }
}
"""

CLIENT = """package client
import provider.{Pair, Source, make}
fn evaluate(value: dyn Source[Item = Pair]) -> i64 {
    let row = value.read(2)
    println(f"{value.tag()} {row.left} {row.right}")
    return row.left + row.right
}
fn main() -> i64 {
    let value = make()
    return evaluate(value)
}
"""


CANCEL = """package client

import provider.{Pair, Source, make}
import std.task.{TaskMgr, scope, with_cancel_shield}
import std.sync.{Completion}
import std.io.{Reactor}
import std.time.{Deadline, Duration}

fn child(value: dyn Source[Item = Pair], ready: Completion, canceled: Completion) {
    defer { println("child released") }
    let tag = value.tag()
    ready.complete()
    assert(canceled.wait().is_ok())
    let reactor = Reactor.create()
    defer reactor.destroy()
    assert(reactor.sleep(Duration.from_ms(10)).is_ok())
    let row = value.read(2)
    assert_eq(value.tag(), tag)
    println(f"last read {tag} {row.left} {row.right}")
    assert_eq(row.left + row.right, 42)
}

fn main() -> i64 {
    let manager = TaskMgr.local(8)
    defer manager.destroy()
    assert(manager.spawn(move || {
        let ready = Completion.create()
        defer ready.destroy()
        let canceled = Completion.create()
        defer canceled.destroy()
        let parent = make()
        let before = parent.tag()
        let result = scope[i64](manager, Deadline.none(), |children| {
            assert(children.spawn(move || {
                with_cancel_shield[void](Duration.from_ms(3000), || {
                    let value = make()
                    child(value, ready, canceled)
                })
            }).is_ok())
            assert(ready.wait().is_ok())
            children.cancel()
            println("cancel requested")
            canceled.complete()
            return 7
        })
        assert(result.is_err())
        assert_eq(parent.tag(), before)
        let row = parent.read(2)
        println(f"drained {before} {row.left} {row.right}")
    }).is_ok())
    assert(manager.join(Deadline.none()))
    return 42
}
"""


ARENA_PROVIDER = """package provider
import std.mem.{ArenaMgr}

pub struct ResultRow { pub arena: ArenaMgr, pub copied: i64 }
pub trait Source {
    type Item;
    fn read(self) -> Self.Item
    fn tag(self) -> i64
}
struct Worker { arena: ArenaMgr }
impl Source for Worker {
    type Item = ResultRow;
    fn read(self) -> Self.Item {
        return ResultRow { arena: self.arena, copied: self.arena.limit_bytes() }
    }
    fn tag(self) -> i64 { return 42 }
}
pub fn bind(a: ArenaMgr) -> dyn Source[Item = ResultRow] {
    return Worker { arena: a }
}
"""

ARENA_CLIENT = """package client
import provider.{ResultRow, Source, bind}
import std.mem.{ArenaMgr, ByteSize}
fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(42))
    let object = bind(arena)
    let row = object.read()
    let n = row.copied
    assert_eq(row.arena.limit_bytes(), n)
    arena.destroy()
    return n
}
"""


def owned_provider(name, source):
    owned = source.replace(f"struct {name} {{", f"@unique\nstruct {name} {{ ticket: i64,")
    return owned.replace("pub fn make()", f"""impl Drop for {name} {{
    fn drop(move self) {{ println(f"drop {{self.ticket}}") }}
}}
@io
pub fn make(ticket: i64)""").replace(f"return {name} {{", f"return {name} {{ ticket: ticket,")


class DynClients(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("KOVA_", "KEEL_"))}
        self.env.update(KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
                        KEEL_STD_DIR=str(ROOT / "std"), KOVA_STD_DIR=str(ROOT / "std"),
                        KEEL_NOOP_FASTPATH="0", KEEL_GLOBAL_CACHE_DIR=str(self.root / "cache"),
                        KEEL_FRONTEND_CACHE="1", KEEL_CGU_CACHE="1", KEEL_CGU_COUNT="2", KEEL_CGU_JOBS="1")
        self.provider = self.root / "provider.kova"
        self.metadata = self.root / "provider.bmeta"
        self.client = self.root / "client.kova"
        self.client.write_text(CLIENT)
        self.exe = self.root / ("result.exe" if os.name == "nt" else "result")

    def invoke(self, *args, expected=0):
        command = subprocess.run(args, env=self.env, cwd=self.root, timeout=240,
                                 capture_output=True, text=True)
        self.assertEqual(command.returncode, expected, command.stdout + command.stderr)
        return command

    def native(self, expected, *options):
        self.exe.unlink(missing_ok=True)
        report = self.invoke(KOVA, "build", self.client, "--verify-llvm", "--timings",
                             "--format=json", *options, "-o", self.exe)
        self.assertEqual(self.invoke(self.exe, expected=42).stdout.splitlines(), expected)
        return json.loads(report.stdout.splitlines()[-1])

    def test_private_provider_layout_switch_invalidates_warm_code(self):
        # Preserve the client, public interface, provider path and cache root.
        # Both versions return 42, so also check the two fields and second slot.
        for source, row in ((COMPACT, "1 40 2"), (WIDE, "2 17 25"), (COMPACT, "1 40 2")):
            with self.subTest(row=row):
                self.provider.write_text(source)
                changed = self.native([row])
                self.assertGreater(changed["cgu_total"], 0)
                if source == WIDE:
                    self.assertGreater(changed["cgu_misses"], 0)
                warm = self.native([row])
                self.assertGreater(warm["cgu_hits"], 0)
                self.assertEqual(warm["cgu_hits"], warm["cgu_total"])
                self.assertEqual(self.client.read_text(), CLIENT)

    def test_dyn_parent_and_child_survive_cancel_until_drain(self):
        # kova-proto/scripts/verify-ui-dyn-cancel. No erased object crosses
        # a task boundary. An owned object is created in each task.
        self.client.write_text(CANCEL)
        for source, row, level in ((COMPACT, "1 40 2", 0), (WIDE, "2 17 25", 2)):
            with self.subTest(row=row):
                self.provider.write_text(source)
                self.native(["cancel requested", f"last read {row}", "child released",
                             f"drained {row}"], "--coro-mode=stackless", f"--opt={level}")
                self.assertEqual(self.client.read_text(), CANCEL)

    def test_same_client_object_can_replace_provider_but_not_its_abi(self):
        # The small entry shim passes no dynamic object over C ABI. The
        # client imports make() through Kova metadata, then dispatches both
        # slots itself. Delete both source and metadata before linking.
        fixed = self.root / "fixed.o"
        provider_obj = self.root / "provider.o"
        self.client.write_text(CLIENT.replace("fn main()", '@export("read_pair")\nfn read_pair()'))
        runner = self.root / "runner.kova"
        runner.write_text('extern "C" fn read_pair() -> i64\n'
                          'fn main() -> i64 { return unsafe { read_pair() } }\n')
        link = (KOVA, "build", runner, "--verify-llvm", f"--link-lib={fixed}",
                f"--link-lib={provider_obj}", "-o", self.exe)
        declarations = "    fn read(self, delta: i64) -> Self.Item\n    fn tag(self) -> i64"
        reordered = WIDE.replace(declarations, "\n".join(reversed(declarations.splitlines())))
        self.assertNotEqual(reordered, WIDE)
        changed_result = WIDE.replace("pub left: i64, pub right: i64", "pub right: i64, pub left: i64")
        self.assertNotEqual(changed_result, WIDE)
        changed_receiver = WIDE.replace("fn tag(self)", "fn tag(mut self)")
        changed_drop = WIDE.replace("trait Source {", "trait Source: NoDrop {")
        changed_suspend = WIDE.replace("fn tag(self)", "@no_suspend\n    fn tag(self)")
        for index, (source, expected) in enumerate((
            (COMPACT, "1 40 2"), (WIDE, "2 17 25"), (reordered, None),
            (changed_result, None), (changed_receiver, None), (changed_suspend, None),
            (changed_drop, None), (COMPACT, "1 40 2"),
        )):
            self.provider.write_text(source)
            provider_obj.unlink(missing_ok=True)
            self.invoke(KOVA, "build", self.provider, "--verify-llvm", "--emit-obj", "-o", provider_obj)
            if index == 0:
                self.metadata.write_text(self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout)
                self.provider.unlink()
                self.invoke(KOVA, "build", self.client, "--verify-llvm", "--emit-obj", "-o", fixed)
                self.metadata.unlink()
                self.client.unlink()
                original = fixed.read_bytes()
            else:
                self.provider.unlink()
            self.assertEqual(fixed.read_bytes(), original)
            self.exe.unlink(missing_ok=True)
            if expected is None:
                # A stale object must fail at link time, before it can read
                # the wrong return layout or dispatch a mismatched slot.
                result = self.invoke(*link, expected=4)
                self.assertIn("$dynabi$", result.stderr)
                self.assertFalse(self.exe.exists())
            else:
                self.invoke(*link)
                self.assertEqual(self.invoke(self.exe, expected=42).stdout.splitlines(), [expected])

    def test_provider_must_preserve_nosuspend_entry_contract(self):
        def synchronous(source):
            return source.replace("pub fn make()", "@no_suspend\npub fn make()")

        client = CLIENT.replace("fn main()", '@export("read_pair")\nfn read_pair()')
        self.replace_nested(client, synchronous(COMPACT), synchronous(WIDE),
                            incompatible=(WIDE,))

    def test_mut_entry_cannot_bypass_erased_layout(self):
        def adapter(source):
            return source.replace("pub fn make()", "pub fn make(mut count: i64)").replace(
                "    return Compact", "    count += 1\n    return Compact").replace(
                "    return Wide", "    count += 1\n    return Wide")

        client = CLIENT.replace("fn main()", '@export("read_pair")\nfn read_pair()').replace(
            "let value = make()", "let mut n = 0\n    let value = make(mut n)\n    assert_eq(n, 1)")
        self.replace_nested(client, adapter(COMPACT), adapter(WIDE))

    def test_place_entry_cannot_bypass_erased_layout(self):
        def adapter(source):
            head, rest = source.split("pub fn make()")
            return (head + "pub struct Factory { pub count: i64 }\nimpl Factory {\n"
                    "    pub fn make(mut self)" + rest.replace(
                    "    return ", "    self.count += 1\n    return ") + "}\n")

        client = CLIENT.replace("Source, make", "Source, Factory").replace(
            "fn main()", '@export("read_pair")\nfn read_pair()').replace(
            "let value = make()", "let mut source = Factory { count: 0 }\n"
            "    let value = source.make()\n    assert_eq(source.count, 1)")
        self.replace_nested(client, adapter(COMPACT), adapter(WIDE))

    def test_nested_object_replacement(self):
        # Keep exactly the client's .o after importing the initial provider.
        # Neither a source rebuild nor matching an updated .bmeta may hide
        # a change to an erased value one or more projections down.
        dyn = "dyn Source[Item = Pair]"
        for ty, wrap, use, decl in (
            (f"Option[{dyn}]", "Some(move value)", "match envelope { Some(x) => evaluate(x), None => 0 }", ""),
            (f"Result[{dyn}, i64]", "Ok(move value)", "match envelope { Ok(x) => evaluate(x), Err(_) => 0 }", ""),
            (f"Option[Result[{dyn}, i64]]", "Some(Ok(move value))",
             "match envelope { Some(row) => match row { Ok(x) => evaluate(x), Err(_) => 0 }, None => 1 }", ""),
            (f"Envelope[{dyn}]", f"Envelope[{dyn}] {{ value: move value }}", "evaluate(envelope.value)",
             "pub struct Envelope[T] { pub value: T }"),
            ("Envelope", "Envelope { value: move value, next: None }", "evaluate(envelope.value)",
             f"pub struct Envelope {{ pub value: {dyn}, pub next: Option[*const Envelope] }}"),
            ("Envelope", "Envelope { value: move value }", "evaluate(envelope.value)",
             f"pub struct Envelope {{ pub value: {dyn} }}"),
            ("Envelope", "Envelope.Wrapped(move value)",
             "match envelope { Envelope.Wrapped(x) => evaluate(x), Envelope.Missing => 0 }",
             f"pub enum Envelope {{ Wrapped({dyn}), Missing }}"),
        ):
            with self.subTest(ty=ty, decl=decl):
                def nested(source):
                    before, expression = source.split(f"pub fn make() -> {dyn} {{\n    return ")
                    return (before + decl + f"\npub fn make() -> {ty} {{\n    let value: {dyn} = "
                            + expression.split("\n")[0] + "\n    return " + wrap + "\n}\n")

                client = CLIENT.replace("let value = make()", "let envelope = make()").replace(
                    "return evaluate(value)", "return " + use).replace(
                    "fn main()", '@export("read_pair")\nfn read_pair()')
                if decl:
                    client = client.replace("Source, make", "Source, Envelope, make")
                self.replace_nested(client, nested(COMPACT), nested(WIDE))

    def test_enum_payload_consumes_dyn_owner(self):
        self.provider.write_text(COMPACT)
        for payload in ("move original", "original"):
            with self.subTest(payload=payload):
                self.client.write_text(CLIENT.replace(
                    "fn main()", "enum Packet { Value(dyn Source[Item = Pair]) }\nfn main()").replace(
                    "let value = make()", "let original = make()\n"
                    f"    let packet = Packet.Value({payload})").replace(
                    "return evaluate(value)", "return evaluate(original)"))
                self.assertIn("E0208", self.invoke(KOVA, "check", self.client, expected=1).stderr)

    def test_explicit_wrapper_keeps_manual_ownership(self):
        source = COMPACT.replace("pub fn make() -> dyn Source[Item = Pair] {",
            "@unique\npub struct Envelope { pub value: dyn Source[Item = Pair] }\n"
            "pub fn make() -> Envelope {").replace("return Compact { value: 40 }",
            "let item: dyn Source[Item = Pair] = Compact { value: 40 }\n"
            "    return Envelope { value: move item }")
        self.provider.write_text(source)
        self.metadata.write_text(self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout)
        self.provider.unlink()
        self.client.write_text(CLIENT.replace("Source, make", "Source, Envelope, make")
                               .replace("return evaluate(value)", "return evaluate(value.value)"))
        self.assertIn("E0709", self.invoke(KOVA, "check", self.client, expected=1).stderr)

    def replace_nested(self, client, compact, wide, incompatible=()):
        fixed = self.root / "fixed.o"
        obj = self.root / "provider.o"
        self.client.write_text(client)
        self.provider.write_text(compact)
        self.metadata.write_text(self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout)
        self.provider.unlink()
        self.invoke(KOVA, "build", self.client, "--verify-llvm", "--emit-obj", "-o", fixed)
        self.metadata.unlink()
        self.client.unlink()
        original = fixed.read_bytes()
        runner = self.root / "runner.kova"
        runner.write_text('extern "C" fn read_pair() -> i64\n'
                          'fn main() -> i64 { return unsafe { read_pair() } }\n')
        link = (KOVA, "build", runner, "--verify-llvm", f"--link-lib={fixed}",
                f"--link-lib={obj}", "-o", self.exe)
        for source, expected in (
            (compact, "1 40 2"), (wide, "2 17 25"),
            *((source, None) for source in incompatible),
            (wide.replace("pub left: i64, pub right: i64", "pub right: i64, pub left: i64"), None),
            (wide.replace("trait Source {", "trait Source: NoDrop {"), None),
            (wide.replace("pub struct Pair {", "@thread_bound\npub struct Pair {"), None),
            (wide.replace("fn tag(self)", "@no_suspend\n    fn tag(self)"), None),
        ):
            self.provider.write_text(source)
            self.invoke(KOVA, "build", self.provider, "--verify-llvm", "--emit-obj", "-o", obj)
            self.provider.unlink()
            self.assertEqual(fixed.read_bytes(), original)
            self.exe.unlink(missing_ok=True)
            if expected is None:
                self.assertIn("$dynabi$", self.invoke(*link, expected=4).stderr)
                self.assertFalse(self.exe.exists())
            else:
                self.invoke(*link)
                self.assertEqual(self.invoke(self.exe, expected=42).stdout.splitlines(), [expected])

    def entry_key(self, path, name="make"):
        kir = self.root / "object.kir"
        self.invoke(KOVA, "build", path, "--emit-obj", "--verify-llvm", f"--emit-cbpir={kir}",
                    "-o", self.root / (path.stem + ".o"))
        prefix = f"ATTR fn {name} dyn_abi "
        [key] = [line.removeprefix(prefix) for line in kir.read_text().splitlines()
                 if line.startswith(prefix)]
        self.assertRegex(key, r"^[0-9a-f]{16}$")
        return key

    def test_recursive_vec_metadata_terminates_with_matching_import_key(self):
        # The Vec argument reaches Component again, without recursively
        # expanding the physical element storage in the parent.
        provider = """package provider
import std.collections.{Vec}
pub trait Renderer {
    fn draw(self) -> i64
}
pub struct Component {
    pub renderer: dyn Renderer,
    pub children: Vec[Component],
}
pub fn draw(component: Component) -> i64 { return component.renderer.draw() }
"""
        self.client.write_text("""package client
import std.collections.{Vec}
import provider.{Component, Renderer, draw}
pub fn relay() -> i64 { return 0 }
""")
        keys = []
        for text in (provider, provider.replace("fn draw(self)", "@no_suspend\n    fn draw(self)")):
            self.provider.write_text(text)
            keys.append(self.entry_key(self.provider, "draw"))
            self.metadata.write_text(self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout)
            self.provider.unlink()
            self.assertEqual(keys[-1], self.entry_key(self.client, "draw"))
            self.metadata.unlink()
        self.assertNotEqual(keys[0], keys[1])

    def test_associated_output_graph_includes_nested_slots(self):
        # No concrete implementation is visible while publishing the ABI.
        for ty in ("dyn Leaf", "Cell", "Option[dyn Leaf]"):
            with self.subTest(ty=ty):
                source = f"""package provider
pub trait Leaf {{
    fn get(self) -> i64
}}
pub struct Cell {{ pub inner: dyn Leaf }}
pub trait Tree {{
    type Item;
    fn read(self) -> Self.Item
}}
pub fn enter(value: dyn Tree[Item = {ty}]) -> i64 {{ return 42 }}
"""
                self.provider.write_text(source)
                before = self.entry_key(self.provider, "enter")
                self.provider.write_text(source.replace("fn get", "@no_suspend\n    fn get"))
                self.assertNotEqual(before, self.entry_key(self.provider, "enter"))

    def test_vec_graph_reuses_private_layout_and_invalidates_slot_changes(self):
        dyn = "dyn Source[Item = Pair]"
        def provider(source):
            before, expr = source.split(f"pub fn make() -> {dyn} {{\n    return ")
            return (before.replace("package provider", "package provider\nimport std.collections.{Vec}") +
                    f"@io\npub fn make() -> Vec[{dyn}] {{\n    let value: {dyn} = " + expr.split("\n")[0] +
                    f"\n    let mut items = Vec[{dyn}].new()\n    items.push(move value)\n    return items\n}}\n")

        client = CLIENT.replace("package client", "package client\nimport std.collections.{Vec}").replace(
            "fn main()", "@io\nfn main()").replace("let value = make()",
            "let mut values = make()\n    defer values.drop()\n    let value = values.remove(0)").replace(
            "return evaluate(value)", "return match value { Some(x) => evaluate(x), None => 0 }")
        self.client.write_text(client)
        fixed = self.root / "fixed.o"
        runner = self.root / "runner.kova"
        runner.write_text('extern "C" fn read_pair() -> i64\n'
                          'fn main() -> i64 { return unsafe { read_pair() } }\n')
        link = (KOVA, "build", runner, "--verify-llvm", f"--link-lib={fixed}",
                f"--link-lib={self.root / 'provider.o'}", "-o", self.exe)
        keys = []
        for source, row in ((COMPACT, "1 40 2"), (WIDE, "2 17 25"),
                            (WIDE.replace("fn tag(self)", "@no_suspend\n    fn tag(self)"), "2 17 25")):
            self.provider.write_text(provider(source))
            keys.append(self.entry_key(self.provider))
            self.native([row])
            self.assertEqual(self.client.read_text(), client)
            self.metadata.write_text(self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout)
            self.provider.unlink()
            self.assertEqual(keys[-1], self.entry_key(self.client))
            if len(keys) == 1:
                self.client.write_text(client.replace("fn main()", '@export("read_pair")\nfn read_pair()'))
                self.invoke(KOVA, "build", self.client, "--verify-llvm", "--emit-obj", "-o", fixed)
                original = fixed.read_bytes()
            self.client.unlink()
            self.metadata.unlink()
            self.assertEqual(fixed.read_bytes(), original)
            self.exe.unlink(missing_ok=True)
            if len(keys) == 3:
                self.assertIn("$dynabi$", self.invoke(*link, expected=4).stderr)
                self.assertFalse(self.exe.exists())
            else:
                self.invoke(*link)
                self.assertEqual(self.invoke(self.exe, expected=42).stdout.splitlines(), [row])
            self.client.write_text(client)
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])

    def test_changed_associated_type_invalidates_unchanged_client(self):
        self.provider.write_text(COMPACT)
        self.native(["1 40 2"])
        self.assertGreater(self.native(["1 40 2"])["cgu_hits"], 0)
        # Keep public names and method order fixed but specialize Item
        # differently. No cached caller may rely on its old Pair binding.
        self.provider.write_text(INTERFACE + """
struct Scalar { value: i64 }
impl Source for Scalar {
    type Item = i64;
    fn read(self, delta: i64) -> Self.Item { return self.value + delta }
    fn tag(self) -> i64 { return 3 }
}
pub fn make() -> dyn Source[Item = i64] {
    return Scalar { value: 40 }
}
""")
        self.invoke(KOVA, "check", self.provider)
        self.exe.unlink()
        for phase in ("check", "build"):
            options = ("-o", self.exe) if phase == "build" else ()
            result = self.invoke(KOVA, phase, self.client, *options, expected=1)
            self.assertIn("E0883", result.stderr)
            self.assertIn("client.kova", result.stderr)
            self.assertFalse(self.exe.exists())
        self.provider.write_text(WIDE)
        self.native(["2 17 25"])
        self.assertEqual(self.client.read_text(), CLIENT)

    def test_domain_survives_erasure_and_associated_output(self):
        self.provider.write_text(ARENA_PROVIDER)
        self.client.write_text(ARENA_CLIENT)
        self.native([])
        self.check_retired_domain()

    def test_domain_survives_provider_metadata_only(self):
        # Both packages import std.mem, so two whole-package objects would
        # embed the SDK twice. Check client code generation separately.
        self.provider.write_text(ARENA_PROVIDER)
        self.metadata.write_text(self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout)
        self.provider.unlink()
        self.client.write_text(ARENA_CLIENT)
        obj = self.root / "client.o"
        self.invoke(KOVA, "build", self.client, "--verify-llvm", "--emit-obj", "-o", obj)
        self.assertGreater(obj.stat().st_size, 0)
        self.check_retired_domain()

    def check_retired_domain(self):
        # The object and then its returned field depend on caller storage.
        # A copied integer has no such lifetime requirement.
        for operation in ("let row = object.read()", "assert_eq(row.arena.limit_bytes(), n)"):
            source = ARENA_CLIENT.replace("    arena.destroy()\n", "").replace(
                "    " + operation, "    arena.destroy()\n    " + operation)
            self.client.write_text(source)
            for phase in ("check", "build"):
                with self.subTest(operation=operation, phase=phase):
                    self.exe.unlink(missing_ok=True)
                    options = ("-o", self.exe) if phase == "build" else ()
                    failure = self.invoke(KOVA, phase, self.client, "--format=json", *options, expected=1)
                    result = json.loads(failure.stdout)
                    report = result["targets"][0] if phase == "check" else result
                    diagnostics = report["diagnostics"]
                    self.assertEqual({row["code"] for row in diagnostics}, {"E0707"}, diagnostics)
                    self.assertTrue(any(operation in source.splitlines()[row["line"] - 1]
                                        for row in diagnostics), diagnostics)
                    self.assertFalse(self.exe.exists())

    def test_cross_package_move_transfers_one_drop_obligation(self):
        client = CLIENT.replace("evaluate(value:", "evaluate(move value:").replace(
            "let value = make()", "let value = make(7)").replace("evaluate(value)", "evaluate(move value)")
        for name, source, row in (("Compact", COMPACT, "1 40 2"), ("Wide", WIDE, "2 17 25")):
            with self.subTest(name=name):
                self.metadata.unlink(missing_ok=True)
                self.provider.write_text(owned_provider(name, source))
                obj = self.root / "provider.o"
                self.invoke(KOVA, "build", self.provider, "--verify-llvm", "--emit-obj", "-o", obj)
                self.metadata.write_text(self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout)
                self.provider.unlink()
                self.client.write_text(client)
                self.native([row, "drop 7"], f"--link-lib={obj}")
                self.client.write_text(client.replace("return evaluate(move value)",
                                                      "let n = evaluate(move value)\n    return n + value.tag()"))
                self.assertIn("E0208", self.invoke(KOVA, "check", self.client, expected=1).stderr)

    def test_drop_once_after_last_child_read_and_after_parent_drain(self):
        self.client.write_text(CANCEL.replace("let parent = make()", "let parent = make(2)")
                                    .replace("let value = make()", "let value = make(1)"))
        for name, source, row, level in (("Compact", COMPACT, "1 40 2", 0),
                                         ("Wide", WIDE, "2 17 25", 2)):
            with self.subTest(name=name):
                self.provider.write_text(owned_provider(name, source))
                self.native(["cancel requested", f"last read {row}", "child released",
                             "drop 1", f"drained {row}", "drop 2"],
                            "--coro-mode=stackless", f"--opt={level}")

    def test_sdk_policy_may_alias_only_nonowning_receivers(self):
        source = """import std.mem.{MemPolicy}

struct Policy { limit: i64 }
impl MemPolicy for Policy {
    pub fn admit(self, size: i64, align: i64) -> bool { return size <= self.limit }
    pub fn record(self, size: i64, align: i64, success: bool) {}
}
fn main() -> i64 {
    let policy: dyn MemPolicy = Policy { limit: 42 }
    let alias = policy
    assert(alias.admit(42, 1))
    assert(!policy.admit(43, 1))
    return 42
}
"""
        self.client.write_text(source)
        self.native([])
        owned = source.replace("struct Policy", "@unique\nstruct Policy").replace(
            "impl MemPolicy", "impl Drop for Policy { fn drop(move self) {} }\nimpl MemPolicy")
        nested = source.replace("struct Policy { limit: i64 }", """@unique
struct Permit { n: i64 }
impl Drop for Permit { fn drop(move self) {} }
struct Policy[T] { limit: i64, permit: T }""").replace(
            "impl MemPolicy for Policy", "impl[T] MemPolicy for Policy[T]").replace(
            "Policy { limit: 42 }", "Policy[Permit] { limit: 42, permit: Permit { n: 7 } }")
        self.exe.unlink()
        for label, program in (("direct", owned), ("nested", nested)):
            self.client.write_text(program)
            for phase in ("check", "build"):
                with self.subTest(shape=label, phase=phase):
                    options = ("-o", self.exe) if phase == "build" else ()
                    failure = self.invoke(KOVA, phase, self.client, *options, expected=1)
                    self.assertIn("E0881", failure.stderr)
                    if label == "direct":
                        self.assertIn("NoDrop", failure.stderr)
                    else:
                        line = next(i for i, text in enumerate(program.splitlines(), 1)
                                    if "let policy: dyn MemPolicy" in text)
                        self.assertIn(f"client.kova:{line}:", failure.stderr)
                    self.assertFalse(self.exe.exists())

    def test_nodrop_alias_requires_matching_metadata_and_object(self):
        # Preserve the metadata and client. Relink against a normal owning
        # implementation with the same name, signature and public records.
        plain = COMPACT.replace("trait Source {", "trait Source: NoDrop {")
        plain = plain.replace("pub fn make()", "@io\npub fn make(ticket: i64)")
        self.provider.write_text(plain)
        obj = self.root / "provider.o"
        self.invoke(KOVA, "build", self.provider, "--emit-obj", "-o", obj)
        self.metadata.write_text(self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout)
        self.provider.unlink()
        self.client.write_text(CLIENT.replace("make()", "make(7)").replace(
            "return evaluate(value)", "let alias = value\n    assert_eq(alias.tag(), value.tag())\n    return evaluate(alias)"))
        self.native(["1 40 2"], f"--link-lib={obj}")
        self.exe.unlink()
        self.provider.write_text(owned_provider("Compact", COMPACT))
        obj.unlink()
        self.invoke(KOVA, "build", self.provider, "--emit-obj", "-o", obj)
        self.provider.unlink()
        failure = self.invoke(KOVA, "build", self.client, f"--link-lib={obj}", "-o", self.exe, expected=4)
        self.assertIn("$dynabi$", failure.stderr)
        self.assertFalse(self.exe.exists())

    def test_incompatible_method_metadata_rejected_before_codegen(self):
        self.provider.write_text(COMPACT)
        baseline = self.invoke(KOVA, "check", self.provider, "--emit-bmeta").stdout
        self.provider.unlink()
        self.metadata.write_text(baseline)
        self.invoke(KOVA, "check", self.client)
        for key, value in (("slot", 1), ("param_abi", ["value", "mut"]),
                           ("param_mut", [False, True]), ("l3_entry_abi", "invalid")):
            with self.subTest(field=key):
                document = json.loads(baseline)
                [trait] = document["summary"]["traits"]
                method = trait["methods"][0]
                self.assertEqual(method["name"], "read")
                self.assertNotEqual(method[key], value)
                method[key] = value
                self.metadata.write_text(json.dumps(document))
                result = self.invoke(KOVA, "check", self.client, expected=1)
                self.assertIn("provider.bmeta", result.stderr)
                self.assertIn("E0891", result.stderr)
                self.assertFalse(self.exe.exists())


if __name__ == "__main__":
    unittest.main()
