"""Run against build/kova, or set KOVA_BIN to a staged Stage-1 compiler."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
HIR_FIXTURE = ROOT / "tests/conformance/hir_modal_with_ref_pin_and_evac_var.kova"


class ModalAndLayoutTests(unittest.TestCase):
    def setUp(self):
        suffix = ".exe" if os.name == "nt" else ""
        self.compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{suffix}")).resolve(strict=True)
        temporary = tempfile.TemporaryDirectory(prefix="kova-modal-layout-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def invoke(self, command, source, expected_status):
        log = self.directory / "compiler.log"
        with log.open("wb") as output:
            result = subprocess.run(
                [self.compiler, command, source],
                cwd=self.directory,
                env={**os.environ, "KEEL_SOURCE_ROOT": str(ROOT)},
                stdout=output, stderr=subprocess.STDOUT, timeout=120, check=False,
            )
        tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-80:])
        self.assertEqual(result.returncode, expected_status, tail)
        return tail

    def check_source(self, code, expected_status):
        source = self.directory / "main.kova"
        source.write_text(code, encoding="utf-8")
        return self.invoke("check", source, expected_status)

    def test_hir_modal_fixture(self):
        compiler_sources = self.directory / "compiler"
        shutil.copytree(ROOT / "compiler", compiler_sources)
        fixture = compiler_sources / HIR_FIXTURE.name
        shutil.copyfile(HIR_FIXTURE, fixture)
        self.invoke("run", fixture, 0)

    def test_with_ref_rejects_move(self):
        diagnostic = self.check_source("""\
import std.mem.{FrozenIsland}

fn consume(frozen: FrozenIsland[i64]) {
    frozen.with_ref(|root: ref frozen i64| -> void {
        let taken = move frozen
        taken.destroy()
    })
    frozen.destroy()
}

fn main() {}
""", 1)
        self.assertIn("error[E0904]", diagnostic)


if __name__ == "__main__":
    unittest.main()
