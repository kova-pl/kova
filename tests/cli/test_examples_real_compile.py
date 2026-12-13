"""Build and run the end-to-end examples with KOVA_BIN and KOVA_STD_DIR."""

from collections import deque
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class RealExampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        configured_bin = os.environ.get("KOVA_BIN", "kova")
        compiler = shutil.which(configured_bin)
        if compiler is None:
            raise FileNotFoundError(f"Kova compiler {configured_bin!r} unavailable. Set KOVA_BIN.")
        cls.compiler = Path(compiler).resolve()

        cls.env = os.environ.copy()
        std_dir = Path(cls.env.get("KOVA_STD_DIR", ROOT / "std")).resolve()
        cls.env["KOVA_STD_DIR"] = str(std_dir)
        if "KEEL_INSTALLED_ROOT" not in cls.env:
            # The installed compiler checks private std imports against its distribution root.
            cls.env["KEEL_INSTALLED_ROOT"] = str(std_dir.parent)
        cls.env["KEEL_NO_CACHE"] = "1"
        cls.env.pop("KEEL_COMPLETE", None)

    def setUp(self):
        work_dir = tempfile.TemporaryDirectory(prefix="kova-example-")
        self.addCleanup(work_dir.cleanup)
        self.work_dir = Path(work_dir.name)

    def build_example(self, name):
        source = ROOT / "examples" / name / "main.kova"
        binary = self.work_dir / (f"{name}.exe" if os.name == "nt" else name)
        command = [self.compiler, "build", source, "-o", binary]

        with tempfile.TemporaryFile(mode="w+b") as log:
            try:
                build = subprocess.run(
                    command,
                    cwd=self.work_dir,
                    env=self.env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=180,
                )
                if build.returncode == 0:
                    return binary
                failure = f"build exited with status {build.returncode}"
            except subprocess.TimeoutExpired as error:
                failure = f"build timed out after {error.timeout} seconds"

            log.seek(0)
            tail = b"".join(deque(log, maxlen=80)).decode("utf-8", errors="replace")
            self.fail(f"{source} {failure}\n{tail}")

    def assert_stdout(self, binary, expected, *args):
        run = subprocess.run(
            [binary, *args],
            cwd=self.work_dir,
            env=self.env,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(run.returncode, 0, run.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(run.stdout.replace(b"\r\n", b"\n"), expected)

    def test_json_cli(self):
        binary = self.build_example("json_cli")
        self.assert_stdout(binary, b'{"name":"Kova","count":3}\n')
        self.assert_stdout(
            binary,
            b'{"name":"Ada \\"Lovelace\\"","count":7}\n',
            "--name",
            'Ada "Lovelace"',
            "--count",
            "7",
        )

    def test_http_router(self):
        binary = self.build_example("http_router")
        self.assert_stdout(binary, b"GET /items/42 -> 200 item 42\n")

    def test_collections_text(self):
        binary = self.build_example("collections_text")
        self.assert_stdout(binary, b"Grace Hopper | Johnson, Katherine\n")


if __name__ == "__main__":
    unittest.main()
