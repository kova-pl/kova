"""Verify Ninja job-pool serialization for heavy Stage-1/Stage-2 compiler builds."""

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
CMAKE_LISTS = REPO_ROOT / "CMakeLists.txt"
BOOTSTRAP_SOURCES = REPO_ROOT / "cmake/KovaBootstrapSources.cmake"
COMPILER_TARGETS = REPO_ROOT / "cmake/KovaCompilerTargets.cmake"
DAEMON_TARGETS = REPO_ROOT / "cmake/KovaDaemonTargets.cmake"
TEST_REGISTRATION = REPO_ROOT / "cmake/KovaTestRegistration.cmake"
TEST_SUITES = REPO_ROOT / "cmake/KovaTestSuites.cmake"


def _extract_custom_command_blocks(text: str) -> list[str]:
    """Return all top-level add_custom_command(...) blocks in a CMake file."""
    blocks: list[str] = []
    pos = 0
    while True:
        match = re.search(r"\badd_custom_command\s*\(", text[pos:])
        if match is None:
            return blocks
        start = pos + match.start()
        depth = 0
        idx = pos + match.end() - 1
        in_quote = False
        while idx < len(text):
            ch = text[idx]
            if ch == '"' and (idx == 0 or text[idx - 1] != "\\"):
                in_quote = not in_quote
            elif not in_quote:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        blocks.append(text[start : idx + 1])
                        pos = idx + 1
                        break
            idx += 1
        else:
            return blocks


def _find_custom_command_by_comment(path: Path, comment: str) -> str:
    text = path.read_text(encoding="utf-8")
    matches = [
        block
        for block in _extract_custom_command_blocks(text)
        if f'COMMENT "{comment}"' in block
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"Expected 1 add_custom_command with COMMENT {comment!r} in {path}, found {len(matches)}"
        )
    return matches[0]


class Stage1HeavyBuildJobPoolTests(unittest.TestCase):
    def test_cmakelists_normalizes_stage1_pool_to_one_slot_after_project_include(self):
        text = CMAKE_LISTS.read_text(encoding="utf-8")
        include_idx = text.index("include(cmake/KovaProject.cmake)")
        pool_idx = text.index("get_property(_kova_job_pools GLOBAL PROPERTY JOB_POOLS)")
        self.assertGreater(
            pool_idx,
            include_idx,
            "JOB_POOLS normalization must run after KovaProject.cmake sets keel_stage1_compile",
        )
        tail = text[pool_idx:]
        self.assertIn(
            'list(FILTER _kova_job_pools EXCLUDE REGEX "^keel_stage1_compile=")',
            tail,
        )
        self.assertIn('list(APPEND _kova_job_pools "keel_stage1_compile=1")', tail)
        self.assertIn('set_property(GLOBAL PROPERTY JOB_POOLS "${_kova_job_pools}")', tail)

    def test_heavy_self_hosted_and_obsd_commands_share_stage1_compile_pool(self):
        self_hosted = _find_custom_command_by_comment(
            COMPILER_TARGETS, "Building self-hosted kova with OBS lite"
        )
        self.assertRegex(self_hosted, r"\bJOB_POOL\s+keel_stage1_compile\b")

        obsd = _find_custom_command_by_comment(
            DAEMON_TARGETS, "Building the pure-Kova kova-obsd"
        )
        self.assertRegex(obsd, r"\bJOB_POOL\s+keel_stage1_compile\b")

    def test_stage2_and_harness_use_same_pool_name(self):
        bootstrap = _find_custom_command_by_comment(
            BOOTSTRAP_SOURCES, "Compiling Stage-1 object ${name}"
        )
        self.assertRegex(bootstrap, r"\bJOB_POOL\s+keel_stage1_compile\b")

        stage2 = _find_custom_command_by_comment(
            TEST_SUITES, "Building the O0 Stage-2 compiler for scalar diagnostics"
        )
        self.assertRegex(stage2, r"\bJOB_POOL\s+keel_stage1_compile\b")

        harness = _find_custom_command_by_comment(
            TEST_REGISTRATION, "Building shared Stage-1 test harness"
        )
        self.assertRegex(harness, r"\bJOB_POOL\s+keel_stage1_compile\b")

    @unittest.skipUnless(
        shutil.which("cmake") and shutil.which("ninja"),
        "cmake and ninja are required for Ninja pool generation check",
    )
    def test_ninja_emits_single_slot_pool_and_preserves_existing_pools(self):
        root_text = CMAKE_LISTS.read_text(encoding="utf-8")
        pool_block_match = re.search(
            r"(get_property\(_kova_job_pools GLOBAL PROPERTY JOB_POOLS\)\n"
            r".*?set_property\(GLOBAL PROPERTY JOB_POOLS \"\$\{_kova_job_pools\}\"\))",
            root_text,
            re.S,
        )
        self.assertIsNotNone(pool_block_match)
        pool_block = pool_block_match.group(1)

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            bld = Path(tmp) / "bld"
            src.mkdir()
            (src / "CMakeLists.txt").write_text(
                "\n".join(
                    [
                        "cmake_minimum_required(VERSION 3.20)",
                        "project(job_pool_probe LANGUAGES NONE)",
                        "set_property(GLOBAL APPEND PROPERTY JOB_POOLS other_pool=4)",
                        "set_property(GLOBAL APPEND PROPERTY JOB_POOLS keel_stage1_compile=2)",
                        pool_block,
                        'add_custom_command(OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/a.out"',
                        '    COMMAND "${CMAKE_COMMAND}" -E touch "${CMAKE_CURRENT_BINARY_DIR}/a.out"',
                        "    JOB_POOL keel_stage1_compile VERBATIM)",
                        'add_custom_command(OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/b.out"',
                        '    COMMAND "${CMAKE_COMMAND}" -E touch "${CMAKE_CURRENT_BINARY_DIR}/b.out"',
                        "    JOB_POOL keel_stage1_compile VERBATIM)",
                        'add_custom_target(probe ALL DEPENDS "${CMAKE_CURRENT_BINARY_DIR}/a.out" "${CMAKE_CURRENT_BINARY_DIR}/b.out")',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["cmake", "-S", str(src), "-B", str(bld), "-G", "Ninja"],
                check=True,
                capture_output=True,
                text=True,
            )
            ninja_files = (bld / "build.ninja").read_text(encoding="utf-8")
            rules_path = bld / "CMakeFiles/rules.ninja"
            if rules_path.exists():
                ninja_files += "\n" + rules_path.read_text(encoding="utf-8")

            other_matches = re.findall(r"^pool other_pool\n  depth = (\d+)$", ninja_files, re.M)
            self.assertEqual(other_matches, ["4"])

            stage1_matches = re.findall(
                r"^pool keel_stage1_compile\n  depth = (\d+)$", ninja_files, re.M
            )
            self.assertEqual(stage1_matches, ["1"])

            pool_assignments = re.findall(r"^\s+pool = keel_stage1_compile$", ninja_files, re.M)
            self.assertEqual(len(pool_assignments), 2)


if __name__ == "__main__":
    unittest.main()
