from assoc_support import AssocCase, FIXTURES

HEADER = """trait Job { type Output }
struct Wrap[A] { value: A }
impl[A] Job for Wrap[A] { type Output = A }
fn accept[T, J: Job[Output = T]](job: J) -> bool { return true }
"""
CALL = 'fn main() { assert(accept(Wrap[i64] { value: 3 })) }\n'


class Resolution(AssocCase):
    def test_nested(self):
        self.invoke('run', 'nested.kova')

    def test_underconstrained_and_repair(self):
        source = (FIXTURES / 'underconstrained.kova').read_text(encoding="utf-8")
        output = self.check(source, 'E0202')
        self.assertIn('explicit type arguments for `Unused`', output)
        self.check(source.replace('marker()', 'marker[i64]()'))

    def test_generic_head_and_forwarding(self):
        self.check(HEADER + CALL)
        self.check(HEADER + """
fn forward[A, B: Job[Output = A]](b: B) -> bool { return accept(b) }
fn main() { assert(forward(Wrap[i64] { value: 1 })) }
""")
        self.check(HEADER + """
fn forward[B: Job](b: B) -> bool { return accept(b) }
fn main() {}
""", 'E0913')

    def test_conflict_and_missing(self):
        source = HEADER + CALL.replace('accept(', 'accept[bool, Wrap[i64]](')
        output = self.check(source, 'E0202')
        self.assertIn('Output = bool', output)
        self.assertIn('Output = i64', output)
        self.check(HEADER + CALL.replace('Wrap[i64] { value: 3 }', 'true'), 'E0210')
        self.check(HEADER.replace('Output = T', 'Unknown = T') + CALL, 'E0883')
        self.check(HEADER.replace('Output = T', 'Output = T, Output = T') + CALL, 'E0883')

    def test_conditional_impl_requires_the_equality(self):
        source = HEADER + """
trait Ready { fn ready(self) -> bool }
struct Box[J] { inner: J }
impl[J: Job[Output = i64]] Ready for Box[J] {
    fn ready(self) -> bool { return true }
}
fn needs_ready[B: Ready](box: B) -> bool { return true }
fn main() {
    let wrap = Wrap[i64] { value: 1 }
    assert(needs_ready(Box[Wrap[i64]] { inner: wrap }))
}
"""
        self.check(source)
        self.check(source.replace('Wrap[i64]', 'Wrap[bool]').replace('value: 1', 'value: true'), 'E0210')

    def test_repeated_parameter(self):
        self.check(HEADER + """
struct Pair[A, B] { a: A, b: B }
impl[A] Job for Pair[A, A] { type Output = A }
fn main() { assert(accept(Pair[i64, bool] { a: 1, b: true })) }
""", 'E0210')

    def test_coherence(self):
        self.check(HEADER + 'impl Job for Wrap[i64] { type Output = i64 }\n' + CALL, 'E0721')
        self.check('trait Parent { fn id(self) -> i64 }\n' +
                   HEADER.replace('trait Job', 'trait Job: Parent') + CALL, 'E0723')

    def test_method(self):
        self.check(HEADER + """
struct Sink { tag: bool }
impl Sink {
    fn apply[T, J: Job[Output = T]](self, job: J, cb: fn(T) -> bool) -> bool { return true }
}
fn main() {
    let sink = Sink { tag: true }
    assert(sink.apply(Wrap[i64] { value: 1 }, |x| { return x > 0 }))
}
""")

    def test_nested_positional_condition(self):
        source = HEADER + """
trait Tag[A] { fn tag(self) -> bool }
struct Key { n: i64 }
impl Tag[i64] for Key { fn tag(self) -> bool { return true } }
trait Ready { fn ready(self) -> bool }
struct Box[X] { inner: X }
impl[X: Tag[i64]] Ready for Box[X] { fn ready(self) -> bool { return true } }
struct Task[B] { box: B }
impl[B: Ready] Job for Task[B] { type Output = i64 }
fn main() {
    let box = Box[Key] { inner: Key { n: 1 } }
    assert(accept(Task[Box[Key]] { box: box }))
}
"""
        self.check(source)
        self.check(source.replace('impl Tag[i64]', 'impl Tag[bool]'), 'E0210')

    def test_clone_requires_matching_output(self):
        source = HEADER + """
struct Holder[T] { label: String, val: Option[T] }
impl[T: Job[Output = i64]] Clone for Holder[T] {
    fn clone(self) -> Holder[T] { return Holder[T] { label: "", val: None } }
}
struct Task[C] { item: C }
impl[C: Clone] Job for Task[C] { type Output = i64 }
fn main() {
    let h = Holder[Wrap[i64]] { label: "", val: None }
    assert(accept(Task[Holder[Wrap[i64]]] { item: h }))
}
"""
        self.check(source)
        self.check(source.replace('Wrap[i64]', 'Wrap[bool]'), 'E0210')

    def test_recursion_distinguishes_trait_arguments(self):
        source = """
trait Convert[A] { type Output }
struct Key { n: i64 }
impl Convert[i64] for Key { type Output = i64 }
impl[T: Convert[i64]] Convert[bool] for T { type Output = bool }
fn accepts[K: Convert[bool, Output = bool]](key: K) -> bool { return true }
fn main() { assert(accepts(Key { n: 1 })) }
"""
        self.check(source)
        self.check(source.replace('T: Convert[i64]', 'T: Convert[bool]'), 'E0210')

    def test_defer_nested_argument_until_later_input(self):
        source = """
trait Lookup[A] { type Output }
struct Box[X] { value: X }
struct Key { n: i64 }
impl[X] Lookup[Box[X]] for Key { type Output = X }
fn lookup[T, U, K: Lookup[Box[T], Output = U]](key: K, value: T) -> bool { return true }
fn main() { assert(lookup(Key { n: 1 }, true)) }
"""
        self.check(source)
        self.check(source.replace('assert(lookup(', 'assert(lookup[bool, i64, Key]('), 'E0202')
