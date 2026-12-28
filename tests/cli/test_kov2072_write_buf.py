"""Inject probes into a verified std copy. Never execute unauthorized writes."""
from pathlib import Path
import shutil
import sys
import tempfile

from test_kov2069_manager_slots import check


def main():
    source = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        (root / "bin").mkdir()
        compiler = Path(shutil.copy2(Path(sys.argv[1]).resolve(), root / "bin"))
        shutil.copytree(source / "std", root / "std")
        path = root / "std/io/write_buf.kova"
        original = path.read_text(encoding="utf8")
        check(compiler, root, path, [])
        for body in (
            "unsafe { self.advance(1) }",
            "unsafe { self.set_init(1) }",
            "return unsafe { self.unfilled_ptr() }",
            "self.filled = 1",
            "self.initialized = 1",
            "unsafe { let _ = self.data }",
            "let _ = WriteBuf { backing: None, slots: None, data: 1, cap: 4, filled: 4, initialized: 4 }",
        ):
            result = " -> *mut u8" if body.startswith("return") else ""
            probe = "impl WriteBuf { fn unrelated(mut self)" + result + " { " + body + " } }"
            path.write_text(original + "\n" + probe + "\n", encoding="utf8")
            try:
                check(compiler, root, path, ["E0223"])
            except AssertionError as error:
                raise AssertionError(body) from error


if __name__ == "__main__":
    main()
