"""Cross-package dispatch must use the bound of the projected field."""

PROVIDER = """package provider
pub trait Source { fn load(self) -> i64 }
trait Task { fn run(self) -> i64 }
struct Job[F] { source: F }

impl[J: Source] Task for Job[J] {
    fn run(self) -> i64 { return self.source.load() }
}

pub fn start[T: Source](source: T) -> i64 {
    let job = Job[T] { source: source }
    return job.run()
}
"""
CONSUMER = """import provider.{Source, start}
struct Hidden { value: i64 }
impl Source for Hidden { fn load(self) -> i64 { return self.value } }
impl Hidden { fn secret(self) -> i64 { return 0 } }
fn main() -> i64 { return start(Hidden { value: 42 }) }
"""


def test_projected_bound_invokes_private_impl(kova):
    kova.source("provider.kova", PROVIDER)
    source = kova.source("main.kova", CONSUMER)
    kova.run("check", source)
    kova.run("run", source, "--verify-llvm", status=42)


def test_bound_does_not_grant_other_methods(kova):
    kova.source("provider.kova", PROVIDER.replace("source.load()", "source.secret()"))
    errors = kova.diagnostics(kova.source("main.kova", CONSUMER))
    assert any(e["code"] == "E0913" and "secret" in e["message"] for e in errors), errors


def test_unconstrained_field_does_not_borrow_sibling_bound(kova):
    # Both parameters become Hidden. The right-hand field is unconstrained.
    provider = (PROVIDER.replace("Job[F] { source: F }", "Job[F, G] { source: F, other: G }")
                .replace("impl[J: Source] Task for Job[J]", "impl[J: Source, K] Task for Job[J, K]")
                .replace("self.source", "self.other")
                .replace("Job[T] { source: source }", "Job[T, T] { source: source, other: source }"))
    kova.source("provider.kova", provider)
    errors = kova.diagnostics(kova.source("main.kova", CONSUMER))
    assert any(e["code"] == "E0211" and "load" in e["message"] for e in errors), errors


def test_projected_bound_wins_over_private_inherent_method(kova):
    kova.source("provider.kova", PROVIDER)
    consumer = CONSUMER.replace("fn secret(self)", "fn load(self)")
    source = kova.source("main.kova", consumer)
    kova.run("run", source, "--verify-llvm", status=42)


def test_nested_field_retains_parameter_identity(kova):
    provider = (PROVIDER.replace("struct Job[F] { source: F }",
                                 "struct Boxed[V] { value: V }\nstruct Job[F] { source: Boxed[F] }")
                .replace("self.source.load()", "self.source.value.load()")
                .replace("source: source", "source: Boxed[T] { value: source }"))
    kova.source("provider.kova", provider)
    source = kova.source("main.kova", CONSUMER)
    kova.run("run", source, "--verify-llvm", status=42)
