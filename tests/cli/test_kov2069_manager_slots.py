"""Type-check only. Inject sibling methods into an isolated copy of the real guard."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def copy_compiler(compiler, dest_dir):
    compiler = Path(compiler).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied = Path(shutil.copy2(compiler, dest_dir / compiler.name))
    for dep in compiler.parent.iterdir():
        if dep.is_file() and (dep.suffix.lower() in (".dll", ".dylib") or ".so" in dep.suffixes):
            shutil.copy2(dep, dest_dir / dep.name)
    return copied


def check(compiler, root, path, expected):
    result = subprocess.run(
        [compiler, "check", path, "--format=json"], cwd=root, capture_output=True,
        text=True, timeout=90, env=dict(os.environ, KOVA_NO_CACHE="1",
                                      KOVA_SOURCE_ROOT=str(root), KOVA_STD_DIR=str(root / "std"),
                                      KEEL_SOURCE_ROOT=str(root), KEEL_STD_DIR=str(root / "std")), encoding="utf-8")
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"kova check failed to emit JSON (rc={result.returncode})\n"
            f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
        ) from error
    errors = [d for target in [data, *data.get("targets", [])]
              for d in target.get("diagnostics", []) if d["severity"] == "error"]
    assert (result.returncode, [d["code"] for d in errors]) == (int(bool(expected)), expected), errors[:3]


def main():
    source = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        # A modified std tree outside the executable's distribution would
        # fail provenance (E0925) before testing per-operation authorization.
        compiler = copy_compiler(sys.argv[1], root / "bin")
        shutil.copytree(source / "std", root / "std")
        path = root / "std/collections/manager_slots.kova"
        original = path.read_text(encoding="utf-8")
        check(compiler, root, path, [])
        for body in (
            "fn unrelated(self) -> T { return unsafe { builtin.uninit[T]() } }",
            "fn unrelated(self, slot: MaybeUninit[T]) -> T { return unsafe { slot.assume_init() } }",
            "fn unrelated(self, mut slot: MaybeUninit[i64]) { unsafe { let _ = slot.write(1) } }",
        ):
            path.write_text(original + "\nimpl[T] ManagerSlots[T] {\n    " + body + "\n}\n", encoding="utf-8")
            check(compiler, root, path, ["E0223"])
        path.write_text(original, encoding="utf-8")
        probe = root / "probe.kova"
        probe.write_text("""package probe
import std.collections.{ManagerSlots}
fn forge(mut guard: ManagerSlots[i64]) { guard.phase = 2 }
fn main() -> i64 { return 0 }
""", encoding="utf-8")
        check(compiler, root, probe, ["E0961"])


if __name__ == "__main__":
    main()
