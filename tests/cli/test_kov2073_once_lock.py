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
        original = path.read_text(encoding="utf-8")
        check(compiler, root, path, [])
        # An audited reader still cannot roll back. A sibling cannot forge
        # either raw address by constructing a manager directly.
        path.write_text(original.replace("return unsafe { self.slot.is_initialized() }",
                                         "unsafe { self.slot.rollback() }\n        return false"), encoding="utf-8")
        check(compiler, root, path, ["E0223"])
        path.write_text(original + "\nfn forge[T]() -> OnceManager[T] { return unsafe { "
                        "OnceManager[T] { base: 1, address: 2 } } }\n", encoding="utf-8")
        check(compiler, root, path, ["E0223", "E0223"])
        for owner, fields, expected in (
            ("OnceManager", "base, address", ["E0223", "E0223"]),
            ("OnceLock", "slot: move inner", ["E0223"]),
        ):
            sibling = (f"\nfn unpack[T](move value: {owner}[T]) {{ "
                       f"let {owner} {{ {fields} }} = move value }}\n")
            path.write_text(original + sibling, encoding="utf-8")
            check(compiler, root, path, expected)
        # Both fields expand at the same source span, so E0223 is deduplicated.
        for read in ("field.get(value)", "meta.field_get(value, field)"):
            sibling = ("\nfn reflect(value: OnceManager[i64]) {\n"
                       "    comptime for field in meta.fields(comptime OnceManager[i64]) {\n"
                       f"        let _ = {read}\n"
                       "    }\n}\n")
            path.write_text(original + sibling, encoding="utf-8")
            check(compiler, root, path, ["E0223"])
        # Descriptor.get projects by index even if the descriptor names a different field.
        path.write_text(original + """
struct Other { first: i64 }
fn mismatched(value: OnceManager[i64]) {
    comptime for field in meta.fields(comptime Other) {
        let _ = field.get(value)
    }
}
""", encoding="utf-8")
        check(compiler, root, path, ["E0223"])
        # Check replacing the whole slot independently from allocating one.
        for body in (
            "fn replace(mut self, move other: OnceManager[T]) { unsafe { self.slot = move other } }",
            "fn allocate_sibling(self) -> OnceManager[T] { return unsafe { OnceManager[T].allocate() } }",
            "fn forge(move other: OnceManager[T]) -> OnceLock[T] { return unsafe { OnceLock[T] { slot: move other } } }",
        ):
            path.write_text(original + "\nimpl[T] OnceLock[T] { " + body + " }\n", encoding="utf-8")
            check(compiler, root, path, ["E0223"])
        # Pass the manager separately to test each operation even when slot
        # access itself is denied to the injected method.
        for operation in ("slot.destroy()", "let _ = slot.read_owned()"):
            sibling = ("\nimpl[T] OnceLock[T] { fn unrelated(self, move slot: OnceManager[T]) { unsafe { "
                       + operation + " } } }\n")
            path.write_text(original + sibling, encoding="utf-8")
            check(compiler, root, path, ["E0223"])
        for owner, operations in (
            ("OnceManager", (
                "self.base = 0", "self.address = 0",
                "atomic_store_i64(self.word(), INIT, .Release)",
                "*self.pointer() = move value",
            )),
            ("OnceLock", (
                "let _ = slot.claim(false)", "slot.arm(0)",
                "slot.publish(move value)", "slot.rollback()",
                "let _ = slot.pointer()", "let _ = slot.word()",
            )),
        ):
            for operation in operations:
                sibling = ("\nimpl[T] " + owner + "[T] {\n"
                           "    fn unrelated(mut self, slot: OnceManager[T], move value: T) { unsafe { "
                           + operation + " } }\n}\n")
                path.write_text(original + sibling, encoding="utf-8")
                try:
                    check(compiler, root, path, ["E0223"])
                except AssertionError as error:
                    raise AssertionError(operation) from error


if __name__ == "__main__":
    main()
