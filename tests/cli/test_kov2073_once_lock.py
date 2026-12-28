"""Type-check hostile siblings in a verified copy. Never run the injected code."""
from pathlib import Path
import shutil
import sys
import tempfile

from test_kov2069_manager_slots import check


def main():
    source = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        (root / "bin").mkdir()
        compiler = Path(shutil.copy2(sys.argv[1], root / "bin" / Path(sys.argv[1]).name))
        shutil.copytree(source / "std", root / "std")
        shutil.copytree(source / "runtime", root / "runtime")
        path = root / "std/sync/once_lock.kova"
        original = path.read_text(encoding="utf8")
        check(compiler, root, path, [])
        # An audited reader still cannot roll back. A sibling cannot forge
        # either raw address by constructing a manager directly.
        path.write_text(original.replace("return self.slot.is_initialized()",
                                         "unsafe { self.slot.rollback() }\n        return false"), encoding="utf8")
        check(compiler, root, path, ["E0223"])
        path.write_text(original + "\nfn forge[T]() -> OnceManager[T] { return unsafe { "
                        "OnceManager[T] { base: 1, address: 2 } } }\n", encoding="utf8")
        check(compiler, root, path, ["E0223", "E0223"])
        for operation in ("self.slot.destroy()", "let _ = self.slot.read_owned()"):
            sibling = ("\nimpl[T] OnceLock[T] { fn unrelated(move self) { unsafe { "
                       + operation + " } } }\n")
            path.write_text(original + sibling, encoding="utf8")
            check(compiler, root, path, ["E0223"])
        for owner, operations in (
            ("OnceManager", (
                "self.base = 0", "self.address = 0",
                "atomic_store_i64(self.word(), INIT, .Release)",
                "*self.pointer() = move value",
            )),
            ("OnceLock", (
                "let _ = self.slot.claim(false)", "self.slot.arm(0)",
                "self.slot.publish(move value)", "self.slot.rollback()",
                "let _ = self.slot.pointer()", "let _ = self.slot.word()",
            )),
        ):
            for operation in operations:
                sibling = ("\nimpl[T] " + owner + "[T] {\n"
                           "    fn unrelated(mut self, move value: T) { unsafe { "
                           + operation + " } }\n}\n")
                path.write_text(original + sibling, encoding="utf8")
                try:
                    check(compiler, root, path, ["E0223"])
                except AssertionError as error:
                    raise AssertionError(operation) from error


if __name__ == "__main__":
    main()
