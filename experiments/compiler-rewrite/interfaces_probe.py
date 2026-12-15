"""Run the contract and post-frontend handoff probes with the portable seed."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
BUILD = Path(os.getenv("KOVA_BUILD", ROOT / "build")).resolve()
PROGRAM = """package kova_stage1
import v2_contracts
import std.text.{byte_len}

fn main() -> i64 {
    let base = V2CodegenConfig {
        input: "source.kova", target: "x86_64-unknown-linux-gnu", abi: "runtime-1", features: "+sse2",
    }
    let id = v2_program_identity(base)
    assert_eq(byte_len(id), 64)
    let mut next = base
    next.input = "other.kova"
    next.backend = "direct"
    next.opt_level = 2
    next.toolchain = "different"
    next.cache_root = "/other"
    assert_eq(v2_program_identity(next), id)
    next.abi = "runtime-2"
    assert(v2_program_identity(next) != id)
    next = base
    next.target = "x86_64-pc-windows-msvc"
    assert(v2_program_identity(next) != id)
    next = base
    next.features = "+avx"
    assert(v2_program_identity(next) != id)
    next = base
    next.coro_mode = "stackless"
    assert(v2_program_identity(next) != id)
    next = base
    next.libc_mode = "musl"
    assert(v2_program_identity(next) != id)
    let a = V2CodegenConfig { target: "t:文", abi: "字" }
    let b = V2CodegenConfig { target: "t", abi: "文:字" }
    assert(v2_program_identity(a) != v2_program_identity(b))
    let site = V2SemanticSite {
        path: base.input, start: 0, end: 1, symbol: "x", type_name: "i64", kind: "definition",
    }
    assert_eq(site.path, "source.kova")
    let unit = V2Cgu { index: 0, first_pod: 0, pod_count: 1, key: "unit-key" }
    let artifact = V2Artifact { path: "staged.o", format: base.operation, digest: unit.key }
    assert_eq(artifact.format, "object")
    return 0
}
"""


def main():
    with tempfile.TemporaryDirectory() as work:
        seed = Path(work) / "root"
        subprocess.run([sys.executable, ROOT / "cmake/prepare_stage0_std.py",
                        ROOT, seed, "mem.kova", "--portable-seed"], check=True)
        sys.path.insert(0, str(ROOT / "cmake"))
        from prepare_stage0_std import seed_compiler_source
        fixture = Path(__file__).with_name("v2_handoff_probe.kova")
        tests = {"v2_consumer.kova": PROGRAM, fixture.name: fixture.read_text(encoding="utf-8")}
        fixtures = ROOT / "tests/stage1_conformance"
        tests["v2_ide_test.kova"] = (fixtures / "v2_ide_test.kova").read_text(encoding="utf-8")
        memory = (fixtures / "v2_memory_test.kova").read_text(encoding="utf-8")
        tests["v2_memory_test.kova"] = memory + """
fn main() -> i64 {
    v2_memory_owned_and_borrowed_lifetimes()
    v2_memory_bounded_allocation_failure()
    return 0
}
"""
        env = dict(os.environ, KEEL_INSTALLED_ROOT=str(seed), KOVA_STD_DIR=str(seed / "std"),
                   KEEL_STD_DIR=str(seed / "std"), KEEL_RT_LIB=str(BUILD / "libkeel_rt.a"),
                   KEEL_CGU_COUNT="1", KEEL_NO_CACHE="1", KEEL_CGU_CACHE="0")
        binary = Path(work) / "probe"
        link = f"--link-lib={BUILD}/libkeel_seed_context_compat.a"
        for name, content in tests.items():
            source = seed / "compiler" / name
            source.write_text(seed_compiler_source(name, content), encoding="utf-8")
            subprocess.run([BUILD / "stage1-seed-bin/kova-seed", "build", source,
                            link, "-o", binary], check=True, env=env)
            subprocess.run([binary], check=True)
            print(f"PASS portable seed {name}", flush=True)


if __name__ == "__main__":
    main()
