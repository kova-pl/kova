"""Additional M3 definition-body probes, using the unchanged M0d oracle."""

from cases import Case, CONDITIONAL
from run import CASES, main


def pair(name, declarations, body, owner="T", argument="x", ty="T", constraint="Copy"):
    prefix = declarations + """
fn demand[U: """ + constraint + """](move value: U) -> U { return move value }
"""
    for valid in (False, True):
        parameter = owner + (": " + constraint if valid else "")
        source = prefix + f"fn unused[{parameter}]({argument}: {ty}) {{ {body} }}\n"
        source += "fn main() -> i64 { return 42 }\n"
        yield Case(name + ("_proved" if valid else "_missing"), source,
                   None if valid else ("demand", "E0913.*requires bound.*" + constraint))


def cases():
    yield from pair("grouped", "", "let y = demand((move x))")
    yield from pair("nested_record", """
struct Inner[A, B] { skip: A, item: B }
struct Outer[Value] { entry: Inner[i64, Value] }
""", "let y = demand(x.entry.item)", ty="Outer[T]")
    yield from pair("nested_call", "fn identity[A](move x: A) -> A { return move x }",
                    "let y = demand(identity[T](move x))", constraint="Send")
    yield from pair("alias", "", "let temp = move x; let y = demand(move temp)", constraint="Sync")
    yield from pair("explicit", "", "let y = demand[T](move x)", constraint="Clone")
    yield from pair("shadow", "", "let x = move x; let y = demand(move x)")
    yield from pair("branch", "", "let y = demand(if true { move x } else { move x })")
    yield Case("branch_conflict", """
fn demand[T: Copy](value: T) -> T { return value }
fn unused[A: Copy, B](left: A, right: B) { let v = demand[A](if true { left } else { right }) }
fn main() -> i64 { return 42 }
""", ("demand[A]", "E0913.*bound"))
    for name, expr in (("substitution", "identity[B](x)"), ("repeated", "pick(y, x)")):
        yield Case("nested_conflict_" + name, """
fn demand[T: Copy](value: T) -> T { return value }
fn identity[T](value: T) -> T { return value }
fn pick[T](a: T, b: T) -> T { return a }
fn unused[A, B: Copy](x: A, y: B) { let out = demand(""" + expr + """) }
fn main() -> i64 { return 42 }
""", ("let out = demand", "E0913.*Copy"))
    yield Case("compound_operands", """
fn demand[T: Copy](value: T) -> T { return value }
fn unused[T: Copy](value: T) {
    let a = demand(1 + 2 * 3 == 7 && !false)
    let b = demand((value, 1 + 2))
    let c = demand((-2) as i64)
}
fn main() -> i64 { return 42 }
""")
    yield from pair("tuple_field", "", "let y = demand((x, 0))")
    for mode, requirement, proved in (("mut", "Send + Sync", False), ("frozen", "Send", False),
                                      ("frozen", "Sync", True)):
        yield Case("ref_" + mode + "_" + requirement.split()[0], """
fn demand[T: Send](move value: T) -> T { return move value }
fn unused[U: """ + requirement + """](move x: ref """ + mode + """ U) { let y = demand(move x) }
fn main() -> i64 { return 42 }
""", None if proved else ("demand(move x)", "E0913.*requires bound.*Send"))
    yield Case("unbound_method", """
fn unused[A](x: A) -> i64 { return x.read() }
fn main() -> i64 { return 42 }
""", ("return x.read()", "E0913.*read"))
    yield Case("unbound_clone", """
fn unused[A](x: A) -> A { return x.clone() }
fn main() -> i64 { return 42 }
""", ("return x.clone()", "E0913.*Clone"))
    for proof in ("Copy", "Clone"):
        yield Case("clone_" + proof, """
fn unused[A: """ + proof + """](x: A) -> A { return x.clone() }
fn main() -> i64 { return 42 }
""")
    for valid in (False, True):
        bound = ": Read" if valid else ""
        yield Case("conditional_receiver_" + ("proved" if valid else "missing"), CONDITIONAL + """
struct Container[T] { inner: Wrapper[T] }
fn unused[T""" + bound + """](x: Container[T]) -> i64 { return x.inner.read() }
fn main() -> i64 { return 42 }
""", None if valid else ("x.inner.read()", "E0913.*Read"))
    for valid in (False, True):
        bound = ": Read" if valid else ""
        yield Case("projection_" + ("proved" if valid else "missing"), """
trait Read { fn read(self) -> i64 }
trait Source {
    type Item""" + bound + """
    fn item(self) -> Self.Item
}
fn demand[T: Read](value: T) -> i64 { return value.read() }
fn unused[S: Source](x: S) -> i64 { return demand(x.item()) }
fn main() -> i64 { return 42 }
""", None if valid else ("return demand", "E0913.*Read"))
    for item in ("i64", "String"):
        yield Case("bound_projection_" + item, """
trait Source {
    type Item
    fn item(self) -> Self.Item
}
fn demand[T: Copy](value: T) -> T { return value }
fn unused[S: Source[Item = """ + item + """]](x: S) { let y = demand(x.item()) }
fn main() -> i64 { return 42 }
""", None if item == "i64" else ("demand(x.item())", "E0913.*Copy"))
    yield Case("projection_identity", """
trait Source {
    type Item: Copy
    fn item(self) -> Self.Item
}
fn both[T: Copy](left: T, right: T) -> T { return left }
fn unused[S: Source, U: Source](x: S, y: U) { let value = both(x.item(), y.item()) }
fn main() -> i64 { return 42 }
""", ("both(x.item()", "E0202.*conflicting"))
    yield Case("explicit_mismatch", """
fn demand[T: Copy](value: T) -> T { return value }
fn unused[T, U: Copy](x: T) -> U { return demand[U](x) }
fn main() -> i64 { return 42 }
""", ("return demand", "E0202.*conflicting"))
    length = """
comptime fn sum_first[const N: usize](values: [N]i64) -> i64 {
    let n: i64 = values.len()
    return n + values[0]
}
"""
    yield Case("explicit_array_length", length + """
const ANSWER = comptime sum_first[2]([40, 0])
fn main() -> i64 { return ANSWER }
""")
    yield Case("invalid_array_length", length + """
const ANSWER = comptime sum_first[3]([40, 0])
fn main() -> i64 { return ANSWER }
""", ("sum_first[3]", "E0811.*wrong number of elements"))
    yield Case("generic_native", """
struct Inner[T] { value: T }
struct Outer[T] { item: Inner[T] }
fn demand[T: Copy](value: T) -> T { return value }
fn relay[T: Copy](x: Outer[T]) -> T { return demand(x.item.value) }
fn main() -> i64 {
    return relay(Outer[i64] { item: Inner[i64] { value: 42 } })
}
""")


if __name__ == "__main__":
    CASES[:] = list(cases())
    main()
