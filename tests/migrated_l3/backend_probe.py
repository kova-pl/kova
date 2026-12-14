"""Build a Keel test entry point against the self-hosted backend modules."""

import os
from pathlib import Path
import shutil
import subprocess

from compiler_sidecar import stage_distribution_compiler, stage_shared_bridge


ROOT = Path(__file__).resolve().parents[2]


def build_probe(compiler, work, source, *, env=None, opt=0):
    environment = dict(os.environ if env is None else env)
    response = compiler.with_name("keel_backend_libs.rsp")
    if not response.is_file():
        response = compiler.parent.parent / response.name
    environment.setdefault("KEEL_BACKEND_RSP", str(response))
    # Keep both relative and stage1-qualified imports on one source tree.
    source_root = work / "source"
    stage1 = source_root / "compiler"
    shutil.copytree(ROOT / "compiler", stage1)
    for tree in ("std", "runtime", "x", "core"):
        shutil.copytree(ROOT / tree, source_root / tree)
    environment["KEEL_INSTALLED_ROOT"] = str(source_root)
    environment["KEEL_SOURCE_ROOT"] = str(source_root)
    environment["KEEL_STD_DIR"] = str(source_root / "std")
    environment["KOVA_STD_DIR"] = str(source_root / "std")
    staged_compiler = stage_distribution_compiler(compiler, source_root)
    if "import kova_s1\n" in source:
        driver = stage1 / "kova_s1.kova"
        driver.write_text(driver.read_text(encoding="utf-8").replace(
            "\nfn main(", "\nfn compiler_main(", 1,
        ), encoding="utf-8")
    else:
        source += '\nextern "C" fn keel_llvm_bridge_worker_entry(request_path: String) -> i32\n'
    # Self-linked probe executables call the bridge directly.
    entry_signature = "\nfn main() -> i64 {"
    if entry_signature not in source:
        raise ValueError("the backend probe must declare fn main() -> i64")
    source = source.replace(entry_signature, entry_signature + """
    if (unsafe { keel_argc() }) == 3 && (unsafe { keel_argv(1) }) == "__internal_llvm_worker" {
        return builtin.to[i64](unsafe { keel_llvm_bridge_worker_entry(keel_argv(2)) })
    }
""", 1)
    entry = stage1 / "backend-probe.kova"
    entry.write_text(source, encoding="utf-8")
    output = work / ("backend-probe" + compiler.suffix)
    result = subprocess.run(
        [str(staged_compiler), "build", str(entry), "--self-link", f"--opt={opt}", "-o", str(output)],
        cwd=work, env=environment, capture_output=True, text=True, timeout=480,
    )
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    stage_shared_bridge(compiler, output)
    return output


PROBE_IMPORTS = """\
package kova_stage1
import runtime_abi
import llvm_ir_lower
import driver_stdio
import std.mem.{ByteSize, ArenaMgr}

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(9223372036854775807))
    defer arena.destroy()
    return with (mem: arena) { probe_main() }
}

fn probe_inspect(backend: LilBackend, kir: String, options: LilBackendOptions, emit: bool) -> i64 {
    let result = lil_backend_inspect_kir_target(backend, kir, options, LilInspectOptions {
        emit_llvm: emit,
    }) catch message {
        unsafe { keel_eprintln("kir deserialize error: " + message) }
        return 2
    }
    if result.diagnostic != "" {
        unsafe { keel_eprintln(result.diagnostic) }
        return 1
    }
    return if stage1_stdout(result.ll) { 0 } else { 1 }
}
"""
