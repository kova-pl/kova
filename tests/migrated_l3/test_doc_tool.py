#!/usr/bin/env python3
"""Black-box migration of tests/test_doc_tool.cpp through the public kova CLI.

Each test owns its temporary fixture package and cache directories so the
module can run in parallel with the native suite.

Assertion map:
- test_markdown: native test_markdown (single-file, directory and file outputs).
- test_json: native test_json (bdoc schema, symbols, effects, deprecations and
  stdout/file byte parity).
- test_html: native test_html (artifact set, escaping, anchors and search index).
- test_doctests: native test_doctests (fixture counts and broken-snippet failure).
- test_doctest_parsing: exact native source through the public runner, plus a
  skipped subtest for direct in-memory scanner fields with no public surface.
- test_doctest_classifier_behavior: public substitutes for the scanner/wrapper
  assertions (fence closure, every mode, fn-main detection and declaration
  placement) using runner status and summary counts.
- test_doctest_package_import: native test_doctest_package_import.
- test_doctest_positional_names: native test_doctest_positional_names.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


MANIFEST = """\
Mod {
    name: "doc_demo_pkg",
    version: "0.2.0",
    keel: "0.2.0",
    paths: ["src", "mod.kova"],
    capabilities: [],
}
"""

LIB = """\
//! # Doc Demo Package
//!
//! A small package used by the documentation tool tests. Documentation text
//! must always be escaped, even when it contains `<script>alert("xss")</script>`
//! and `& "quotes"` or `'apostrophes'`.
//!
//! ```keel
//! let answer = 6 * 7
//! assert_eq(answer, 42)
//! ```
//!
//! ```keel,ignore
//! this is intentionally not valid Keel, but it is ignored
//! ```

package doc_demo_pkg

import utils

/// A point in two-dimensional space.
///
/// ```keel,compile_fail
/// let value: i64 = "not an integer"
/// ```
@derive(Display, Debug, Json)
pub struct Point {
    /// Horizontal coordinate.
    x: i64,
    /// Vertical coordinate.
    y: i64,
}

/// The lifecycle state of a job.
pub enum Status {
    /// The job is ready to start.
    Ready,
    /// The job is running with an attempt counter.
    Running(i64),
    /// The job finished with a structured result.
    Finished { code: i64 },
}

/// A value that can describe itself.
pub trait Describe {
    /// The text representation produced by [`describe`].
    type Output

    /// Render a human-readable description.
    @no_suspend
    fn describe(self) -> String
}

/// Human-readable behavior for [`Point`].
impl Describe for Point {
    type Output = String

    @no_suspend
    fn describe(self) -> String {
        return "Point"
    }
}

/// Core operations for [`Point`].
impl Point {
    /// Create the origin.
    @pure
    @no_alloc
    @no_suspend
    pub fn origin() -> Point {
        return Point { x: 0, y: 0 }
    }

    /// Return a point shifted along both axes.
    pub fn mirrored(self) -> Point {
        return Point { x: -self.x, y: -self.y }
    }
}

/// A pair of coordinates.
pub type Pair = (i64, i64)

/// The default horizontal origin.
pub const ORIGIN_X: i64 = 0

/// Apply a capturing closure twice.
pub fn apply_twice(value: i64, step: i64) -> i64 {
    let add = move |x: i64| -> i64 { x + step }
    return add(add(value))
}

/// Slice a label using v0.2 range syntax.
pub fn slice_label(text: String, start: i64, end: i64) -> String {
    return text[start..end]
}

/// Build a label from the sibling `utils` module.
pub fn make_label() -> Label {
    return Label { text: "demo" }
}

/// The old entry point.
@deprecated(since: "1.2", note: "Use `fresh` instead", replace_with: "fresh")
pub fn legacy(value: i64) -> i64 {
    return value
}

/// The fresh entry point.
pub fn fresh(value: i64) -> i64 {
    return value
}
"""

UTILS = """\
//! Utility helpers for the documentation demo.
//!
//! ```keel
//! let words = ["keel", "docs"]
//! if words[0] != "keel" { assert_eq(0, 1) }
//! ```

package doc_demo_pkg

