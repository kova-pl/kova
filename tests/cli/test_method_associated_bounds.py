"""Associated equality in a method may refer to an enclosing impl type."""
import pytest


HEADER = """trait Job {
    type Output
    fn run(self) -> Self.Output
}
struct Number { value: i64 }
impl Job for Number {
    type Output = i64
    fn run(self) -> i64 { return self.value }
}
struct Flag { value: bool }
impl Job for Flag {
    type Output = bool
    fn run(self) -> bool { return self.value }
}
struct Store[A, B] { tag: A, initial: B }
impl[A, B: Copy + Send] Store[A, B] {
    fn accepts[J: Job[Output = B] + Send](self, job: J) -> bool { return true }
    fn load[J: Job[Output = B] + Send](self, job: J) -> B { return job.run() }
}
"""


def test_result_bound_is_lexical_and_per_specialization(kova):
    path = kova.source("main.kova", HEADER + """fn main() -> i64 {
    let numbers = Store[bool, i64] { tag: true, initial: 0 }
    let flags = Store[i64, bool] { tag: 7, initial: false }
    let job = Number { value: 42 }
    assert(numbers.accepts(job))
    assert(flags.accepts(Flag { value: true }))
    assert(flags.load(Flag { value: true }))
    return numbers.load(job)
}
""")
    kova.run("run", path, "--verify-llvm", "--sanitize=mem", status=42)


def test_require_output_even_if_unused_by_method_body(kova):
    program = HEADER + """fn main() -> i64 {
    let numbers = Store[bool, i64] { tag: true, initial: 0 }
    let flags = Store[i64, bool] { tag: 0, initial: true }
    assert(numbers.accepts(Number { value: 1 }))
    assert(flags.accepts(Number { value: 2 }))
    return 0
}
"""
    errors = kova.diagnostics(kova.source("bad.kova", program))
    assert [e["code"] for e in errors] == ["E0210"], errors
    assert "Job[Output = bool]" in errors[0]["message"]
    assert "flags.accepts" in program.splitlines()[errors[0]["line"] - 1]


@pytest.mark.parametrize("binding", ["Missing", "B, Output = B", "Option[B]"])
def test_undeclared_duplicate_or_unsupported_pattern_is_not_a_wildcard(kova, binding):
    path = kova.source("bad.kova", HEADER.replace("Output = B", "Output = " + binding))
    assert "E0883" in {e["code"] for e in kova.diagnostics(path)}


def test_mismatch_is_reported_before_instantiating_the_method(kova):
    program = HEADER + """fn main() -> i64 {
    let numbers = Store[bool, i64] { tag: true, initial: 0 }
    let _ = numbers.load(Flag { value: false })
    return 0
}
"""
    errors = kova.diagnostics(kova.source("bad.kova", program))
    assert [e["code"] for e in errors] == ["E0210"], errors
    assert "Job[Output = i64]" in errors[0]["message"]
    assert "numbers.load" in program.splitlines()[errors[0]["line"] - 1]


def test_matching_output_does_not_discharge_send(kova):
    program = HEADER + """@thread_bound
struct Local { value: i64 }
impl Job for Local {
    type Output = i64
    fn run(self) -> i64 { return self.value }
}
fn main() -> i64 {
    let numbers = Store[bool, i64] { tag: false, initial: 42 }
    let _ = numbers.load(Local { value: 42 })
    return 0
}
"""
    errors = kova.diagnostics(kova.source("local.kova", program))
    assert [e["code"] for e in errors] == ["E0210"], errors
    assert "Send" in errors[0]["message"]
    assert "numbers.load" in program.splitlines()[errors[0]["line"] - 1]
