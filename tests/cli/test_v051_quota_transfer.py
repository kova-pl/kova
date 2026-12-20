"""Quota token movement is distinct from sharing, cloning and node copying."""

import json
import os
import subprocess

import pytest

from bundled_sdk import stage_sdk


IMPORTS = """import std.sync.byte_channel.{ByteBoundedChannel, ByteReservation}
import std.sync.permit_pool.{PermitPool, PermitLease}
"""


def evidence(kova, ty, bound, declarations="", imports=IMPORTS):
    return kova.source("quota.kova", f"""{imports}
{declarations}
fn require[T: {bound}]() -> i64 {{ return 42 }}
fn main() -> i64 {{ return require[{ty}]() }}
""")


@pytest.mark.parametrize("ty", ["PermitPool", "PermitLease", "ByteReservation",
                                "ByteBoundedChannel[i64]", "ByteBoundedChannel[Option[i64]]"])
def test_authenticated_quota_send(kova, ty):
    kova.run("check", evidence(kova, ty, "Send"))


@pytest.mark.parametrize("ty", ["PermitPool", "PermitLease", "ByteReservation", "ByteBoundedChannel[i64]"])
@pytest.mark.parametrize("bound", ["Copy", "Clone", "Sync"])
def test_transfer_not_implicit_copy_or_share(kova, ty, bound):
    errors = kova.diagnostics(evidence(kova, ty, bound))
    assert any(d["code"] == "E0210" and bound in d["message"] for d in errors), errors


@pytest.mark.parametrize("payload,decl", [
    ("String", ""),
    ("[]i64", ""),
    ("Slice", "struct Slice { data: []i64 }"),
    ("*mut void", ""),
    ("PermitLease", ""),
    ("Local", "@thread_bound\nstruct Local { id: i64 }"),
])
def test_raw_queue_nodes_need_self_contained_sendable_copy(kova, payload, decl):
    errors = kova.diagnostics(evidence(kova, f"ByteBoundedChannel[{payload}]", "Send", decl))
    assert any(d["code"] == "E0210" and "Send" in d["message"] for d in errors), errors


def test_counterfeit_package(kova):
    errors = kova.diagnostics(evidence(kova, "PermitPool", "Send", """
pub struct PermitPool {
    pub pool_id: u32,
    total: i64,
    state: i64,
    incarnation: u64,
}
""", "package std.sync"))
    assert any(d["code"] == "E0210" and "Send" in d["message"] for d in errors), errors


def test_counted_lease_is_structural(kova):
    declaration = """@unique
struct Metered {
    lease: PermitLease,
    drops: ByteBoundedChannel[i64],
}
"""
    kova.run("check", evidence(kova, "Metered", "Send", declaration))
    local = declaration.replace("drops:", "local: *mut void, drops:")
    errors = kova.diagnostics(evidence(kova, "Metered", "Send", local))
    assert any(d["code"] == "E0210" and "Send" in d["message"] for d in errors), errors

def test_trusted_sdk_layout_change_revokes_send(kova, tmp_path):
    # Keep the authentic package and type name. Exposing the shared-state
    # address lets clients forge a pool, invalidating the audited contract.
    compiler, std, env = stage_sdk(kova.executable, tmp_path)
    source = evidence(kova, "PermitPool", "Send")
    config = dict(os.environ, **env, KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0")

    def check():
        result = subprocess.run([compiler, "check", "--format=json", source], cwd=tmp_path,
                                env=config, text=True, capture_output=True, timeout=90)
        return result.returncode, json.loads(result.stdout)["targets"][0]["diagnostics"]

    assert check() == (0, [])
    module = std / "sync" / "permit_pool.kova"
    text = module.read_text(encoding="utf-8")
    changed = text.replace("    state: i64,", "    pub state: i64,", 1)
    assert changed != text
    module.write_text(changed, encoding="utf-8")
    status, diagnostics = check()
    assert status == 1
    assert any(d["code"] == "E0210" and "Send" in d["message"] for d in diagnostics), diagnostics
