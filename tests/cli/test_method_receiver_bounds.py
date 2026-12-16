"""Check the selected impl at the call before specializing private helpers."""
import pytest


PAYLOAD = """@unique
struct Payload { tag: i64 }
impl Drop for Payload { fn drop(move self) {} }
struct Store[T] { value: T }
"""
GENERAL = """impl[T: Send] Store[T] {
    fn available(self) -> bool { return true }
    fn read(self, reader: fn(T) -> T) -> T { return reader(self.value) }
}
"""
COPY = """impl[T: Copy + Send] Store[T] {
    fn snapshot(self) -> T { return self.read(|n: T| -> T { return n }) }
}
"""


@pytest.mark.parametrize("impls", [GENERAL + COPY, COPY + GENERAL])
def test_stronger_impl_reports_copy_at_call_in_either_order(kova, impls):
    program = PAYLOAD + impls + """fn main() -> i64 {
    let store = Store[Payload] { value: Payload { tag: 42 } }
    assert(store.available())
    let stolen = store.snapshot()
    return 0
}
"""
    errors = kova.diagnostics(kova.source("borrow.kova", program))
    assert [d["code"] for d in errors] == ["E0210"], errors
    diagnostic = errors[0]
    assert "Copy" in diagnostic["message"] and "Payload" in diagnostic["message"]
    line = program.splitlines()[diagnostic["line"] - 1]
    assert line[diagnostic["col"] - 1:].startswith("snapshot("), diagnostic


def test_weaker_impl_stays_available_on_unique_payload(kova):
    program = PAYLOAD + GENERAL + COPY + """fn main() -> i64 {
    let numbers = Store[i64] { value: 42 }
    let owned = Store[Payload] { value: Payload { tag: 1 } }
    assert(owned.available())
    return numbers.snapshot()
}
"""
    kova.run("run", kova.source("owned.kova", program), "--verify-llvm", "--sanitize=mem", status=42)
