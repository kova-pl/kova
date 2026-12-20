"""Exercise production declaration transfer after destroying the source arena."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[2]
build = Path(os.getenv("KOVA_BUILD", root / "build")).resolve()
seed = build / "declaration-probe-sources"
subprocess.run([sys.executable, root / "cmake/prepare_stage0_std.py",
                root, seed, "mem.kova", "--portable-seed"], check=True)
source = (seed / "compiler/llvm_kir_types.kova").read_text()
env = dict(os.environ, KEEL_INSTALLED_ROOT=str(seed), KOVA_STD_DIR=str(seed / "std"),
           KEEL_STD_DIR=str(seed / "std"), KEEL_RT_LIB=str(build / "libkeel_rt.a"),
           KEEL_CGU_COUNT="1", KEEL_NO_CACHE="1", KEEL_CGU_CACHE="0")
program = """package declaration_probe
import std.mem.{ArenaMgr}
import std.collections.{Vec, HashMap}
"""
abi = (seed / "compiler/pir_abi_image.kova").read_text()
program += abi[abi.index("pub struct PirAbiLocation"):]
program += source[source.index("pub struct LkpPattern"):source.index("pub struct LkpCguOptions")]
program += source[source.index("pub struct LkpLocation"):source.index("pub type LkpParseResult")]
program += source[source.index("fn lkp_new_module"):source.index("\n}", source.index("pub fn lkp_free_module")) + 2]
program += """
fn main() -> i64 {
    let arena = ArenaMgr.create(1048576)
    let original = with (mem: arena) {
        let m = lkp_new_module()
        for i in 0..100 {
            let name = "pkg" + ".类型"
            let fields = Vec[LkpField].new()
            fields.push(LkpField { name: name, type_id: i })
            let cases = Vec[LkpSignature].new()
            cases.push(LkpSignature { name: name, params: fields.clone() })
            let members = Vec[i64].new()
            members.push(i)
            m.types.push(LkpType { kind: "union", name: name, fields: fields, cases: cases, members: members })
            m.functions.push(LkpFunc {
                signature: LkpSignature { name: name, params: fields.clone() },
                locations: Vec[LkpLocation].new(), is_extern: i == 0, source_file: name,
            })
            let _stored = m.files.insert(i, name)
        }
        m
    }
    let image = pir_capture_declarations(original)
    defer pir_drop_abi(image)
    lkp_free_module(original)
    arena.destroy()
    let snapshot = lkp_project_declarations(image)
    defer lkp_free_module(snapshot)
    assert_eq(snapshot.types.len(), 100)
    for j in 0..100 {
        let ty = snapshot.types.index_get(j)
        assert_eq(ty.cases.index_get(0).params.index_get(0).name, "pkg.类型")
        assert_eq(ty.members.index_get(0), j)
        assert_eq(snapshot.files.get(j) ?? "", "pkg.类型")
        let f = snapshot.functions.index_get(j)
        assert_eq(f.signature.params.index_get(0).type_id, j)
        assert_eq(f.body, if j == 0 { -1 } else { 0 })
    }
    return 0
}
"""
with tempfile.TemporaryDirectory() as directory:
    main = Path(directory) / "main.kova"
    main.write_text(program)
    exe = main.with_suffix("")
    link = f"--link-lib={build}/libkeel_seed_context_compat.a"
    for flags in ([], ["--release"]):
        subprocess.run([build / "stage1-seed-bin/kova-seed", "build", main, link,
                        "-o", exe, *flags], check=True, env=env)
        subprocess.run([exe], check=True)
        print(flags or "default", "declarations passed")
