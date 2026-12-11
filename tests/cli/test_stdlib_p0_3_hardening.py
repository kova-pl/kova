"""Check ownership diagnostics with KOVA_BIN set to a staged Stage-1 compiler."""

import os
from pathlib import Path

from test_diag_agent_format import Compiler


def test_external_buffer_capsule_cannot_be_copied(tmp_path):
    kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    source = kova.source("consumer.keel", """import std.bytes.verified_frame.{ExternalBufferCapsule}

fn main() -> i64 {
    let capsule = ExternalBufferCapsule.import_immutable(1, 64, false) catch { return 1 }
    let duplicate = capsule
    let first = capsule.release_once() catch { return 2 }
    let second = duplicate.release_once() catch { return 3 }
    return if first && second { 0 } else { 4 }
}
""")
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == "E0713" and "implicit copy" in d["message"] for d in diagnostics)


def test_page_lease_cannot_be_copied(tmp_path):
    kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    source = kova.source("consumer.keel", """import std.bytes.shared_bridge.{PageLease}

fn main() -> i64 {
    let lease = PageLease.map_readonly_checked(1, 4096, 4096, false) catch { return 1 }
    let ended = lease.mark_external_access_ended()
    let duplicate = ended
    let (move first, first_result) = ended.finalize_unmap_once()
    first.destroy()
    let (move second, second_result) = duplicate.finalize_unmap_once()
    second.destroy()
    let unmapped_first = first_result catch { return 2 }
    let unmapped_second = second_result catch { return 3 }
    return if unmapped_first && unmapped_second { 0 } else { 4 }
}
""")
    diagnostics = kova.diagnostics(source)
    assert any(d["code"] == "E0713" and "implicit copy" in d["message"] for d in diagnostics)


def test_optimized_front_removals(tmp_path):
    kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), tmp_path)
    source = Path(__file__).resolve().parents[1] / "conformance" / "stdlib_p0_3_a0_baseline.keel"
    output = kova.run("run", source, "--opt=3").stdout.decode()
    elapsed = next(line for line in output.splitlines() if line.startswith("front_remove_ns="))
    assert 0 <= int(elapsed.split("=", 1)[1]) < 10_000_000, output
