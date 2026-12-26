"""Exercise the public example, then simulate late errors at the native ABI."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


example = Path(__file__).with_name("kov1954_finish.kova")
root = example.resolve().parents[2]
compiler = Path(sys.argv[1]).resolve()
subprocess.run([compiler, "run", example], cwd=root, check=True)

# Only the private ABI bindings change. Each probe forwards to the real
# consumer once. A late close error must never trigger a retry or fallback Drop.
with tempfile.TemporaryDirectory() as directory:
    work = Path(directory).resolve()
    std = work / "std"
    shutil.copytree(root / "std", std)
    fs = std / "fs/fs.kova"
    source = fs.read_text()
    probes = """
extern "C" fn putchar(c: i32) -> i32

fn probe_close(file: i64) -> i64 {
    unsafe { putchar(67) }
    let rc = unsafe { keel_fs_stream_close(file) }
    assert_eq(rc, 0)
    return -2
}

fn probe_write_cleanup(file: i64, bytes: i64) -> i64 {
    unsafe { putchar(87) }
    return unsafe { keel_fs_stream_write_cleanup(file, bytes) }
}

fn probe_drop(file: i64) -> void {
    unsafe { putchar(68) }
    unsafe { keel_fs_stream_drop(file) }
}
"""
    for action, args in (("close", "handle.raw()"), ("drop", "handle.raw()"),
                         ("write_cleanup", "self.handle.raw(), buffer")):
        call = f"keel_fs_stream_{action}({args})"
        if source.count(call) != 1:
            raise RuntimeError(f"review ABI probe for {action}")
        source = source.replace(call, f"probe_{action}({args})")
    fs.write_text(source + probes)
    case = work / example.name
    case.write_text(example.read_text().replace("exercise(false)", "exercise(true)"))
    env = dict(os.environ, KOVA_SOURCE_ROOT=str(work), KEEL_SOURCE_ROOT=str(work),
               KOVA_STD_DIR=str(std), KEEL_STD_DIR=str(std), KOVA_NO_CACHE="1")
    trace = subprocess.check_output([compiler, "run", case], cwd=work, env=env)
    if trace.strip() != b"CCWDWD":
        raise AssertionError(f"expected two closes and two cleanup write/drop pairs, got {trace!r}")
