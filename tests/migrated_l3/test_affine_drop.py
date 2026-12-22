"""Black-box regression cases for W-03 ownership and cleanup."""

from .test_pipeline import Case


class AffineDropTests(Case):
    def test_mutation_hint_names_owner(self):
        source = self.source("immutable.kova", """
struct Counter { n: i64 }
impl Counter { fn bump(mut self) { self.n += 1 } }
fn f() {
    let counter = Counter { n: 0 }
    counter.bump()
    counter.n = 3
}
""")
        _, report = self.diagnostics(source)
        errors = [d for d in report["diagnostics"] if d["code"] == "E0203"]
        self.assertEqual(len(errors), 2, report)
        for error in errors:
            self.assertIn("let mut counter", error["message"])

    RESOURCE = """
@unique
struct Ticket { n: i64 }
impl Drop for Ticket { fn drop(move self) -> void { println(f"{self.n}") } }
struct Pair { first: Ticket, second: Ticket }
"""

    def assert_drops(self, body, expected):
        run, _ = self.build_and_run(self.source("drops.kova", self.RESOURCE + body))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), list(map(str, expected)))

    def test_partial_move_and_overwrite(self):
        self.assert_drops("""
fn main() {
    let mut p = Pair { first: Ticket { n: 1 }, second: Ticket { n: 2 } }
    p.first = Ticket { n: 3 }
    let t = move p.first
    t.drop()
}
""", [1, 3, 2])

    def test_reverse_order_and_active_payload(self):
        self.assert_drops("""
enum Event { Empty, Data(Pair, Ticket) }
fn main() {
    let e = Event.Data(Pair { first: Ticket { n: 1 }, second: Ticket { n: 2 } }, Ticket { n: 3 })
    let array: [2]Ticket = [Ticket { n: 4 }, Ticket { n: 5 }]
    let pair = (Ticket { n: 6 }, Ticket { n: 7 })
    let opt: Option[Ticket] = Some(Ticket { n: 8 })
}
""", range(8, 0, -1))

    def test_transfer_and_explicit_drop(self):
        self.assert_drops("""
fn make() -> Ticket { let t = Ticket { n: 9 }; return t }
fn main() {
    let t = make()
    builtin.drop_in_place[Ticket](move t)
    println("0")
}
""", [9, 0])

    def test_strict_nested_owner(self):
        source = self.source("strict.kova", """
@unique
@must_use("finish the permit")
struct Permit { n: i64 }
struct Outer { permit: Permit }
fn f() { let wrapper = Outer { permit: Permit { n: 1 } } }
""")
        self.assertIn("E0709", self.diagnostic_codes(source))

    def test_branch_and_propagation(self):
        self.assert_drops("""
fn fail() -> Result[i64, i64] { return Err(1) }
fn attempt(flag: bool) -> Result[i64, i64] {
    let a = Ticket { n: 1 }
    let b = Ticket { n: 2 }
    if flag { a.drop() }
    let n = fail()?
    return Ok(n)
}
fn main() {
    let x = attempt(true) catch { 0 }
    let y = attempt(false) catch { 0 }
}
""", [1, 2, 2, 1])

    def test_channel_inline_boxed_failed_send_and_receive(self):
        self.use_bundled_sources()
        source = self.source("channel_drop.kova", "import std.sync\n" + self.RESOURCE + """
fn main() {
    let small = Channel[Ticket].new(2)
    let first = Ticket { n: 1 }
    small.send(move first) catch { assert(false) }
    small.send(Ticket { n: 2 }) catch { assert(false) }
    let received = small.recv() catch { return }
    received.drop()
    small.destroy()
    let big = Channel[Pair].new(1)
    big.send(Pair { first: Ticket { n: 3 }, second: Ticket { n: 4 } }) catch { assert(false) }
    big.close()
    big.send(Pair { first: Ticket { n: 5 }, second: Ticket { n: 6 } }) catch {}
    big.destroy()
}
""")
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["1", "2", "6", "5", "4", "3"])

    def test_buffers_clear_remove_replace_and_nested_destroy(self):
        self.use_bundled_sources()
        source = self.source("buffers.kova", "import std.collections\n" + self.RESOURCE + """
fn make_items() -> Vec[Ticket] {
    let mut items = Vec[Ticket].new()
    items.push(Ticket { n: 1 })
    items.push(Ticket { n: 2 })
    items.clear()
    items.push(Ticket { n: 3 })
    return move items
}
fn main() {
    let mut outer = Vec[Vec[Ticket]].new()
    outer.push(make_items())
    assert(outer.len() == 1)
    let mut map = HashMap[i64, Ticket].new()
    let _ = map.insert(5, Ticket { n: 4 })
    let _ = map.insert(5, Ticket { n: 5 })
    let _ = map.insert(6, Ticket { n: 6 })
    let _ = map.remove(5)
    map.clear()
    let _ = map.insert(7, Ticket { n: 7 })
}
""")
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["2", "1", "4", "5", "6", "7", "3"])

    def test_array_element_move_is_rejected(self):
        source = self.source("array_move.kova", self.RESOURCE + """
fn offset() -> i64 { println("0"); return 1 }
fn main() {
    let t = Ticket { n: 1 }
    defer t.drop()
    let mut array: [2]Ticket = [Ticket { n: 2 }, Ticket { n: 3 }]
    array[1] = Ticket { n: 4 }
    let item = move array[offset()]
    item.drop()
}
""")
        result = self.invoke(["check", source, "--format=json"])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("moving an array element is unsupported", result.stdout + result.stderr)

    def test_excessive_cleanup_nesting_is_rejected(self):
        declarations = ["struct N0 { child: Ticket }"]
        for index in range(1, 18):
            declarations.append(f"struct N{index} {{ child: N{index - 1} }}")
        expression = "Ticket { n: 1 }"
        for index in range(18):
            expression = f"N{index} {{ child: {expression} }}"
        source = self.source("deep_cleanup.kova", self.RESOURCE + "\n" + "\n".join(declarations) + f"""
fn main() {{
    let value = {expression}
}}
""")
        binary = self.work / "deep_cleanup"
        result = self.invoke(["build", source, "-o", binary])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("unique cleanup nesting exceeds 16", result.stdout + result.stderr)

    def test_no_implicit_array_element_copy(self):
        source = self.source("copy.kova", self.RESOURCE + """
fn f() {
    let items: [1]Ticket = [Ticket { n: 1 }]
    let copy = items[0]
}
""")
        self.assertIn("E0713", self.diagnostic_codes(source))

    def test_match_transfer_is_local_to_selected_arm(self):
        self.assert_drops("""
fn choose(flag: bool) {
    let e: Option[Ticket] = Some(Ticket { n: 1 })
    match e {
        Some(move t) if flag => { println("2") },
        _ => { println("3") },
    }
    println("0")
}
fn main() { choose(true); choose(false) }
""", [2, 1, 0, 3, 0, 1])

    def test_result_observation_preserves_live_payload(self):
        self.assert_drops("""
fn main() {
    let a: Result[Ticket, Ticket] = Ok(Ticket { n: 1 })
    let b: Result[Ticket, Ticket] = Err(Ticket { n: 2 })
    assert(a.is_ok())
    assert(b.is_err())
}
""", [2, 1])

    def test_owned_slot_cannot_be_copied(self):
        self.use_bundled_sources()
        source = self.source("alias.kova", "import std.collections\n" + self.RESOURCE + """
fn f(items: Vec[Ticket]) { let copy = items[0] }
""")
        self.assertIn("E0713", self.diagnostic_codes(source))

    def test_transition_real_buffer_and_cold_packet(self):
        # Wrap the real Bytes owner so its destructor is observable.
        self.use_bundled_sources()
        source = self.source("transition.kova", """
import std.collections.{Vec, HashMap}
import std.bytes.{Bytes}
import std.err.{AnyError}

@unique
struct OwnedBytes { raw: Bytes, id: i64 }
impl Drop for OwnedBytes {
    fn drop(move self) -> void { let id = self.id; self.raw.drop(); println(f"buf {id}") }
}
@unique
struct OwnedError { raw: AnyError }
impl Drop for OwnedError {
    fn drop(move self) -> void { self.raw.drop(); println("err") }
}
fn owned(text: String, id: i64) -> OwnedBytes {
    let raw = Bytes.from_str(text) catch { assert(false); Bytes.new() }
    return OwnedBytes { raw: move raw, id: id }
}
fn main() {
    let mut v = Vec[OwnedBytes].new()
    v.push(owned("one", 1))
    let mut m = HashMap[i64, OwnedBytes].new()
    let _ = m.insert(1, owned("two", 2))
    let result: Result[OwnedBytes, OwnedError] = Err(OwnedError { raw: AnyError.new("test") })
    assert(result.is_err())
}
""")
        run, _ = self.build_and_run(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), ["err", "buf 2", "buf 1"])

    def test_observed_result_still_owns_payload(self):
        source = self.source("duplicate.kova", self.RESOURCE + """
fn f() {
    let r: Result[Ticket, i64] = Ok(Ticket { n: 1 })
    assert(r.is_ok())
    let duplicate = r
    assert(duplicate.is_ok())
}
""")
        self.assertIn("E0713", self.diagnostic_codes(source))

    def test_terminal_release_transfers_once(self):
        self.use_bundled_sources()
        self.RESOURCE = "import std.collections\n" + self.RESOURCE
        self.assert_drops("""
fn main() {
    let mut items = Vec[Ticket].new()
    items.push(Ticket { n: 1 })
    items.drop()
    let mut map = HashMap[i64, Ticket].new()
    let _ = map.insert(0, Ticket { n: 2 })
    map.drop()
    println("0")
}
""", [1, 2, 0])

    def test_affine_vector_rejects_shallow_clones(self):
        self.use_bundled_sources()
        for method, code in (("clone", "E0713"), ("try_clone_owned", "E0201")):
            with self.subTest(method=method):
                source = self.source(method + ".kova", "import std.collections\n" + self.RESOURCE + """
fn f(items: Vec[Ticket]) { let copy = items.METHOD() }
""".replace("METHOD", method))
                self.assertIn(code, self.diagnostic_codes(source))

    def test_nested_element_move_is_rejected(self):
        source = self.source("nested.kova", self.RESOURCE + """
fn f() {
    let items: [1]Pair = [Pair { first: Ticket { n: 1 }, second: Ticket { n: 2 } }]
    let t = move items[0].first
    t.drop()
}
""")
        self.assertIn("E0713", self.diagnostic_codes(source))

    def test_strict_sibling_cannot_be_forgotten(self):
        source = self.source("permits.kova", """
@unique
@must_use("finish the permit")
struct Permit { n: i64 }
impl Permit { fn finish(move self) -> void {} }
struct Wrapper { first: Permit, second: Permit }
fn f() {
    let wrapper = Wrapper { first: Permit { n: 1 }, second: Permit { n: 2 } }
    let p = move wrapper.first
    p.finish()
}
""")
        self.assertIn("E0709", self.diagnostic_codes(source))

    def test_array_transfer_is_rejected(self):
        source = self.source("array_transfer.kova", self.RESOURCE + """
fn transfer(i: i64) {
    let mut items: [2]Ticket = [Ticket { n: 1 }, Ticket { n: 2 }]
    items[0] = move items[0]
    items[0] = move items[i]
    println("0")
}
fn main() { transfer(0); transfer(1) }
""")
        result = self.invoke(["check", source, "--format=json"])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("moving an array element is unsupported", result.stdout + result.stderr)

    def test_result_array_transfer_is_rejected(self):
        source = self.source("result_array_transfer.kova", self.RESOURCE + """
fn transfer(i: i64) {
    let mut items: [2]Result[Ticket, i64] = [Ok(Ticket { n: 1 }), Ok(Ticket { n: 2 })]
    items[0] = move items[0]
    items[0] = move items[i]
    println("0")
}
fn main() { transfer(0); transfer(1) }
""")
        result = self.invoke(["check", source, "--format=json"])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("moving an array element is unsupported", result.stdout + result.stderr)

    def test_guarded_partial_match_rejected(self):
        source = self.source("siblings.kova", self.RESOURCE + """
enum Event { Data(Ticket, Ticket), Empty }
fn f(flag: bool) {
    let e = Event.Data(Ticket { n: 1 }, Ticket { n: 2 })
    match e {
        Event.Data(move first, _) if flag => { first.drop() },
        _ => {},
    }
}
""")
        self.assertIn("E0713", self.diagnostic_codes(source))

    def test_temporary_receive_tag_drops_only_the_temporary(self):
        self.use_bundled_sources()
        self.RESOURCE = "import std.sync\n" + self.RESOURCE
        self.assert_drops("""
fn main() {
    let c = Channel[Ticket].new(3)
    c.send(Ticket { n: 1 }) catch { return }
    c.send(Ticket { n: 2 }) catch { return }
    c.send(Ticket { n: 3 }) catch { return }
    assert(c.recv().is_ok())
    assert(c.try_recv().is_some())
    let last = c.recv()
    assert(last.is_ok())
    assert(last.is_ok())
    c.destroy()
    println("0")
}
""", [1, 2, 0, 3])

    def test_panic_uses_current_owner_and_move_flags(self):
        self.use_bundled_sources()
        self.RESOURCE = "import std.err.{isolate}\n" + self.RESOURCE
        self.assert_drops("""
fn crash() -> i64 {
    let mut t = Ticket { n: 1 }
    t = Ticket { n: 2 }
    let p = Pair { first: Ticket { n: 3 }, second: Ticket { n: 4 } }
    let moved = move p.first
    moved.drop()
    assert_msg(false, "stop")
    return 0
}
fn main() {
    let trapped = isolate[i64](|| { crash() })
    assert(trapped.is_err())
    println("0")
}
""", [1, 3, 4, 2, 0])

    def test_loop_break_and_continue(self):
        self.assert_drops("""
fn main() {
    let mut i = 0
    while i < 3 {
        i += 1
        let t = Ticket { n: i }
        if i == 1 { continue }
        break
    }
    println("0")
}
""", [1, 2, 0])

    def test_argument_guard_until_call(self):
        self.assert_drops("""
fn consume(move ticket: Ticket, n: i64) { println("8") }
fn fail(ok: bool) -> Result[i64, i64] {
    if ok { return Ok(1) }
    return Err(0)
}
fn attempt(n: i64) -> Result[i64, i64] {
    let ticket = Ticket { n: n }
    consume(move ticket, fail(n == 2)?)
    return Ok(0)
}
fn main() {
    assert(attempt(1).is_err())
    assert(attempt(2).is_ok())
}
""", [1, 8, 2])

    def test_indexed_and_explicit_borrow_hints(self):
        source = self.source("owners.kova", """
struct Box { n: i64 }
impl Box { fn index_set(mut self, key: i64, value: i64) { self.n = value } }
fn update(mut value: i64) { value = 2 }
fn f() {
    let items = Box { n: 0 }
    items[0] = 1
    let counter = Box { n: 1 }
    update(mut counter.n)
}
""")
        _, report = self.diagnostics(source)
        messages = [d["message"] for d in report["diagnostics"] if d["code"] == "E0203"]
        for owner in ("items", "counter"):
            self.assertTrue(any("let mut " + owner in msg for msg in messages), report)

    def test_local_overwrite_self_move_and_reinit(self):
        self.assert_drops("""
fn main() {
    let mut t = Ticket { n: 1 }
    t = Ticket { n: 2 }
    t = move t
    let u = Ticket { n: 3 }
    t = move u
    let moved = move t
    moved.drop()
    t = Ticket { n: 4 }
}
""", [1, 2, 3, 4])

    def test_local_overwrite_preserves_old_value_on_rhs_failure(self):
        self.assert_drops("""
fn fail_ticket() -> Result[Ticket, i64] { return Err(1) }
fn attempt() -> Result[i64, i64] {
    let mut t = Ticket { n: 1 }
    t = fail_ticket()?
    return Ok(0)
}
fn main() {
    let r = attempt() catch { 0 }
    assert(r == 0)
    println("0")
}
""", [1, 0])

    def test_nested_struct_enum_option_result_and_array_variants(self):
        self.assert_drops("""
struct Outer { top: Ticket, inner: Pair, tail: Ticket }
enum Event { Empty, Data(Pair, Ticket) }
fn main() {
    let outer = Outer {
        top: Ticket { n: 1 },
        inner: Pair { first: Ticket { n: 2 }, second: Ticket { n: 3 } },
        tail: Ticket { n: 4 },
    }
    let inactive_ev = Event.Empty
    let active_ev = Event.Data(Pair { first: Ticket { n: 5 }, second: Ticket { n: 6 } }, Ticket { n: 7 })
    let arr: [2]Ticket = [Ticket { n: 8 }, Ticket { n: 9 }]
    let opt_none: Option[Ticket] = None
    let opt_some: Option[Ticket] = Some(Ticket { n: 10 })
    let res_ok: Result[Ticket, Pair] = Ok(Ticket { n: 11 })
    let res_err: Result[Ticket, Pair] = Err(Pair { first: Ticket { n: 12 }, second: Ticket { n: 13 } })
}
""", range(13, 0, -1))

    def test_custom_drop_continues_dropping_still_owned_fields(self):
        self.assert_drops("""
@unique
struct CustomOuter { first: Ticket, second: Ticket }
impl Drop for CustomOuter {
    fn drop(move self) -> void { println("10") }
}
@unique
struct CustomPartial { first: Ticket, second: Ticket }
impl Drop for CustomPartial {
    fn drop(move self) -> void { self.first.drop(); println("20") }
}
fn main() {
    let a = CustomOuter { first: Ticket { n: 1 }, second: Ticket { n: 2 } }
    let b = CustomPartial { first: Ticket { n: 3 }, second: Ticket { n: 4 } }
}
""", [3, 20, 4, 10, 2, 1])

    def test_large_array_reverse_drop_order(self):
        self.assert_drops("""
fn main() {
    let arr: [18]Ticket = [
        Ticket { n: 1 }, Ticket { n: 2 }, Ticket { n: 3 },
        Ticket { n: 4 }, Ticket { n: 5 }, Ticket { n: 6 },
        Ticket { n: 7 }, Ticket { n: 8 }, Ticket { n: 9 },
        Ticket { n: 10 }, Ticket { n: 11 }, Ticket { n: 12 },
        Ticket { n: 13 }, Ticket { n: 14 }, Ticket { n: 15 },
        Ticket { n: 16 }, Ticket { n: 17 }, Ticket { n: 18 },
    ]
}
""", range(18, 0, -1))

    def test_custom_drop_conditional_field_consume_and_early_return(self):
        self.assert_drops("""
@unique
struct CustomCond { flag: bool, early: bool, first: Ticket, second: Ticket }
impl Drop for CustomCond {
    fn drop(move self) -> void {
        if self.early {
            println("30")
            return
        }
        if self.flag {
            self.first.drop()
            println("10")
        } else {
            self.second.drop()
            println("20")
        }
    }
}
fn run(flag: bool, early: bool, a: i64, b: i64) {
    let c = CustomCond { flag: flag, early: early, first: Ticket { n: a }, second: Ticket { n: b } }
}
fn main() {
    run(true, false, 1, 2)
    run(false, false, 3, 4)
    run(false, true, 5, 6)
}
""", [1, 10, 2, 4, 20, 3, 30, 6, 5])

    def test_partial_move_then_whole_and_field_overwrite(self):
        self.assert_drops("""
fn main() {
    let mut p = Pair { first: Ticket { n: 1 }, second: Ticket { n: 2 } }
    let x = move p.first
    x.drop()
    p = Pair { first: Ticket { n: 3 }, second: Ticket { n: 4 } }
    let y = move p.second
    y.drop()
    p.second = Ticket { n: 5 }
}
""", [1, 2, 4, 5, 3])
