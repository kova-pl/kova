from assoc_support import AssocCase
from test_assoc_resolution import HEADER


class Ownership(AssocCase):
    def test_single_consumption(self):
        self.check("""import std.collections.{Vec}
import std.fs.{File}
fn once[T](move x: T) -> T { return move x }
fn use_file(move file: File) -> File { return once(move file) }
fn main() {
    let n: i64 = 1
    assert_eq(once(n), 1)
    let v = Vec[i64].new()
    let w = once(move v)
    assert_eq(w.len(), 0)
}
""")

    def test_public_copy_bound(self):
        source = """fn twice[T](x: T) -> (T, T) { return (x, x) }
fn main() { let pair = twice[i64](1) }
"""
        self.check(source, 'E0208')
        self.check(source.replace('twice[T]', 'twice[T: Copy]'))

    def test_position_does_not_reselect(self):
        self.check(HEADER + """
fn choose[T, J: Job[Output = T]](job: J, flag: bool) -> bool { return true }
fn main() { assert(choose(true, Wrap[i64] { value: 2 })) }
""", 'E0210')

    def test_scoped_callback_cannot_escape(self):
        self.check(HEADER + """
fn store[T, J: Job[Output = T]](job: J, cb: fn(T) -> bool) -> bool { return true }
fn bad(cb: scoped fn(i64) -> bool) -> bool {
    return store(Wrap[i64] { value: 1 }, cb)
}
fn main() {}
""", 'E0933')

    def test_send_callback(self):
        self.check(HEADER + """
@thread_bound
struct Local { value: i64 }
fn submit[T, J: Job[Output = T]](job: J, cb: send fn(T) -> bool) -> bool { return true }
fn main() {
    let local = Local { value: 1 }
    assert(submit(Wrap[i64] { value: 1 }, |x| { return local.value == x }))
}
""", 'E0729')
