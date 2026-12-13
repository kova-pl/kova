"""Run with KOVA_BIN set to the Stage-1 compiler."""

import json
import os
from pathlib import Path

import pytest

from test_diag_agent_format import Compiler
from bundled_sdk import stage_sdk


@pytest.fixture
def kova(tmp_path):
    return Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)


@pytest.fixture
def sdk(kova, monkeypatch):
    binary, std, env = stage_sdk(kova.executable, kova.directory)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Compiler(binary, kova.directory), Compiler(binary, std)


@pytest.mark.parametrize("module", [
    "std.internal", "std.contracts", "std.recipes", "std.recipes.io_read_exact", "std.internal.task.{is_canceled}", "std.contracts.math",
    "std.sys", "std.sys.workspace", "core.obs", "core.atomic", "core.obs.task_context",
])
def test_reserved_import(kova, module):
    source = kova.source("consumer.kova", f"package std.task\nimport {module}\nfn main() -> i64 {{ return 0 }}\n")
    [diagnostic] = kova.diagnostics(source)
    assert diagnostic["code"] == "E0925"
    assert "cannot import internal module" in diagnostic["message"]


def test_bundled_experimental_and_stable_imports(kova):
    source = kova.source("consumer.kova", """import std.alloc.{AllocErr}
import std.bytes.bitpack.{BitpackReader}
fn main() -> i64 { return 0 }
""")
    result = kova.run("check", "--format=json", source)
    [warning] = json.loads(result.stdout)["targets"][0]["diagnostics"]
    assert warning["code"] == "W0113"
    assert "std.alloc" in warning["message"]


def test_std_dir_override_does_not_trust_entry(kova, monkeypatch):
    monkeypatch.setenv("KOVA_STD_DIR", str(kova.directory))
    (kova.directory / "internal").mkdir()
    kova.source("internal/rt.kova", "package std.internal.rt\n")
    source = kova.source("consumer.kova", """import std.internal.rt
fn main() -> i64 { return 0 }
""")
    [diagnostic] = kova.diagnostics(source)
    assert diagnostic["code"] == "E0925"
    assert "cannot import internal module `std.internal.rt`" in diagnostic["message"]


def test_public_cancellation_query(kova):
    source = kova.source("consumer.kova", """import std.task.{is_canceled}
fn main() -> i64 { return if is_canceled() { 1 } else { 0 } }
""")
    kova.run("check", source)
    kova.run("run", source)


@pytest.mark.parametrize("imports, atomic_call, context_call", [
    ("import rt.atomic\nimport rt.obs.task_context", "atomic.memory_order_code", "task_context.task_envelope_empty"),
    ("import rt.atomic.{MemoryOrder, memory_order_code}\nimport rt.obs.task_context.{TaskEnvelope64, task_envelope_empty}",
     "memory_order_code", "task_envelope_empty"),
    ("@qualified_imports\npackage consumer\nimport rt.atomic as atom\nimport rt.obs.task_context as ctx",
     "atom.memory_order_code", "ctx.task_envelope_empty"),
])
def test_runtime_compat_imports(kova, imports, atomic_call, context_call, request):
    if imports.startswith("@qualified_imports"):
        _, kova = request.getfixturevalue("sdk")
    source = kova.source("consumer.kova", f"""{imports}
fn main() -> i64 {{
    assert_eq({atomic_call}(.Acquire), 2)
    assert_eq({context_call}().task_id_gen, 0)
    return 0
}}
""")
    kova.run("run", source)


def test_indirect_runtime_import_keeps_core_symbols_internal(kova):
    kova.source("relay.kova", "package relay\nimport rt.atomic\n")
    source = kova.source("consumer.kova", """import relay
fn main() -> void { atomic_fence_acq_rel() }
""")
    [diagnostic] = kova.diagnostics(source)
    assert diagnostic["code"] == "E0925"
    assert "cannot access internal symbol `core.atomic.atomic_fence_acq_rel`" in diagnostic["message"]


def test_bundled_x_modules_can_use_internal_symbols(kova):
    source = kova.source("consumer.kova", """import x.toml
import x.yaml
fn main() -> i64 { return 0 }
""")
    kova.run("check", source)


