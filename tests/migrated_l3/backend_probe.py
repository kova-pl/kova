"""Build a Keel test entry point against the self-hosted backend modules."""

import os
from pathlib import Path
import shutil
import subprocess


ROOT = Path(__file__).resolve().parents[2]


def build_probe(compiler, work, source, *, env=None, opt=0):
    environment = dict(os.environ if env is None else env)
    environment.setdefault("KEEL_BACKEND_RSP", str(compiler.with_name("keel_backend_libs.rsp")))
    # Keep both relative and stage1-qualified imports on one source tree.
    source_root = work / "source"
    stage1 = source_root / "stage1"
    shutil.copytree(ROOT / "stage1", stage1)
    (source_root / "std").mkdir()
    environment["KEEL_INSTALLED_ROOT"] = str(source_root)
    environment.setdefault("KEEL_STD_DIR", str(ROOT / "std"))
    if "import keelc_s1\n" in source:
        driver = stage1 / "keelc_s1.keel"
        driver.write_text(driver.read_text(encoding="utf-8").replace(
            "\nfn main(", "\nfn compiler_main(", 1,
        ), encoding="utf-8")
    entry = stage1 / "backend-probe.keel"
    entry.write_text(source, encoding="utf-8")
    output = work / ("backend-probe" + compiler.suffix)
    result = subprocess.run(
        [str(compiler), "build", str(entry), "--self-link", f"--opt={opt}",
         f"--keep-obj={work / 'backend-probe.o'}", "-o", str(output)],
        cwd=work, env=environment, capture_output=True, text=True, timeout=480,
    )
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return output


PROBE_IMPORTS = """\
package keelc_stage1
import runtime_abi
import llvm_ir_lower
import driver_stdio
import std.mem.{ArenaMgr}

fn main() -> i64 {
    let arena = ArenaMgr.create(9223372036854775807)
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
