"""End-to-end tests for built-in Drop and explicit consumption."""

import json
import subprocess

from .test_pipeline import Case, SUFFIX


TICKET = """
@unique
struct Ticket { id: i64 }
impl Drop for Ticket {
    fn drop(move self) -> void { println(f"{self.id}") }
}
"""


MANUAL = """
@unique
struct Manual { count: i64 }
impl Manual { fn destroy(move self) { println(f"{self.count}") } }
"""


class TraitDropTests(Case):
    def output(self, source, expected):
        run, _ = self.build_and_run(self.source("drops.kova", source))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, expected)

    def reject(self, source, code, hint=None):
        _, report = self.diagnostics(self.source("bad.kova", source))
        messages = [d["message"] for d in report["diagnostics"] if d["code"] == code]
        self.assertTrue(messages, report)
        if hint:
            self.assertTrue(any(hint in m for m in messages), report)

    def test_zero_imports(self):
        self.output(TICKET + """
fn main() {
    let a = Ticket { id: 1 }
    let b = Ticket { id: 2 }
    let c = Ticket { id: 3 }
    a.drop()
    drop(move b)
}
""", "1\n2\n3\n")

    def test_zero_imports_in_qualified_std_package(self):
        self.use_bundled_sources()
        self.output("@qualified_imports\npackage std.drop_probe\n" + TICKET + """
fn main() { let t = Ticket { id: 1 }; drop(move t) }
""", "1\n")

    def test_single_evaluation_and_copyable_noop(self):
        self.output(TICKET + """
fn make() -> Ticket { println("make"); return Ticket { id: 4 } }
fn number() -> i64 { println("number"); return 5 }
fn main() {
    drop(make())
    drop(number())
    let t = Ticket { id: 6 }
    drop[Ticket](move t)
    drop[i64](7)
}
""", "make\n4\nnumber\n6\n")

    def test_nominal_eligibility(self):
        self.reject(TICKET.replace("@unique", ""), "E0724", "@unique")
        self.reject("""
struct Box[T] { value: T }
impl[T] Drop for Box[T] { fn drop(move self) {} }
""", "E0724", "@unique")
        self.use_bundled_sources()
        self.reject("""
import std.collections.{Vec}
struct Wrapper { items: Vec[i64] }
impl Drop for Wrapper { fn drop(move self) {} }
""", "E0724", "@unique")

    def test_receiver_and_signature(self):
        for head in ("@unique\nstruct Tkt { n: i64 }\nimpl Drop for Tkt",
                     "@unique\nstruct Box[T] { n: T }\nimpl[T] Drop for Box[T]"):
            for receiver in ("self", "mut self"):
                with self.subTest(head=head, receiver=receiver):
                    self.reject(head + " { fn drop(" + receiver + ") {} }", "E0724",
                                "Kova's Drop::drop consumes by value; use fn drop(move self)")
            for method, code in (("", "E0723"), ("fn drop(move self, n: i64) {}", "E0724"),
                                 ("fn drop(move self) -> i64 { return 0 }", "E0724")):
                with self.subTest(head=head, method=method):
                    self.reject(head + " { " + method + " }", code)

    def test_shadowing_and_inherent_conflicts(self):
        self.output("""
trait Drop { fn drop(self) }
@unique
struct Other { n: i64 }
impl Drop for Other { fn drop(self) { assert(false) } }
fn drop(n: i64) { println("local") }
impl Other { fn finish(move self) {} }
fn main() { let x = Other { n: 0 }; x.finish(); drop(1) }
""", "local\n")
        self.reject(TICKET + "impl Ticket { fn drop(move self) {} }", "E0724", "conflict")
        self.reject("""
@unique
struct Box[T] { n: T }
impl[T] Box[T] { fn drop(self) {} }
impl[T] Drop for Box[T] { fn drop(move self) {} }
""", "E0724", "conflict")

    def test_explicit_import_and_local_binding(self):
        self.source("helper.kova", """package helper
@io
pub fn drop(n: i64) { println("imported") }
""")
        self.output("""package client
import helper.{drop}
fn main() { drop(1); let drop = 7; assert(drop == 7) }
""", "imported\n")

    def test_destroy_is_an_ordinary_method(self):
        self.output(TICKET + """
impl Ticket { fn destroy(move self) { println("manual") } }
struct Handle { n: i64 }
impl Handle { fn destroy(move self) { println(f"{self.n}") } }
fn main() {
    let a = Ticket { id: 1 }
    let b = Ticket { id: 2 }
    b.destroy()
    let mut h = Handle { n: 3 }
    h = Handle { n: 4 }
    let other = Handle { n: 5 }
    drop(other)
    let explicit = Handle { n: 6 }
    explicit.destroy()
}
""", "manual\n2\n6\n1\n")

    def test_manual_discard(self):
        for body in ("let _ = Manual { count: 1 }",
                     "let m = Manual { count: 1 }; let _ = m"):
            with self.subTest(body=body):
                self.reject(MANUAL + "fn main() { " + body + " }", "E0709")

    def test_manual_wrapper_requires_consumption(self):
        types = MANUAL + """
struct Wrapper { inner: Manual }
enum Event { Empty, Data(Wrapper) }
"""
        wrapper = "Wrapper { inner: Manual { count: 1 } }"
        for init in (f" = {wrapper}", f" = Event.Data({wrapper})", f" = ({wrapper}, 0)",
                     f": [1]Wrapper = [{wrapper}]"):
            for name in ("w", "_"):
                with self.subTest(init=init, name=name):
                    self.reject(types + f"fn main() {{ let {name}{init} }}", "E0709")

    def test_manual_wrapper_consumption_and_drop_boundary(self):
        self.output(MANUAL + """
struct Wrapper { inner: Manual }
fn consume(move w: Wrapper) { w.inner.destroy() }
@unique
struct Guard { inner: Manual }
impl Drop for Guard { fn drop(move self) { self.inner.destroy() } }
struct Outer { guard: Guard }
fn main() {
    let w = Wrapper { inner: Manual { count: 1 } }
    let m = move w.inner
    m.destroy()
    let other = Wrapper { inner: Manual { count: 2 } }
    consume(move other)
    let outer = Outer { guard: Guard { inner: Manual { count: 3 } } }
}
""", "1\n2\n3\n")

    def test_manual_mutation_and_replacement(self):
        self.output(MANUAL + """
fn main() {
    let mut m = Manual { count: 0 }
    m.count = 1
    m.destroy()
}
""", "1\n")
        self.reject(MANUAL + """
fn main() {
    let mut m = Manual { count: 0 }
    m = Manual { count: 1 }
    m.destroy()
}
""", "E0709")
        self.reject(MANUAL + """
struct Wrapper { inner: Manual }
fn main() {
    let mut w = Wrapper { inner: Manual { count: 0 } }
    w.inner = Manual { count: 1 }
    w.inner.destroy()
}
""", "E0709", "overwrite")

    def test_must_use_field_mutation_and_replacement(self):
        source = """
@unique
@must_use("release")
struct Lease { id: i64 }
struct Holder { lease: Lease, count: i64 }
fn finish(move h: Holder) {
    let Holder { lease: move lease, count: count } = move h
    let Lease { id: id } = move lease
    println(f"{id} {count}")
}
fn main() {
    let mut h = Holder { lease: Lease { id: 1 }, count: 0 }
    h.count = 2
"""
        self.output(source + """
    finish(move h)
    h = Holder { lease: Lease { id: 3 }, count: 4 }
    finish(move h)
}
""", "1 2\n3 4\n")
        self.reject(source + """
    h.lease = Lease { id: 3 }
    finish(move h)
}
""", "E0709", "overwrite")

    def test_unique_destroy_requires_explicit_consumption(self):
        manual = """
@unique
struct Token { n: i64 }
impl Token {
    fn destroy(move self) { println(f"{self.n}") }
    fn drop(self) { println("wrong") }
}
"""
        for body in ("", "t = Token { n: 2 }; t.destroy()"):
            self.reject(manual + "fn f() { let mut t = Token { n: 1 }; " + body + " }",
                        "E0709", "implement Drop or explicitly consume")
        self.output(manual + """
fn main() {
    let a = Token { n: 1 }
    let b = Token { n: 2 }
    let c = Token { n: 3 }
    defer a.destroy()
    b.destroy()
    drop(move c)
}
""", "2\n1\n")
        self.reject(manual + "fn f(move t: Token) { t.destroy(); t.destroy() }", "E0208")
        self.reject(manual.replace("destroy(move self)", "destroy(self)") +
                    "fn f(move t: Token) { t.destroy() }", "E0709")

    def test_linear_destroy_requires_explicit_consumption(self):
        linear = """
@unique
@must_use("finish")
struct Token { n: i64 }
impl Token { fn destroy(move self) { let Token { n: n } = move self; println(f"{n}") } }
"""
        for body in ("", "drop(move t)"):
            self.reject(linear + "fn f() { let t = Token { n: 1 }; " + body + " }", "E0709")
        self.output(linear + "fn main() { let t = Token { n: 1 }; defer t.destroy() }", "1\n")

    def test_generic_and_enum_structural_cleanup(self):
        self.output(TICKET + """
@unique
struct Box[T] { value: T }
impl[T] Drop for Box[T] {
    fn drop(move self) { println("box"); drop(move self.value) }
}
@unique
enum Token { Empty, Data(i64) }
impl Drop for Token { fn drop(move self) { println("enum") } }
struct Pair { first: Box[Ticket], second: Token }
fn main() {
    let pair = Pair { first: Box[Ticket] { value: Ticket { id: 1 } }, second: Token.Data(2) }
    let other = Box[i64] { value: 3 }
    other.drop()
}
""", "box\nenum\nbox\n1\n")

    def test_reuse_and_borrowed_receiver(self):
        for expr in ("t.drop()", "drop(move t)", "drop[Ticket](move t)"):
            with self.subTest(expr=expr):
                self.reject(TICKET + "fn f(move t: Ticket) { " + expr + "; t.drop() }", "E0208")
                self.reject(TICKET + "fn f(t: Ticket) { " + expr + " }", "E0713")

    def test_strict_owner_requires_consumption(self):
        strict = TICKET.replace("@unique", '@unique\n@must_use("finish")')
        for body in ("", "t = Ticket { id: 2 }; t.drop()", "drop(move t)", "drop[Ticket](move t)"):
            with self.subTest(body=body):
                self.reject(strict + "fn f() { let mut t = Ticket { id: 1 }; " + body + " }", "E0709")

    def test_early_return_defer_break_continue(self):
        self.output(TICKET + """
fn early(flag: bool) {
    let a = Ticket { id: 1 }
    defer a.drop()
    let b = Ticket { id: 2 }
    if flag { return }
    println("late")
}
fn main() {
    early(true)
    let mut i = 2
    while i < 5 {
        i += 1
        let t = Ticket { id: i }
        if i == 3 { continue }
        break
    }
}
""", "2\n1\n3\n4\n")

    def test_overwrite_and_try_failure(self):
        self.output(TICKET + """
fn next(fail: bool) -> Result[Ticket, i64] {
    println("rhs")
    if fail { return Err(0) }
    return Ok(Ticket { id: 2 })
}
fn attempt(fail: bool) -> Result[i64, i64] {
    let mut t = Ticket { id: 1 }
    t = try next(fail)
    println("done")
    return Ok(0)
}
fn main() { assert(attempt(false).is_ok()); assert(attempt(true).is_err()) }
""", "rhs\n1\ndone\n2\nrhs\n1\n")

    def test_panic_and_unwind(self):
        self.use_bundled_sources()
        self.output("import std.err.{isolate}\n" + TICKET + """
fn crash() -> i64 {
    let mut t = Ticket { id: 1 }
    t = Ticket { id: 2 }
    let done = Ticket { id: 3 }
    drop(move done)
    assert_msg(false, "trap")
    return 0
}
fn main() { let trapped = isolate[i64](|| { crash() }); assert(trapped.is_err()) }
""", "1\n3\n2\n")

    def test_destructor_effects(self):
        for contract, action, code in (
            ("@pure\n", 'println("drop")', "E0238"),
            ("pub ", 'println("drop")', "E0238"),
            ("@no_alloc\n", 'let s = f"{self.id}"', "E0219"),
            ("@no_suspend\n", "let n = select { tick_ns(0) => 0 }", "E0220"),
        ):
            fixture = TICKET.replace("struct Ticket", "pub struct Ticket").replace('println(f"{self.id}")', action)
            for call in ("", "t.drop()", "drop(move t)", "drop[Ticket](move t)"):
                with self.subTest(contract=contract, call=call):
                    self.reject(fixture + contract + "fn use_it(move t: Ticket) { " + call + " }", code)
            transferred = fixture + contract + "fn pass(move t: Ticket) -> Ticket { return move t }"
            if code == "E0220":
                self.reject(transferred, code, "Drop must be synchronous")
            else:
                self.ok(["check", self.source("transfer.kova", transferred)])

    def test_container_payloads(self):
        self.use_bundled_sources()
        self.output("import std.collections.{Vec, HashMap}\n" + TICKET + """
fn main() {
    let mut outer = Vec[Vec[Ticket]].new()
    let mut items = Vec[Ticket].new()
    items.push(Ticket { id: 1 })
    items.clear()
    items.push(Ticket { id: 2 })
    outer.push(move items)
    let mut map = HashMap[i64, Ticket].new()
    let _ = map.insert(1, Ticket { id: 3 })
    let _ = map.insert(1, Ticket { id: 4 })
    let _ = map.remove(1)
    let _ = map.insert(2, Ticket { id: 5 })
    map.clear()
}
""", "1\n3\n4\n5\n2\n")

    def test_manager_lifetime(self):
        self.use_bundled_sources()
        self.output("""
import std.mem.{ByteSize, ArenaMgr, QuotaArenaMgr, MemPolicy, PolicyMgr}
struct Item { n: i64 }
struct Allow { limit: i64 }
impl MemPolicy for Allow {
    pub fn admit(self, size: i64, align: i64) -> bool { return size <= self.limit }
    pub fn record(self, size: i64, align: i64, success: bool) {}
}
fn main() {
    let arena = ArenaMgr.new(ByteSize.b(4096))
    defer arena.destroy()
    let quota = QuotaArenaMgr.new(ByteSize.b(4096))
    defer { unsafe { quota.destroy() } }
    let mgr = PolicyMgr.new(quota, Allow { limit: 4096 })
    for i in 0..2 {
        with (mem: arena) { let a = new Item { n: i }; assert(a.n == i) }
        with (mem: mgr) { let b = new Item { n: i }; assert(b.n == i) }
    }
    assert(mgr.used_bytes() > 0)
}
""", "")
        self.reject("import std.mem.{PoolMgr}\nfn f() { let p = PoolMgr.new(16, 1); p.destroy() }", "E0223")

    def test_source_and_metadata_dispatch(self):
        provider = self.source("provider.kova", """package provider
@unique
pub struct Ticket { pub n: i64 }
impl Drop for Ticket { fn drop(move self) { println(f"{self.n}") } }
@unique
pub struct Box[T] { pub n: T }
impl[T] Drop for Box[T] { fn drop(move self) { println("box") } }
""")
        consumer = self.source("client.kova", """package client
import provider.{Ticket, Box}
fn main() {
    let t = Ticket { n: 1 }
    let u = Ticket { n: 2 }
    let a = Box[i64] { n: 3 }
    let b = Box[bool] { n: true }
    t.drop()
    a.drop()
}
""")
        expected = "1\nbox\nbox\n2\n"
        self.assertEqual(self.ok(["run", consumer]).stdout, expected)
        metadata = self.bmeta(provider)
        self.assertNotIn("std.prelude", metadata["summary"].get("dependencies", []))
        obj = self.work / "provider.o"
        self.ok(["build", provider, "--emit-obj", "-o", obj])
        provider.unlink()
        self.source("provider.bmeta", json.dumps(metadata))
        exe = self.work / ("client" + SUFFIX)
        self.ok(["build", consumer, f"--link-lib={obj}", "-o", exe])
        self.assertEqual(subprocess.check_output([exe], text=True, timeout=120), expected)

    def test_partial_move_boundaries(self):
        owner = TICKET + """
@unique
struct Owner { inner: Ticket }
impl Drop for Owner { fn drop(move self) { drop(move self.inner) } }
struct Pair { first: Owner, second: Ticket }
"""
        self.reject(owner + "fn f(move x: Owner) { let t = move x.inner }", "E0713")
        self.reject(owner + "fn f(move p: Pair) { p.first.inner.drop() }", "E0713")
        self.output(owner + """
fn main() {
    let p = Pair { first: Owner { inner: Ticket { id: 1 } }, second: Ticket { id: 2 } }
    let x = move p.first
}
""", "1\n2\n")
        manual = owner.replace("Drop for Owner { fn drop", "Owner { fn destroy")
        self.output(manual + """
fn main() {
    let p = Pair { first: Owner { inner: Ticket { id: 1 } }, second: Ticket { id: 2 } }
    let t = move p.first.inner
}
""", "1\n2\n")

    def test_nested_field_replacement(self):
        self.output(TICKET + """
struct Payload { ticket: Ticket }
@unique
struct Owner { payload: Payload }
impl Drop for Owner { fn drop(move self) { self.payload.ticket.drop() } }
struct Wrapper { owner: Owner }
fn next(fail: bool) -> Result[Ticket, i64] {
    println("rhs")
    if fail { return Err(0) }
    return Ok(Ticket { id: 2 })
}
fn attempt(fail: bool) -> Result[i64, i64] {
    let mut w = Wrapper { owner: Owner { payload: Payload { ticket: Ticket { id: 1 } } } }
    w.owner.payload.ticket = try next(fail)
    println("done")
    return Ok(0)
}
fn main() { assert(attempt(false).is_ok()); assert(attempt(true).is_err()) }
""", "rhs\n1\ndone\n2\nrhs\n1\n")

    def test_recursive_receiver(self):
        for action in ("self.drop()", "drop(move self)", "drop[Ticket](move self)"):
            self.reject(TICKET.replace('println(f"{self.id}")', action), "E0713", "recursively")
        self.ok(["check", self.source("transfer.kova",
            TICKET.replace('println(f"{self.id}")', "release(move self)") +
            'fn release(move x: Ticket) { println(f"{x.id}") }')])

    def metadata_client(self, declarations, client, expected):
        provider = self.source("provider.kova", "package provider\n" + declarations)
        consumer = self.source("client.kova", "package client\n" + client)
        metadata = self.bmeta(provider)
        obj = self.work / "provider.o"
        self.ok(["build", provider, "--emit-obj", "-o", obj])
        provider.unlink()
        self.source("provider.bmeta", json.dumps(metadata))
        exe = self.work / ("client" + SUFFIX)
        self.ok(["build", consumer, f"--link-lib={obj}", "-o", exe])
        self.assertEqual(subprocess.check_output([exe], text=True, timeout=120), expected)

    def test_generic_private_field_metadata(self):
        self.metadata_client("""
@unique
pub struct Box[T] { secret: T }
impl[T] Drop for Box[T] { fn drop(move self) { println(f"{self.secret}") } }
pub fn make() -> Box[i64] { return Box[i64] { secret: 42 } }
""", "import provider.{make}\nfn main() { let b = make() }", "42\n")
        self.reject("""package client
import provider.{make}
fn main() { let b = make(); println(f"{b.secret}") }
""", "E0212")

    def test_generic_private_helpers_metadata(self):
        self.metadata_client("""
@unique
pub struct Box[T] { secret: T, id: i64 }
fn log_id(id: i64) { println(f"{id}") }
fn release(id: i64) { log_id(id) }
fn dispose[T](move value: T, id: i64) { drop(move value); release(id) }
impl[T] Drop for Box[T] { fn drop(move self) { let id = self.id; dispose[T](move self.secret, id) } }
pub fn make() -> Box[i64] { return Box[i64] { secret: 7, id: 42 } }
""", """import provider.{make}
fn dispose[T](move value: T, id: i64) { assert(false) }
fn main() { let b = make() }
""", "42\n")

    def test_generic_private_methods_metadata(self):
        self.metadata_client("""
struct Handle { id: i64 }
fn log_id(id: i64) { println(f"{id}") }
impl Handle { fn release(self) { log_id(self.id) } }
@unique
pub struct Box[T] { value: T, handle: Handle }
impl[T] Box[T] {
    fn release_inner(self) { self.handle.release() }
}
impl[T] Drop for Box[T] { fn drop(move self) { self.release_inner() } }
pub fn make() -> Box[i64] { return Box[i64] { value: 7, handle: Handle { id: 42 } } }
""", """import provider.{make}
fn release_inner() { assert(false) }
fn main() { let x = make() }
""", "42\n")
        self.reject("""package client
import provider.{make}
fn main() { let x = make(); x.release_inner() }
""", "E0201", "release_inner")

    def test_generic_local_receiver_metadata(self):
        self.metadata_client("""
struct Handle { id: i64 }
impl Handle { fn release(self) { println(f"{self.id}") } }
fn copy_handle(h: Handle) -> Handle { return h }
fn finish(h: Handle) {
    h.release()
    let other: Handle = h
    other.release()
    copy_handle(h).release()
}
@unique
pub struct Box[T] { value: T, handle: Handle }
impl[T] Drop for Box[T] {
    fn drop(move self) { let h = self.handle; h.release(); finish(h) }
}
pub fn make() -> Box[i64] { return Box[i64] { value: 7, handle: Handle { id: 42 } } }
""", "import provider.{make}\nfn main() { let x = make() }", "42\n42\n42\n42\n")

    def test_drop_rejects_opaque_import_without_suspension_evidence(self):
        provider = self.source("provider.kova", """package provider
pub fn release() {}
""")
        metadata = self.bmeta(provider)
        provider.unlink()
        self.source("provider.bmeta", json.dumps(metadata))
        self.reject("""package client
import provider.{release}
@unique
struct Ticket { id: i64 }
impl Drop for Ticket { fn drop(move self) { release() } }
fn main() { let t = Ticket { id: 1 } }
""", "E0220", "Drop must be synchronous")

    def test_generic_mixed_visibility_receivers_metadata(self):
        self.metadata_client("""
struct PrivHandle { id: i64 }
impl PrivHandle { fn release(mut self) { println(f"private {self.id}") } }
pub struct PubHandle { pub id: i64 }
impl PubHandle {
    @io
    @no_suspend
    pub fn release(mut self) { println(f"public {self.id}") }
}
fn public_handle(id: i64) -> PubHandle { return PubHandle { id: id } }
@unique
pub struct Box[T] { value: T, priv_handle: PrivHandle }
impl[T] Drop for Box[T] {
    fn drop(move self) {
        let mut h = self.priv_handle
        h.release()
        let mut p = public_handle(82)
        p.release()
    }
}
pub fn make() -> Box[i64] { return Box[i64] { value: 7, priv_handle: PrivHandle { id: 41 } } }
""", "import provider.{make}\nfn main() { let x = make() }", "private 41\npublic 82\n")

    def test_generic_same_private_receiver_metadata(self):
        links = []
        for suffix, field, value, extra_field, extra_value in (
            ("a", "id", 41, "", ""),
            ("b", "code", 82, "pad: i64, ", "pad: 0, "),
        ):
            package = f"pkg_{suffix}"
            box = f"Box{suffix.upper()}"
            provider = self.source(f"{package}.kova", f"""package {package}
struct Handle {{ {extra_field}{field}: i64 }}
impl Handle {{ fn release(mut self) {{ println(f"{{self.{field}}}") }} }}
@unique
pub struct {box}[T] {{ value: T, pub handle: Handle }}
impl[T] {box}[T] {{
    fn finish(self) {{ let mut h = self.handle; h.release() }}
}}
impl[T] Drop for {box}[T] {{ fn drop(move self) {{ self.finish() }} }}
pub fn make_{suffix}() -> {box}[i64] {{
    return {box}[i64] {{ value: 7, handle: Handle {{ {extra_value}{field}: {value} }} }}
}}
""")
            metadata = self.bmeta(provider)
            self.assertFalse(metadata["summary"].get("qualified_imports"))
            obj = provider.with_suffix(".o")
            self.ok(["build", provider, "--emit-obj", "-o", obj])
            provider.unlink()
            self.source(f"{package}.bmeta", json.dumps(metadata))
            links.append(f"--link-lib={obj}")

        imports = """package client
import pkg_a.{make_a}
import pkg_b.{make_b}
"""
        consumer = self.source("client.kova", imports + """
struct Handle { local: i64 }
impl Handle { fn release(self) { println(f"{self.local}") } }
fn main() {
    let a = make_a()
    let b = make_b()
    drop(move a)
    drop(move b)
    let h = Handle { local: 99 }
    h.release()
}
""")
        exe = self.work / ("client" + SUFFIX)
        self.ok(["build", consumer, *links, "-o", exe])
        self.assertEqual(subprocess.check_output([exe], text=True, timeout=120), "41\n82\n99\n")
        for suffix in ("a", "b"):
            self.reject(imports + f"fn main() {{ let x = make_{suffix}(); x.finish() }}",
                        "E0201", "finish")
            self.reject(imports + f"fn main() {{ let mut x = make_{suffix}(); x.handle.release() }}",
                        "E0201", "release")
        self.reject(imports + "fn leak(h: Handle) { h.release() }\nfn main() {}",
                    "E0202", "Handle")

    def test_inferred_metadata_guarantees(self):
        provider = """
@unique
pub struct Token { pub id: i64 }
impl Drop for Token { fn drop(move self) {} }
"""
        client = """
import provider.{Token}
@pure
@no_alloc
@no_suspend
fn consume(move x: Token) { drop(move x) }
fn main() { consume(Token { id: 1 }) }
"""
        self.source("provider.kova", "package provider\n" + provider)
        self.ok(["check", self.source("client.kova", "package client\n" + client)])
        self.metadata_client(provider, client, "")

    def test_qualified_generic_drop_effects(self):
        self.use_bundled_sources()
        prefix = "@qualified_imports\npackage client\n"
        generic = """
@no_alloc
fn consume[T](move x: T) { drop(1); drop[i64](2); drop(move x) }
"""
        self.output(prefix + generic + "fn main() { consume[i64](3) }", "")
        (self.source_dir / "drops.kova").unlink()
        alloc = TICKET.replace('println(f"{self.id}")', 'let s = f"{self.id}"')
        self.reject(prefix + alloc + generic +
                    "fn main() { consume[Ticket](Ticket { id: 1 }) }", "E0219")
        self.reject(prefix + alloc + """
@no_alloc
fn unused[T](move x: Ticket) { drop(move x) }
""", "E0219")
        self.reject(prefix + alloc + """
@no_alloc
fn make() -> Ticket { return Ticket { id: 1 } }
@no_alloc
fn unused[T]() { drop(make()) }
""", "E0219")