/// A simple text label.
pub struct Label {
    /// Label contents.
    text: String,
}

/// Keep a value inside an inclusive range.
///
/// ```keel,no_run
/// import std.fmt
/// let value = 4
/// assert_eq(value, 4)
/// ```
pub fn clamp(value: i64, low: i64, high: i64) -> i64 {
    if value < low {
        return low
    }
    if value > high {
        return high
    }
    return value
}

/// Add an exclamation mark to text.
///
/// ```
/// let text = "hello"
/// let part = text[1..3]
/// if part != "el" { assert_eq(0, 1) }
/// ```
pub fn shout(text: String) -> String {
    return text + "!"
}
"""

MARKDOWN_MARKERS = (
    "# doc_demo_pkg",
    "## Point",
    "### origin",
    "### mirrored",
    "struct Point",
    "Horizontal coordinate.",
    "fn apply_twice",
    "fn slice_label",
    "@pure",
    "@no_alloc",
    "@no_suspend",
    "**Variants**",
    "Ready",
    "Running(i64)",
    "Finished { code: i64 }",
    "impl Describe for Point",
    "**Deprecated since 1.2.**",
    "type Pair",
    "const ORIGIN_X",
    "## legacy",
)

DIRECTORY_MARKERS = (
    "## Module lib",
    "## Module utils",
    "Utility helpers",
    "fn clamp",
    "fn shout",
    "struct Label",
    "make_label",
)

HTML_ARTIFACTS = (
    "index.html",
    "lib.html",
    "utils.html",
    "search-index.json",
    "style.css",
    "search.js",
)

HTML_LIB_MARKERS = (
    'id="struct.Point"',
    'id="fn.Point.origin"',
    'id="enum.Status"',
    'id="trait.Describe"',
    'class="kw"',
    'class="effect"',
    'href="utils.html#struct.Label"',
    'href="#struct.Point"',
)


def find_symbol(root, name, kind=None):
    if root.get("name") == name and (kind is None or root.get("kind") == kind):
        return root
    for member in root.get("members", ()):
        found = find_symbol(member, name, kind)
        if found is not None:
            return found
    return None


def find_top_symbol(payload, name):
    for symbol in payload["symbols"]:
        if symbol["name"] == name:
            return symbol
    return None


class DocToolTests(unittest.TestCase):
    compiler = None

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="keel-doc-python-")
        self.temp = Path(self._temporary.name)
        self.package = self.temp / "doc_demo_pkg"
        self.library = self.package / "src" / "lib.kova"
        self.write(self.package / "mod.kova", MANIFEST)
        self.write(self.library, LIB)
        self.write(self.package / "src" / "utils.kova", UTILS)

    def tearDown(self):
        self._temporary.cleanup()

    @staticmethod
    def write(path, contents):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")

    def environment(self):
        cache = self.temp / "cache"
        return {
            **os.environ,
            "TMPDIR": str(self.temp),
            "TEMP": str(self.temp),
            "TMP": str(self.temp),
            "KEEL_CACHE_DIR": str(cache),
            "KEEL_LOCAL_CACHE_DIR": str(cache),
            "KEEL_GLOBAL_CACHE_DIR": str(cache / "global"),
            "KOVA_CACHE_GC_INTERVAL_SECONDS": "disabled",
        }

    def run_tool(self, *arguments, text=True):
        return subprocess.run(
            [str(self.compiler), *map(str, arguments)],
            cwd=self.temp,
            env=self.environment(),
            capture_output=True,
            encoding="utf-8" if text else None,
            timeout=120,
        )

    def run_doc(self, *arguments):
        return self.run_tool("doc", *map(str, arguments))

    def run_doctest(self, input_path):
        return self.run_tool("test", "--doc", input_path)

    def assert_status(self, result, status):
        self.assertEqual(
            result.returncode,
            status,
            (result.args, result.stdout, result.stderr),
        )

    def assert_contains(self, text, marker, message=None):
        self.assertIn(marker, text, message or f"missing `{marker}`")

    def test_markdown(self):
        single = self.run_doc(self.library)
        self.assert_status(single, 0)
        for marker in MARKDOWN_MARKERS:
            self.assert_contains(single.stdout, marker)
        self.assertNotIn("private_helper", single.stdout, "Markdown leaked a private helper")

        directory = self.run_doc(self.package)
        self.assert_status(directory, 0)
        for marker in DIRECTORY_MARKERS:
            self.assert_contains(directory.stdout, marker)

        output = self.temp / "markdown"
        written = self.run_doc(self.package, "-o", output)
        self.assert_status(written, 0)
        for name in ("INDEX.md", "lib.md", "utils.md"):
            self.assertTrue((output / name).is_file(), f"missing Markdown file {name}")
        index = (output / "INDEX.md").read_text(encoding="utf-8")
        self.assert_contains(index, "[lib](lib.md)")
        self.assert_contains(index, "[utils](utils.md)")
        self.assert_contains((output / "lib.md").read_text(encoding="utf-8"), "# doc_demo_pkg / lib")
        self.assert_contains((output / "utils.md").read_text(encoding="utf-8"), "# doc_demo_pkg / utils")

        file_output = self.temp / "single.md"
        self.assert_status(self.run_doc(self.library, "-o", file_output), 0)
        self.assert_contains(file_output.read_text(encoding="utf-8"), "## Point")

    def test_json(self):
        result = self.run_doc(self.package, "--json")
        self.assert_status(result, 0)
        root = json.loads(result.stdout)
        self.assertEqual(root["schema_major"], 1, "bdoc schema_major must be 1")
        self.assertEqual(root["schema_minor"], 0, "bdoc schema_minor must be 0")
        self.assertEqual(root["kind"], "bdoc", "documentation JSON kind must be bdoc")
        payload = root["payload"]
        self.assertEqual(payload["package"], "doc_demo_pkg", "bdoc package name is wrong")
        self.assertIn("Doc Demo Package", payload["package_doc"], "bdoc package doc is missing")

        point = find_top_symbol(payload, "Point")
        self.assertIsNotNone(point, "Point struct is missing from bdoc")
        self.assertEqual(point["kind"], "struct")
        self.assertTrue(point["public"])
        for member in ("x", "y", "origin", "mirrored"):
            self.assertIsNotNone(find_symbol(point, member), f"Point bdoc member missing `{member}`")

        origin = find_symbol(point, "origin", "function")
        self.assertIsNotNone(origin)
        self.assertEqual(
            origin["effect_mask"],
            7,
            "origin must retain @pure @no_alloc @no_suspend effect mask",
        )

        status_symbol = find_top_symbol(payload, "Status")
        self.assertIsNotNone(status_symbol)
        for variant in ("Ready", "Running", "Finished"):
            self.assertIsNotNone(
                find_symbol(status_symbol, variant),
                "enum variants are missing from bdoc",
            )

        describe = find_top_symbol(payload, "Describe")
        self.assertIsNotNone(describe)
        for member in ("Output", "describe"):
            self.assertIsNotNone(
                find_symbol(describe, member),
                "trait methods and associated types are missing from bdoc",
            )

        legacy = find_top_symbol(payload, "legacy")
        self.assertIsNotNone(legacy)
        self.assertEqual(legacy["deprecated"]["since"], "1.2")
        self.assertEqual(legacy["deprecated"]["note"], "Use `fresh` instead")
        self.assertEqual(legacy["deprecated"]["replace_with"], "fresh")

        output = self.temp / "doc.bdoc"
        self.assert_status(self.run_doc(self.library, "--json", "-o", output), 0)
        single = self.run_tool("doc", self.library, "--format=json", text=False)
        self.assert_status(single, 0)
        self.assertEqual(
            output.read_bytes(),
            single.stdout,
            "JSON file output must match stdout for the same input",
        )

    def test_html(self):
        site = self.temp / "site"
        result = self.run_doc(self.package, "--html", "-o", site)
        self.assert_status(result, 0)
        for name in HTML_ARTIFACTS:
            self.assertTrue((site / name).is_file(), f"missing HTML artifact {name}")

        index = (site / "index.html").read_text(encoding="utf-8")
        lib = (site / "lib.html").read_text(encoding="utf-8")
        utils = (site / "utils.html").read_text(encoding="utf-8")
        self.assert_contains(index, 'id="search"')
        self.assert_contains(index, "lib.html")
        self.assert_contains(index, "utils.html")
        self.assert_contains(index, "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;")
        self.assertNotIn("<script>alert", index, "HTML documentation contains raw script markup")
        self.assertNotIn("<script>alert", lib, "HTML documentation contains raw script markup")
        self.assert_contains(lib, "&amp; &quot;quotes&quot;")
        self.assert_contains(lib, "&#39;apostrophes&#39;")
        for marker in HTML_LIB_MARKERS:
            self.assert_contains(lib, marker)
        self.assert_contains(utils, 'id="struct.Label"')
        self.assert_contains(utils, 'id="fn.clamp"')

        search = json.loads((site / "search-index.json").read_text(encoding="utf-8"))
        self.assertIn(
            {
                "name": "Point",
                "url": "lib.html#struct.Point",
                "signature": "struct Point",
            },
            [{"name": entry["name"], "url": entry["url"], "signature": entry["signature"]}
             for entry in search],
        )
        self.assertIn(
            {"name": "origin", "url": "lib.html#fn.Point.origin"},
            [{"name": entry["name"], "url": entry["url"]} for entry in search],
        )
        self.assertTrue(
            any(entry["name"] == "make_label" and "Label" in entry["signature"]
                for entry in search),
            "search-index.json does not cover cross-module types",
        )
        search_js_path = site / "search.js"
        search_js = search_js_path.read_text(encoding="utf-8")
        self.assertTrue(
            search_js.startswith("(() => {\n") and search_js.endswith("})();\n"),
            "search.js must be wrapped in a syntactically valid IIFE",
        )
        node_bin = shutil.which("node")
        if node_bin:
            syntax = subprocess.run(
                [node_bin, "--check", str(search_js_path)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                syntax.returncode,
                0,
                f"search.js failed node --check: {syntax.stderr}",
            )

    def test_doctests(self):
        result = self.run_doctest(self.package)
        self.assert_status(result, 0)
        self.assert_contains(result.stdout, "running 6 doc-tests")
        self.assert_contains(
            result.stdout,
            "doc-test result: ok. 5 passed; 0 failed; 1 ignored",
        )
        self.assert_contains(result.stdout, " ... ok\n")
        self.assert_contains(result.stdout, " ... ignored\n")
        self.assertNotIn(" ... FAILED", result.stdout)

        broken = self.temp / "broken" / "lib.kova"
        self.write(
            broken,
            "//! Broken documentation fixture.\n"
            "package broken\n"
            "\n"
            "/// ```keel\n"
            "/// let value: i64 = \"not an integer\"\n"
            "/// ```\n"
            "pub fn value() -> i64 { 1 }\n",
        )
        failure = self.run_doctest(broken)
        self.assert_status(failure, 1)
        self.assert_contains(failure.stdout, "0 passed; 1 failed; 0 ignored")
        self.assert_contains(failure.stdout, "doc-test result: FAILED")

    def test_doctest_parsing(self):
        # The native scanner source is observable through runner outcomes:
        # no_run only type-checks, ignore skips, and compile_fail accepts the
        # deliberate type error.
        parsing = self.temp / "fences.kova"
        self.write(
            parsing,
            "//! ````keel no_run\n"
            "//! ```\n"
            "//! let text = \"four\"\n"
            "//! ````\n"
            "//! ```ignore\n"
            "//! intentionally invalid\n"
            "//! ```\n"
            "//! ```keel,compile_fail\n"
            "//! let value: i64 = \"type error\"\n"
            "//! ```\n"
            "package fences\n",
        )
        result = self.run_doctest(parsing)
        # The 4-backtick body contains a literal 3-backtick line, which is
        # not a compilable suffix in this Keel version.
        self.assert_status(result, 1)
        self.assert_contains(result.stdout, "running 3 doc-tests")
        self.assert_contains(result.stdout, "1 passed; 1 failed; 1 ignored")

        with self.subTest(assertion="direct scan_doc_tests field inspection"):
            self.skipTest(
                "scan_doc_tests returns DocTest.file/line/mode/code, and "
                "prepare_doc_test_snippet returns the wrapper text/order only in-process. "
                "The public runner covers count, mode behavior, fence closure and wrapper "
                "outcome, but cannot expose the code text or exact declaration positions."
            )

    def test_doctest_kova_fences(self):
        fixture = Path(__file__).resolve().parents[1] / "conformance/r10_moat_patches_p0.kova"
        result = self.run_doctest(fixture)
        self.assert_status(result, 0)
        self.assert_contains(result.stdout, "running 2 doc-tests")
        self.assert_contains(result.stdout, "2 passed; 0 failed; 0 ignored")

        source = fixture.read_text(encoding="utf-8")
        for before, after in (("6 * 7, 42", "6 * 7, 43"), ("AnyError", "i64")):
            with self.subTest(fence=before):
                invalid = self.temp / "invalid.kova"
                self.write(invalid, source.replace(before, after, 1))
                result = self.run_doctest(invalid)
                self.assert_status(result, 1)
                self.assert_contains(result.stdout, "1 passed; 1 failed; 0 ignored")

    def test_doctest_classifier_behavior(self):
        # Public substitutes for the scanner and wrapper assertions, split into
        # observable exit/summary behavior because three-backtick literal text
        # inside a four-backtick fence cannot be type-checked by any mode.
        four_backtick = self.temp / "four_backtick.kova"
        self.write(
            four_backtick,
            "//! ````keel\n"
            "//! ```\n"
            "//! let text = \"four\"\n"
            "//! ````\n"
            "package fences\n",
        )
        result = self.run_doctest(four_backtick)
        self.assert_status(result, 1)
        self.assert_contains(result.stdout, "running 1 doc-tests")

        no_run = self.temp / "no_run.kova"
        self.write(
            no_run,
            "//! ```keel no_run\n"
            "//! let value: i64 = 1\n"
            "//! assert_eq(value, 2)\n"
            "//! ```\n"
            "package modes\n",
        )
        no_run_result = self.run_doctest(no_run)
        self.assert_status(no_run_result, 0)
        self.assert_contains(no_run_result.stdout, "1 passed; 0 failed; 0 ignored")

        run = self.temp / "run.kova"
        self.write(
            run,
            "//! ```keel\n"
            "//! let value: i64 = 1\n"
            "//! assert_eq(value, 2)\n"
            "//! ```\n"
            "package modes\n",
        )
        run_result = self.run_doctest(run)
        self.assert_status(run_result, 1)
        self.assert_contains(run_result.stdout, "0 passed; 1 failed; 0 ignored")

        ignore = self.temp / "ignore.kova"
        self.write(
            ignore,
            "//! ```ignore\n"
            "//! intentionally invalid\n"
            "//! ```\n"
            "package modes\n",
        )
        ignore_result = self.run_doctest(ignore)
        self.assert_status(ignore_result, 0)
        self.assert_contains(ignore_result.stdout, "0 passed; 0 failed; 1 ignored")

        compile_fail = self.temp / "compile_fail.kova"
        self.write(
            compile_fail,
            "//! ```keel,compile_fail\n"
            "//! let value: i64 = \"type error\"\n"
            "//! ```\n"
            "package modes\n",
        )
        compile_fail_result = self.run_doctest(compile_fail)
        self.assert_status(compile_fail_result, 0)
        self.assert_contains(compile_fail_result.stdout, "1 passed; 0 failed; 0 ignored")

        # A comments-and-string-only mention of fn main must not suppress the
        # wrapper; the declarations are hoisted and the runtime assertion passes.
        fn_main_detection = self.temp / "fn_main_detection.kova"
        self.write(
            fn_main_detection,
            "//! ```keel\n"
            "//! // fn main() {}\n"
            "//! import std.io\n"
            "//! struct Helper { value: i64 }\n"
            "//! let text = \"fn main() {}\"\n"
            "//! ```\n"
            "package fnmain\n",
        )
        fn_main_detection_result = self.run_doctest(fn_main_detection)
        self.assert_status(fn_main_detection_result, 0)
        self.assert_contains(fn_main_detection_result.stdout, "1 passed; 0 failed; 0 ignored")

        declaration_placement = self.temp / "declaration_placement.kova"
        self.write(
            declaration_placement,
            "//! ```keel\n"
            "//! import std.io\n"
            "//! struct Helper { value: i64 }\n"
            "//! let helper = Helper { value: 1 }\n"
            "//! assert_eq(helper.value, 1)\n"
            "//! ```\n"
            "package decl\n",
        )
        placement_result = self.run_doctest(declaration_placement)
        self.assert_status(placement_result, 0)
        self.assert_contains(placement_result.stdout, "1 passed; 0 failed; 0 ignored")

        wrapped_declaration = self.temp / "wrapped_declaration.kova"
        self.write(
            wrapped_declaration,
            "//! ```keel\n"
            "//! fn main(){\n"
            "//! import std.io\n"
            "//! struct Helper { value: i64 }\n"
            "//! let helper = Helper { value: 1 }\n"
            "//! assert_eq(helper.value, 1)\n"
            "//! }\n"
            "//! ```\n"
            "package decl\n",
        )
        wrapped_result = self.run_doctest(wrapped_declaration)
        self.assert_status(wrapped_result, 1)
        self.assert_contains(wrapped_result.stdout, "0 passed; 1 failed; 0 ignored")

    def test_doctest_package_import(self):
        package = self.temp / "doc_import_pkg"
        self.write(
            package / "mod.kova",
            'Mod {name: "doc_import_pkg", version: "0.1.0", keel: "0.2.0", paths: ["src"]}\n',
        )
        self.write(
            package / "src" / "doc_import_pkg.kova",
            "//! Package-import doc test.\n"
            "//!\n"
            "//! ```keel\n"
            "//! import doc_import_pkg\n"
            "//! let point = Point { x: 7 }\n"
            "//! assert_eq(point.x, 7)\n"
            "//! ```\n"
            "package doc_import_pkg\n"
            "pub struct Point { pub x: i64 }\n",
        )
        result = self.run_doctest(package)
        self.assert_status(result, 0)
        self.assert_contains(result.stdout, "1 passed; 0 failed")

    def test_doctest_positional_names(self):
        directory = self.temp / "doc"
        self.write(
            directory / "mod.kova",
            'Mod {name: "doc_paths", version: "0.1.0", keel: "0.2.0", paths: ["src"]}\n',
        )
        self.write(
            directory / "src" / "doc_paths.kova",
            "//! Positional path handling.\n"
            "//!\n"
            "//! ```keel\n"
            "//! assert_eq(1 + 1, 2)\n"
            "//! ```\n"
            "package doc_paths\n",
        )
        tests = self.run_doctest(Path("doc"))
        self.assert_status(tests, 0)
        self.assert_contains(tests.stdout, "1 passed; 0 failed")
        docs = self.run_doc(Path("doc"))
        self.assert_status(docs, 0)

    def test_format_flag_precedence(self):
        md_override = self.run_doc(self.library, "--format", "html", "--format", "markdown")
        self.assert_status(md_override, 0)
        self.assert_contains(md_override.stdout, "## Point")

        json_override = self.run_doc(self.library, "--html", "--format=json")
        self.assert_status(json_override, 0)
        self.assertEqual(json.loads(json_override.stdout)["kind"], "bdoc")

        conflict = self.run_doc(self.library, "--html", "--json")
        self.assert_status(conflict, 2)
        self.assertEqual(conflict.stderr, "error: --html and --json cannot be combined\n")

        missing_out = self.run_doc(self.library, "--format=html")
        self.assert_status(missing_out, 2)
        self.assertEqual(missing_out.stderr, "error: --html requires -o <dir>\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "compiler",
        type=Path,
        help="public kova executable",
    )
    args = parser.parse_args()
    DocToolTests.compiler = args.compiler.resolve()
    if not DocToolTests.compiler.is_file():
        parser.error(f"kova executable does not exist: {DocToolTests.compiler}")
    unittest.main(argv=[sys.argv[0]], verbosity=2)
