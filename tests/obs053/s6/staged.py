"""Check native publication, cache repair and replacement under one basename."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

PROBE = """package main
@obs_probe
pub fn sample(x: u64) -> bool { return x > 4 }
fn main() -> i32 { return 0 }
"""
PLAIN = "package main\nfn main() -> i32 { return 0 }\n"


def build(mode="lite"):
    subprocess.run([sys.argv[1], "build", src, "--obs=" + mode, "-o", exe],
                   check=True, timeout=270)
    subprocess.run([exe], check=True, timeout=270)


with tempfile.TemporaryDirectory(dir=os.environ.get("KOVA_GATE_BUILD_DIR")) as work:
    src = Path(work) / "input.kova"
    exe = Path(work) / "sample"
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
    build("off")
    assert not table.exists() and not sym.exists()
