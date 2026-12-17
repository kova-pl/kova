"""Worker callbacks must keep their contracts outside the SDK and across .bmeta."""


import pytest

from test_diag_agent_format import strict_json


PROVIDER = """package callback_api
@io
pub fn apply(n: i64, transform: @no_suspend fn(i64) -> i64) -> i64 {
    return transform(n)
}
"""

CONSUMER = """import callback_api.{apply}
@thread_bound
struct Owner { value: i64 }
@io
fn main() -> i64 {
    let owner = Owner { value: 3 }
    return apply(39, |n| { return n + owner.value })
}
"""


@pytest.mark.parametrize(("annotation", "capability"), [
    ("callback_sync", "Sync"),
    ("callback_send", "Send"),
])
def test_worker_contract_survives_metadata_and_invalidates_cache(kova, annotation, capability):
    (kova.directory / "producer").mkdir()
    library = kova.source("producer/callback_api.kova", PROVIDER)
    metadata = kova.directory / "callback_api.bmeta"
    plain = kova.run("check", library, "--emit-bmeta").stdout
    metadata.write_bytes(plain)
    consumer = kova.source("main.kova", CONSUMER)
    kova.run("check", consumer)

    provider = PROVIDER.replace("@io", f"@{annotation}(transform)\n@scoped(transform)\n@io")
    kova.source(library, provider)
    raw = kova.run("check", library, "--emit-bmeta").stdout
    summary = strict_json(raw)["summary"]
    assert "callback_contracts_v1" in summary["required_extensions"]
    [signature] = summary["fns"]
    assert signature["param_names"] == ["n", "transform"]
    attrs = {item["name"]: item["args"] for item in signature["annotations"]}
    assert attrs[annotation] == attrs["scoped"] == ["transform"]
    for layer in ("l1_public_contract", "l3_entry_abi"):
        assert summary["bmeta_layers"][layer] != strict_json(plain)["summary"]["bmeta_layers"][layer]

    kova.run("build", library, "--emit-obj", "-o", "api.o")
    (kova.directory / library).unlink()
    metadata.write_bytes(raw)
    error = kova.run("check", consumer, status=1).stderr.decode()
    assert "E0905" in error and capability in error, error
    kova.source(consumer, CONSUMER.replace("@thread_bound\n", ""))
    kova.run("run", consumer, "--link-lib=api.o", status=42)

    # A missing parameter name must not silently drop an imported obligation.
    metadata.write_bytes(raw.replace(b'"param_names":["n","transform"]', b'"param_names":["n"]'))
    assert "E0891" in {item["code"] for item in kova.diagnostics(consumer)}


def test_scoped_forwarding_tracks_imported_contract_removal(kova):
    (kova.directory / "producer").mkdir()
    library = kova.source("producer/callback_api.kova", PROVIDER)
    plain = kova.run("check", library, "--emit-bmeta").stdout
    kova.source(library, PROVIDER.replace("@io", "@scoped(transform)\n@io"))
    scoped = kova.run("check", library, "--emit-bmeta").stdout
    (kova.directory / library).unlink()
    consumer = kova.source("main.kova", """import callback_api.{apply}
@scoped(transform)
@io
fn relay(transform: @no_suspend fn(i64) -> i64) -> i64 {
    return apply(39, transform)
}
@io
fn main() -> i64 {
    let offset = 3
    return relay(|n| { return n + offset })
}
""")
    metadata = kova.directory / "callback_api.bmeta"
    metadata.write_bytes(scoped)
    kova.run("check", consumer)
    # Same consumer and path, but the callee no longer promises non-escape.
    metadata.write_bytes(plain)
    assert "E0943" in {item["code"] for item in kova.diagnostics(consumer)}
    metadata.write_bytes(scoped)
    kova.run("check", consumer)


def test_multiple_imported_callbacks_are_selected_by_name_not_position(kova):
    (kova.directory / "producer").mkdir()
    library = kova.source("producer/callback_api.kova", """package callback_api
@callback_send(left, right)
@io
pub fn par(left: fn() -> i64, local: fn() -> i64, right: fn() -> i64) -> i64 {
    return left() + local() + right()
}
""")
    raw = kova.run("check", library, "--emit-bmeta").stdout
    (kova.directory / library).unlink()
    (kova.directory / "callback_api.bmeta").write_bytes(raw)
    for slot in range(3):
        args = ["|| { return 1 }"] * 3
        args[slot] = "|| { return owner.value }"
        source = kova.source("main.kova", """import callback_api.{par}
@thread_bound
struct Owner { value: i64 }
@io
fn main() -> i64 {
    let owner = Owner { value: 40 }
    return par(ARGS)
}
""".replace("ARGS", ", ".join(args)))
        if slot == 1:
            kova.run("check", source)
        else:
            errors = kova.diagnostics(source)
            assert any(e["code"] == "E0905" and "Send" in e["message"] for e in errors), errors
