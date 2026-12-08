"""Keep the CMake project, Stage-1 CLI, and LSP server versions in sync."""

from __future__ import annotations

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")


class VersionSyncTests(unittest.TestCase):
    def read(self, relative: str) -> str:
        return (ROOT / relative).read_text(encoding="utf-8")

    def one_match(self, pattern: re.Pattern[str], relative: str) -> str:
        versions = pattern.findall(self.read(relative))
        self.assertEqual(len(versions), 1, f"{relative} must declare one version")
        return versions[0]

    def test_cmake_stage1_and_lsp_versions_match(self) -> None:
        cmake_versions = re.findall(
            r"project\(\s*keelc\s+VERSION\s+([0-9]+\.[0-9]+\.[0-9]+)\s+LANGUAGES\s+"
            r"(?:NONE|C|C\s+CXX)\)",
            self.read("CMakeLists.txt"),
        )
        self.assertTrue(cmake_versions, "CMakeLists.txt must declare the project version")
        self.assertEqual(len(set(cmake_versions)), 1, f"CMake project versions disagree: {cmake_versions}")
        version = cmake_versions[0]
        self.assertRegex(version, SEMVER)

        stage1 = self.one_match(
            re.compile(r'fn\s+stage1_version\(\)\s*->\s*String\s*\{\s*return\s+"([^"]+)"\s*\}'),
            "compiler/keelc_s1.keel",
        )
        lsp = self.one_match(
            re.compile(
                r'\\"serverInfo\\":\{\\"name\\":\\"keelc\\",\\"version\\":\\"([^\\"]+)\\"'
            ),
            "compiler/driver_lsp.keel",
        )
        self.assertEqual(stage1, version, "stage1_version() disagrees with CMakeLists.txt")
        self.assertEqual(lsp, version, "LSP serverInfo.version disagrees with CMakeLists.txt")

        version_file = ROOT / "VERSION"
        if version_file.exists():
            recorded = version_file.read_text(encoding="utf-8").strip().removeprefix("v")
            self.assertEqual(recorded, version, "VERSION disagrees with the source versions")


if __name__ == "__main__":
    unittest.main()
