"""Check native publication, cache repair, replacement, and atomic rollback under one basename."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

PROBE = """package main
@obs_probe
pub fn sample(x: u64) -> bool { return x > 4 }
fn main() -> i32 { return 0 }
"""
PROBE2 = """package main
@obs_probe
pub fn sample_v2(x: u64) -> bool { return x > 9 }
fn main() -> i32 { return 0 }
"""
PLAIN = "package main\nfn main() -> i32 { return 0 }\n"


def run_build(src_path, out_path, mode="lite"):
    return subprocess.run(
        [sys.argv[1], "build", src_path, "--obs=" + mode, "-o", out_path],
        text=True, timeout=270, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )


def build(mode="lite"):
    res = run_build(src, exe, mode)
    assert res.returncode == 0, res.stdout
    subprocess.run([exe], check=True, timeout=270)


with tempfile.TemporaryDirectory(dir=os.environ.get("KOVA_GATE_BUILD_DIR")) as work:
    work_dir = Path(work)
    src = work_dir / "input.kova"
    exe = work_dir / "sample"
    sym = exe.with_suffix(".kova_sym")
    table = exe.with_suffix(".kprb")
    src.write_text(PROBE)
    build()
    blob = table.read_bytes()
    symbols = sym.read_bytes()
    assert blob[:8] == b"KOVPRB01" and len(blob) == 240
    assert blob[8:12] == symbols[12:14] + symbols[10:12]
    assert blob[12:16] == (1).to_bytes(4, "little")
    assert blob[16:48] == symbols[16:48] and 0 < blob[9] <= 32
    image = exe.read_bytes()
    assert blob[16:16+blob[9]] in image
    assert b"kova_kprb_v1_" + blob[112:] in image
    inode = exe.stat().st_ino
    table.unlink()
    build()
    assert exe.stat().st_ino == inode and table.read_bytes() == blob
    src.write_text(PLAIN)
    build()
    assert not table.exists()
    src.write_text(PROBE)
    build()
    assert table.exists()

    # Rollback test 1: mid-bundle .kova_sym conflict must restore BOTH prior exe and prior .kprb.
    exe1_bytes = exe.read_bytes()
    exe1_ino = exe.stat().st_ino
    table1_bytes = table.read_bytes()
    table1_ino = table.stat().st_ino
    sym.unlink()
    sym.mkdir()
    (sym / "keep").write_text("blocker")
    src.write_text(PROBE2)
    res = run_build(src, exe)
    assert res.returncode != 0, res.stdout
    assert exe.read_bytes() == exe1_bytes and exe.stat().st_ino == exe1_ino
    assert table.read_bytes() == table1_bytes and table.stat().st_ino == table1_ino
    assert sym.is_dir() and (sym / "keep").exists()

    # Rollback test 2: stale .kprb removal followed by .kova_sym failure restores both exe and .kprb.
    src.write_text(PLAIN)
    res = run_build(src, exe)
    assert res.returncode != 0, res.stdout
    assert exe.read_bytes() == exe1_bytes and exe.stat().st_ino == exe1_ino
    assert table.exists() and table.read_bytes() == table1_bytes and table.stat().st_ino == table1_ino
    shutil.rmtree(sym)

    # Restore clean Build 1 state, then test direct .kprb install and stale-removal conflicts.
    src.write_text(PROBE)
    build()
    exe1_bytes = exe.read_bytes()
    exe1_ino = exe.stat().st_ino
    sym1_bytes = sym.read_bytes()
    table.unlink()
    table.mkdir()
    (table / "keep").write_text("blocker")

    # Rollback test 3: .kprb install failure restores prior exe and .kova_sym.
    src.write_text(PROBE2)
    res = run_build(src, exe)
    assert res.returncode != 0, res.stdout
    assert exe.read_bytes() == exe1_bytes and exe.stat().st_ino == exe1_ino
    assert sym.read_bytes() == sym1_bytes
    assert table.is_dir() and (table / "keep").exists()

    # Rollback test 4: stale .kprb removal failure (plain & --obs=off) restores prior exe and .kova_sym.
    src.write_text(PLAIN)
    for mode in ("lite", "off"):
        res = run_build(src, exe, mode)
        assert res.returncode != 0, res.stdout
        assert exe.read_bytes() == exe1_bytes and exe.stat().st_ino == exe1_ino
        assert sym.read_bytes() == sym1_bytes
        assert table.is_dir() and (table / "keep").exists()
    shutil.rmtree(table)

    # Rollback test 5: fresh build with .kova_sym conflict leaves no partial exe or .kprb behind.
    fresh_exe = work_dir / "fresh"
    fresh_sym = fresh_exe.with_suffix(".kova_sym")
    fresh_table = fresh_exe.with_suffix(".kprb")
    fresh_sym.mkdir()
    (fresh_sym / "keep").write_text("blocker")
    src.write_text(PROBE)
    res = run_build(src, fresh_exe)
    assert res.returncode != 0, res.stdout
    assert not fresh_exe.exists() and not fresh_table.exists()
    assert fresh_sym.is_dir() and (fresh_sym / "keep").exists()
    shutil.rmtree(fresh_sym)

    # No leftover staging directories and normal --obs=off cleanup still works.
    assert not list(work_dir.glob(".kova-stage-*"))
    src.write_text(PROBE)
    build()
    assert table.exists()
    build("off")
    assert not table.exists() and not sym.exists()
