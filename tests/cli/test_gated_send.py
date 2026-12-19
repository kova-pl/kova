"""Send for the SDK's joined, gated handles is narrower than Sync."""

import pytest


DECL = """import std.sync.{Once, SingleFlight}
import std.collections.{Vec}
@thread_bound
struct Ui { value: i64 }
struct Pair[T] { seq: i64, value: T }
"""


@pytest.mark.parametrize("ty, bound", [
    ("Once", "Sync"),
    ("SingleFlight[i64]", "Sync"),
    ("SingleFlight[Pair[Ui]]", "Send"),
    ("SingleFlight[Pair[[]i64]]", "Send"),
    ("SingleFlight[Pair[Vec[i64]]]", "Send"),
    ("SingleFlight[Pair[String]]", "Send"),
])
def test_gated_handles_do_not_hide_unsafe_payloads(kova, ty, bound):
    source = kova.source("bounds.kova", DECL + f"""
fn require[T: {bound}]() -> i64 {{ return 42 }}
fn main() -> i64 {{ return require[{ty}]() }}
""")
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == "E0210" and bound in d["message"] for d in diagnostics), diagnostics


def test_gated_handles_are_usable_from_a_public_package(kova):
    source = kova.source("public.kova", """import std.sync.{Once, SingleFlight}
import std.task.{TaskMgr}
import std.time.{Deadline}

struct Pair[T] { seq: i64, value: T }
fn main() {
    let mgr = TaskMgr.isolated(2, 4)
    defer mgr.destroy()
    let once = Once.new()
    defer once.destroy()
    let flight = SingleFlight[Pair[i64]].new()
    defer flight.destroy()
    assert(mgr.spawn(move || {
        assert(once.call_once(|| {}))
        let result = flight.do_call("job", || { return Pair[i64] { seq: 1, value: 42 } })
        assert_eq(result.value.value, 42)
    }).is_ok())
    assert(mgr.join(Deadline.none()))
    assert(once.is_done())
    assert_eq(flight.in_flight_count(), 0)
}
""")
    kova.run("run", source, "--sanitize=mem", "--verify-llvm")


@pytest.mark.parametrize("ty", ["Once", "SingleFlight[i64]"])
def test_package_spelling_does_not_grant_send(kova, ty):
    source = kova.source("lookalike.kova", f"""package std.sync
pub struct Once {{ address: i64 }}
pub struct SingleFlight[T] {{ address: i64 }}
fn require[T: Send]() -> i64 {{ return 42 }}
fn main() -> i64 {{ return require[{ty}]() }}
""")
    errors = kova.diagnostics(source)
    assert any(e["code"] == "E0210" and "Send" in e["message"] for e in errors), errors


def test_unprotected_flight_storage_revokes_send(kova, tmp_path):
    import json
    import os
    import subprocess

    from bundled_sdk import stage_sdk

    compiler, std, env = stage_sdk(kova.executable, tmp_path)
    source = kova.source("proof.kova", """import std.sync.{SingleFlight}
fn require[T: Send]() -> i64 { return 42 }
fn main() -> i64 { return require[SingleFlight[i64]]() }
""")
    config = dict(os.environ, **env, KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0")

    def check():
        result = subprocess.run([compiler, "check", "--format=json", source], cwd=tmp_path,
                                env=config, text=True, capture_output=True, timeout=90)
        return result.returncode, json.loads(result.stdout)["targets"][0]["diagnostics"]

    assert check() == (0, [])
    module = std / "sync" / "watch_flight.kova"
    text = module.read_text(encoding="utf-8")
    changed = text.replace("    entries: LockSlot", "    pub entries: LockSlot", 1)
    assert changed != text
    module.write_text(changed, encoding="utf-8")
    status, errors = check()
    assert status == 1
    assert any(e["code"] == "E0210" and "Send" in e["message"] for e in errors), errors
