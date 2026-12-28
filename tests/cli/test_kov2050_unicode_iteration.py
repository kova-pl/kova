"""Measure decoder visits independently of the allocation audit."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class UnicodeIterationCost(unittest.TestCase):
    def run_kova(self, source, std, *options):
        env = dict(os.environ, KOVA_STD_DIR=str(std), KEEL_STD_DIR=str(std))
        if std != ROOT / "std":
            for name in ("KOVA_SOURCE_ROOT", "KEEL_SOURCE_ROOT", "KEEL_INSTALLED_ROOT"):
                env.pop(name, None)
        run = subprocess.run(
            [os.environ["KOVA_BIN"], "run", str(source), *options],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=180,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run.stdout

    def test_values_provenance_and_allocations(self):
        self.run_kova(ROOT / "tests/conformance/kov2050_unicode_iteration.kova",
                      ROOT / "std", "--sanitize=mem")
        print("Unicode iteration allocation audit: 0 allocations", flush=True)

    def test_cluster_slice_cannot_escape_owner(self):
        source = """import std.unicode.text.{graphemes}
fn local_view() -> []u8 {
    let cluster = graphemes("é").nth(0) orelse { return [] }
    return cluster.as_bytes()
}
fn main() -> i64 { return 0 }
"""
        with tempfile.TemporaryDirectory(prefix="kova-unicode-lifetime-") as directory:
            probe = Path(directory) / "lifetime.kova"
            probe.write_text(source, encoding="utf-8", newline="\n")
            run = subprocess.run(
                [os.environ["KOVA_BIN"], "check", str(probe)], cwd=ROOT,
                env=dict(os.environ, KOVA_STD_DIR=str(ROOT / "std")),
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
            )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("E0712", run.stderr)
        self.assertIn("cannot return a borrowed slice from `cluster`", run.stderr)

    def test_decode_traversals(self):
        samples = {"short": "aé😀b", "long_cluster": "e" + "\u0301" * 384 + "xyz"}
        expected = {}
        source = ["import std.unicode.text.{scalars, graphemes, utf16}", "fn main() -> i64 {"]
        for name, value in samples.items():
            offsets = [len(value[:i].encode("utf-8")) for i in range(len(value))]
            source.append(f'    let {name} = "{value}"')
            for factory in ("scalars", "graphemes", "utf16"):
                label = f"{name}_{factory}"
                source.extend([
                    f'    print_str("{label}_new\\n")',
                    f"    let {label} = {factory}({name})",
                    f'    print_str("{label}_count\\n")',
                    f"    assert({label}.count() > 0)",
                    f'    print_str("{label}_negative\\n")',
                    f"    assert({label}.nth(-1).is_none())",
                    f'    print_str("{label}_nth\\n")',
                    f"    assert({label}.nth(0).is_some())",
                ])
                expected[f"{label}_new"] = []
                expected[f"{label}_count"] = offsets
                expected[f"{label}_negative"] = []
                if factory == "graphemes":
                    # The first cluster ends before the second scalar or 'x'.
                    expected[f"{label}_nth"] = offsets[:2] if name == "short" else offsets[:-2]
                else:
                    expected[f"{label}_nth"] = offsets[:1]
        source.extend([
            '    print_str("short_graphemes_repeat\\n")',
            "    assert(short_graphemes.nth(0).is_some())",
            "    return 0",
            "}",
        ])
        expected["short_graphemes_repeat"] = [0, 1]

        with tempfile.TemporaryDirectory(prefix="kova-unicode-traversals-") as directory:
            tmp = Path(directory)
            std = tmp / "std"
            shutil.copytree(ROOT / "std", std)
            rt_inc = tmp / "include/kova/runtime"
            rt_inc.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / "runtime/abi/include/kova/runtime/rt_types.h",
                         rt_inc / "rt_types.h")
            decoder = std / "internal/utf8/utf8.kova"
            code = decoder.read_text(encoding="utf-8")
            anchor = "    let size = bytes.len()"
            self.assertEqual(code.count(anchor), 1)
            code = code.replace(anchor, '    print_i64(position)\n    print_str("\\n")\n' + anchor)
            decoder.write_text(code, encoding="utf-8", newline="\n")
            probe = tmp / "trace.kova"
            probe.write_text("\n".join(source) + "\n", encoding="utf-8", newline="\n")
            output = self.run_kova(probe, std)

        actual = {}
        for token in output.split():
            if token in expected:
                label = token
                self.assertNotIn(label, actual)
                actual[label] = []
            else:
                actual[label].append(int(token))
        self.assertEqual(actual, expected)
        print("Unicode iteration traversal audit: each count makes one pass "
              "(8 bytes / 4 scalar visits, 772 bytes / 388 scalar visits), "
              "construction and negative nth make zero visits; grapheme nth reads one lookahead",
              flush=True)