def test_project_local_x_cannot_import_internal_module(kova):
    (kova.directory / "x").mkdir()
    kova.source("x/evil.kova", "package x.evil\nimport std.internal.rt\n")
    source = kova.source("consumer.kova", "import x.evil\nfn main() -> i64 { return 0 }\n")
    [diagnostic] = kova.diagnostics(source)
    assert diagnostic["code"] == "E0925"
    assert "cannot import internal module `std.internal.rt`" in diagnostic["message"]


def test_transitively_loaded_internal_symbol(kova):
    source = kova.source("consumer.kova", """import std.task
fn main() -> i64 { return if is_cancelled() { 1 } else { 0 } }
""")
    [diagnostic] = kova.diagnostics(source)
    assert diagnostic["code"] == "E0925"
    assert "cannot access internal symbol `std.internal.task.is_cancelled`" in diagnostic["message"]


@pytest.mark.parametrize("source_text", [
    "import std.library.{hidden}\nfn main() -> i64 { return 0 }",
    "import std.library as lib\nfn main() -> i64 { return lib.hidden() }",
    "import std.library.{hidden_generic}\nfn main() -> i64 { return 0 }",
    "import std.library.{HiddenType}\nfn main() -> i64 { return 0 }",
    "import std.library\nfn main() -> i64 { return Visible.hidden_method() }",
])
def test_annotated_symbols(sdk, source_text):
    kova, bundled = sdk
    bundled.source("library.kova", """package std.library
@internal
pub fn hidden() -> i64 { return 1 }
@internal
pub fn hidden_generic[T](x: T) -> T { return x }
@internal
pub type HiddenType = i64

pub struct Visible {}
impl Visible {
    @internal
    pub fn hidden_method() -> i64 { return 1 }
}
""")
    source = kova.source("consumer.kova", source_text + "\n")
    assert {diagnostic["code"] for diagnostic in kova.diagnostics(source)} == {"E0925"}


def test_metadata_preserves_internal_visibility(sdk):
    kova, bundled = sdk
    library = bundled.source("library.kova", """package std.library
@internal
pub fn hidden() -> i64 { return 1 }
""")
    metadata = bundled.run("check", "--emit-bmeta", library).stdout
    (bundled.directory / library).unlink()
    (bundled.directory / "library.bmeta").write_bytes(metadata)
    source = kova.source("consumer.kova", "import std.library.{hidden}\nfn main() -> i64 { return 0 }\n")
    assert {diagnostic["code"] for diagnostic in kova.diagnostics(source)} == {"E0925"}


@pytest.mark.parametrize("body", [
    "return Revealer {}.reveal()",
    "let erased: dyn SecretApi = Revealer {}\n    return erased.reveal()",
])
def test_internal_trait_method_through_dispatch(sdk, body):
    kova, bundled = sdk
    bundled.source("library.kova", """package std.library
pub trait SecretApi {
    @internal
    pub fn reveal(self) -> i64
}

pub struct Revealer {}
impl SecretApi for Revealer {
    pub fn reveal(self) -> i64 { return 42 }
}
""")
    source = kova.source("consumer.kova", f"""import std.library.{{Revealer, SecretApi}}
fn main() -> i64 {{
    {body}
}}
""")
    assert {diagnostic["code"] for diagnostic in kova.diagnostics(source)} == {"E0925"}


def test_internal_trait_method_on_generic_impl(sdk):
    kova, bundled = sdk
    bundled.source("library.kova", """package std.library
pub trait SecretApi {
    @internal
    pub fn reveal(self) -> i64
}

pub struct Wrapper[T] { pub value: T }
impl[T] SecretApi for Wrapper[T] {
    pub fn reveal(self) -> i64 { return 42 }
}
""")
    source = kova.source("consumer.kova", """import std.library.{Wrapper, SecretApi}
fn main() -> i64 {
    let wrapped = Wrapper[i64] { value: 7 }
    return wrapped.reveal()
}
""")
    [diagnostic] = kova.diagnostics(source)
    assert diagnostic["code"] == "E0925"
    assert "cannot access internal symbol `std.library.reveal`" in diagnostic["message"]
