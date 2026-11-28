from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from doc.bdoc import Bundle, BundleError, build_bundle
from doc.bdoc.bundle import encode_json
from doc.bdoc.schema import doc_ranges, example_owner, positions
from tools.doc.site_render import render_site


ALPHA = "alpha/src/lib.keel"
PARTS = "alpha/src/parts.keel"
BETA = "beta/src/lib.keel"
GUIDE = "guides/beta.md"
ALPHA_GUIDE = "guides/alpha.md"
ANSWER = "symbol:fn:alpha/core/answer"
RESPONSE = "symbol:struct:beta/api/Response"
SOURCES = {
    ALPHA: """package alpha

/// Résumé.
/// ```keel @doctest(isolation: .process)
/// # let expected = 42
/// assert(answer() == expected)
/// ```
pub fn answer() -> i64 {
    return 42
}

/// ```keel @doctest(compile_fail: "E0202")
/// let mismatch: i64 = "wrong type"
/// ```
pub fn other() -> i64 {
    return 1
}
""",
    PARTS: """package alpha.parts

pub fn twice(value: i64) -> i64 {
    return 2 * value
}
""",
    BETA: """package beta

pub struct Response {
    pub status: i64,
}
""",
    GUIDE: """> - ```keel,no_run
>   import beta
>   let status: i64 = 200
>   ```
""",
    ALPHA_GUIDE: """```keel,no_run
import alpha
let result: i64 = answer()
```
""",
}


def span(path, start_line, start_col, end_line, end_col):
    return dict(rel_path=path, start_line=start_line, start_col=start_col,
                end_line=end_line, end_col=end_col)


def make_checkout(root, *, shuffled=False, absolute=False):
    items = list(SOURCES.items())
    for path, content in reversed(items) if shuffled else items:
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
    for package in ("alpha", "beta"):
        (root / package / "keel.mod").write_text(
            f'{{ name: "{package}", version: "0.1.0", keel: "0.2.0", '
            'paths: ["src"], capabilities: [] }\n', encoding="utf-8",
        )

    def source(path):
        return str(root / path) if absolute else path

    document = {
        "site_name": "Bundle fixtures",
        "doctest_files": [
            {"path": source(GUIDE), "package_root": source("beta")},
            {"path": source(ALPHA_GUIDE), "package_root": source("alpha")},
            source(GUIDE), source(PARTS), source(ALPHA),
        ],
        "packages": [
            {"name": "alpha", "doc": "Alpha package.", "modules": [
                {"name": "core", "imports": {"wire": "beta.api"}, "symbols": [
                    {"name": "answer", "kind": "fn", "doc": "Réponse.",
                     "signature": "pub fn answer() -> i64", "aliases": ["answer42", "Answer", "answer42"],
                     "links": ["wire.Response"],
                     "source_span": span(source(ALPHA), 8, 1, 10, 2),
                     "doc_span": span(source(ALPHA), 3, 1, 7, 8)},
                    {"name": "other", "kind": "fn",
                     "source_span": span(source(ALPHA), 15, 1, 17, 2),
                     "doc_span": span(source(ALPHA), 12, 1, 14, 8)},
                ]},
                {"name": "parts", "symbols": [
                    {"name": "twice", "kind": "fn", "source_span": span(source(PARTS), 3, 1, 5, 2)},
                ]},
            ]},
            {"name": "beta", "modules": [
                {"name": "api", "symbols": [
                    {"name": "Response", "kind": "struct", "source_span": span(source(BETA), 3, 1, 5, 2)},
                ]},
            ]},
        ],
    }
    if shuffled:
        document["doctest_files"].reverse()
        document["packages"].reverse()
        for package in document["packages"]:
            package["modules"].reverse()
            for module in package["modules"]:
                module["symbols"].reverse()
    return document


def cli(*args):
    return subprocess.run([sys.executable, "-B", "-m", "doc.bdoc", *map(str, args)],
                          capture_output=True, check=False)


class BundleTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.root = self.scratch / "a" / "checkout with spaces"
        self.document = make_checkout(self.root)

    def build_with_cli(self, root, document, expected_status=0):
        manifest = root / "site.json"
        manifest.write_bytes(encode_json(document))
        archive = root / "site.bdoc"
        result = cli("--input", manifest, "--output", archive, "--verify")
        self.assertEqual(result.returncode, expected_status, result.stderr.decode())
        return archive

    def test_verified_relocation_and_rendered_links(self):
        relocated = self.scratch / "different" / "deeper" / "b"
        shuffled = make_checkout(relocated, shuffled=True, absolute=True)
        first = self.build_with_cli(self.root, self.document)
        second = self.build_with_cli(relocated, shuffled)
        data = first.read_bytes()
        self.assertEqual(sha256(data).hexdigest(), sha256(second.read_bytes()).hexdigest())
        self.assertEqual(data, second.read_bytes())
        for root in (self.root, relocated):
            self.assertNotIn(str(root).encode(), data)

        bundle = Bundle.load(first)
        self.assertEqual(bundle.query(), Bundle.load(second).query())
        package_page, = (page for page in bundle.pages() if page["id"] == "package:alpha")
        self.assertEqual(package_page["documentation"], "Alpha package.")
        answer, = bundle.query(ANSWER, kind="fn")
        self.assertEqual(answer["source_span"], span(ALPHA, 8, 1, 10, 2))
        self.assertEqual(answer["documentation"], "Réponse.")
        self.assertEqual(answer["aliases"], ["Answer", "answer42"])
        self.assertEqual(bundle.query("alpha/core/ans"), [answer])
        self.assertEqual(bundle.query("alpha.core.ans"), [answer])
        self.assertEqual(bundle.query(ANSWER, kind="struct"), [])
        self.assertEqual(bundle.query(kind="struct")[0]["id"], RESPONSE)

        example, = bundle.examples(ANSWER)
        self.assertEqual(example["id"], f"example:{ALPHA}:5:7")
        self.assertEqual(example["source_span"], span(ALPHA, 5, 7, 6, 33))
        self.assertEqual(example["code"], "let expected = 42\nassert(answer() == expected)")
        self.assertEqual(example["mode"], "run")
        self.assertEqual(example["isolation"], "process")
        self.assertEqual(example["result"], {"status": "passed", "diagnostics": []})
        self.assertEqual([item["result"]["status"] for item in bundle.examples()], ["passed"] * 4)
        compile_failure, = (item for item in bundle.examples() if item["mode"] == "compile_fail")
        self.assertEqual(compile_failure["expected"], "E0202")
        self.assertEqual(compile_failure["result"]["diagnostics"],
                         [{"code": "E0202", "source_span": span(ALPHA, 13, 25, 13, 25)}])
        alpha_guide, guide = (item for item in bundle.examples() if item["symbol_id"] is None)
        self.assertEqual(alpha_guide["source_span"]["rel_path"], ALPHA_GUIDE)
        self.assertEqual(guide["source_span"], span(GUIDE, 2, 5, 3, 26))
        self.assertEqual(guide["mode"], "no_run")

        reference, = bundle.references(ANSWER)
        self.assertEqual(reference["target_id"], RESPONSE)
        self.assertEqual(reference["kind"], "cross-package")
        rendered = render_site(self.document)
        self.assertIn(f'href="{reference["href"]}"', rendered["p/alpha/core.html"])
        self.assertIn('id="struct.Response"', rendered["p/beta/api.html"])

        result = cli("--bundle", first, "--query", "core/answer", "--kind", "fn")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(json.loads(result.stdout), [answer])
        result = cli("--bundle", first, "--query", ANSWER, "--examples")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(json.loads(result.stdout), [example])
        result = cli("--bundle", first, "--query", ANSWER, "--references")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertEqual(json.loads(result.stdout), [reference])

    def test_extraction_and_incremental_queries(self):
        original = build_bundle(self.document, self.root)
        self.assertTrue(original.examples())
        self.assertTrue(all(example["result"] is None for example in original.examples()))
        old_answer, = original.query(ANSWER)
        changed = deepcopy(self.document)
        symbols = changed["packages"][0]["modules"][0]["symbols"]
        symbols[1]["doc"] = "Updated docs."
        with (self.root / ALPHA).open("a", encoding="utf-8") as source:
            source.write("\npub const ADDED: i64 = 1\n")
        symbols.append({"name": "ADDED", "kind": "const", "source_span": span(ALPHA, 19, 1, 19, 25)})
        updated = Bundle.from_bytes(build_bundle(changed, self.root).to_bytes())
        self.assertNotEqual(original.to_bytes(), updated.to_bytes())
        self.assertEqual(updated.query(ANSWER), [old_answer])
        self.assertEqual(updated.query("other")[0]["documentation"], "Updated docs.")
        self.assertEqual(updated.query("alpha/core", kind="const")[0]["name"], "ADDED")
        self.assertEqual(original.query(kind="const"), [])
        old_answer["source_span"]["rel_path"] = "mutated"
        self.assertEqual(original.query(ANSWER)[0]["source_span"]["rel_path"], ALPHA)

    def test_failing_verification_writes_bundle(self):
        bad = "beta/bad.md"
        (self.root / bad).write_text(
            '```keel @doctest(compile_fail: "E9999")\nlet mismatch: i64 = "wrong type"\n```\n',
            encoding="utf-8",
        )
        self.document["doctest_files"].append(bad)
        archive = self.build_with_cli(self.root, self.document, expected_status=1)
        failed, = (item for item in Bundle.load(archive).examples() if item["result"]["status"] == "failed")
        self.assertEqual(failed["source_span"]["rel_path"], bad)
        self.assertEqual(failed["expected"], "E9999")
        self.assertEqual(failed["result"]["diagnostics"], [
            {"code": None, "source_span": span(bad, 2, 1, 2, 1)},
            {"code": "E0202", "source_span": span(bad, 2, 21, 2, 21)},
        ])

    def test_rejects_verification_of_changed_code(self):
        guide = self.root / GUIDE
        text = guide.read_text(encoding="utf-8")
        guide.write_text(text.replace("200", '"x"'), encoding="utf-8")
        run = subprocess.run

        def edit_before_verifying(command, **kwargs):
            if str(guide) in command:
                guide.write_text(text, encoding="utf-8")
                result = run(command, **kwargs)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                report, = json.loads(result.stdout)["examples"]
                self.assertEqual(report["status"], "passed")
                return result
            return run(command, **kwargs)

        with patch("doc.bdoc.doctests.subprocess.run", side_effect=edit_before_verifying):
            with self.assertRaisesRegex(BundleError, "doctest code changed after extraction"):
                build_bundle(self.document, self.root, verify=True)

    def test_rejects_invalid_doctest_package_roots(self):
        (self.root / "outside").symlink_to(self.scratch, target_is_directory=True)
        for root, message in (("../alpha", "invalid relative source path"),
                              ("outside", "escapes checkout"),
                              ("guides", "must contain keel.mod")):
            with self.subTest(root=root), self.assertRaisesRegex(BundleError, message):
                self.document["doctest_files"] = [{"path": GUIDE, "package_root": root}]
                build_bundle(self.document, self.root)
        self.document["doctest_files"] = [
            {"path": GUIDE, "package_root": root} for root in ("alpha", "beta")
        ]
        with self.assertRaisesRegex(BundleError, "conflicting doctest package roots"):
            build_bundle(self.document, self.root)

    def test_example_owner_overlap_priority(self):
        path = "overlap.md"
        ranges = doc_ranges([
            {"id": "outer", "doc_span": span(path, 1, 1, 11, 1)},
            {"id": "wide", "doc_span": span(path, 2, 2, 8, 1)},
            {"id": "second", "doc_span": span(path, 2, 2, 6, 1)},
            {"id": "first", "doc_span": span(path, 2, 2, 6, 1)},
            {"id": "later_column", "doc_span": span(path, 2, 3, 6, 1)},
            {"id": "latest", "doc_span": span(path, 3, 1, 4, 1)},
        ])
        for example, owner in [
            (span(path, 3, 1, 4, 1), "latest"),
            (span(path, 3, 1, 5, 1), "later_column"),
            (span(path, 2, 2, 6, 1), "first"),
            (span(path, 2, 2, 6, 2), "wide"),
            (span(path, 3, 1, 9, 1), "outer"),
            (span(path, 3, 1, 12, 1), None),
            (span("other.md", 3, 1, 4, 1), None),
        ]:
            with self.subTest(example=example):
                self.assertEqual(example_owner(example, ranges), owner)

    def test_many_disjoint_examples_roundtrip(self):
        count = 10_000
        path = "disjoint.md"
        (self.root / path).write_text("```keel,no_run\nassert(true)\n```\n" * count, encoding="utf-8")
        symbols = [
            {"name": f"item_{index:05d}", "kind": "fn",
             "source_span": span(path, 4 + 3 * index, 1, 4 + 3 * index, 1),
             "doc_span": span(path, 1 + 3 * index, 1, 3 + 3 * index, 4)}
            for index in range(count)
        ]
        document = {"packages": [{"name": "scale", "modules": [{"name": "core", "symbols": symbols}]}]}
        span_reads = 0

        def bounded_positions(span):
            nonlocal span_reads
            span_reads += 1
            self.assertLessEqual(span_reads, 30 * count, "example ownership repeatedly scans documentation spans")
            return positions(span)

        with patch("doc.bdoc.schema.positions", new=bounded_positions):
            bundle = Bundle.from_bytes(build_bundle(document, self.root).to_bytes())
        self.assertEqual([example["symbol_id"] for example in bundle.examples()],
                         [f"symbol:fn:scale/core/{symbol['name']}" for symbol in symbols])

    def test_corrupt_or_truncated_archive(self):
        data = build_bundle(self.document, self.root).to_bytes()
        for malformed in (b"", data[:40], data[:-1], data[:-10], data + b" ",
                          b"\xff" + data[1:], data.replace(b"Alpha package.", b"alpha package."),
                          data.replace(b'"schema":', b'"schema":"other","schema":')):
            with self.subTest(sample=malformed[:40]), self.assertRaises(BundleError):
                Bundle.from_bytes(malformed)
        with patch("doc.bdoc.bundle.MAX_BYTES", 16):
            with self.assertRaisesRegex(BundleError, "byte length"):
                Bundle.from_bytes(data)
            path = self.scratch / "oversized.bdoc"
            path.write_bytes(data)
            with self.assertRaisesRegex(BundleError, "exceeds"):
                Bundle.load(path)

        archive = self.scratch / "truncated.bdoc"
        archive.write_bytes(data[:-10])
        result = cli("--bundle", archive, "--query", ANSWER)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"invalid UTF-8 JSON", result.stderr)

    def test_rejects_malformed_schema_with_valid_checksum(self):
        data = build_bundle(self.document, self.root).to_bytes()
        mutations = [
            ("symbols", "id", "symbol:fn:wrong/package/answer", "invalid symbol ID"),
            ("symbols", "source_span", span("../outside", 1, 1, 1, 2), "invalid relative source path"),
            ("symbols", "source_span", span(ALPHA, 1, True, 1, 2), "out of bounds"),
            ("symbols", "source_span", span(ALPHA, 1, 1, 1, 2**31), "out of bounds"),
            ("symbols", "source_span", span(ALPHA, 3, 1, 2, 1), "ends before"),
            ("symbols", "source_span", span(ALPHA, 1, 1, 1, 2) | {"extra": 1}, "invalid fields"),
            ("references", "target_id", "symbol:fn:missing/mod/target", "unknown ID"),
            ("examples", "symbol_id", RESPONSE, "invalid example owner"),
            ("examples", "result", {"status": "unknown", "diagnostics": []}, "invalid doctest result"),
        ]
        for table, field, value, message in mutations:
            with self.subTest(table=table, field=field, value=value):
                envelope = json.loads(data)
                envelope["payload"][table][0][field] = value
                envelope["sha256"] = sha256(encode_json(envelope["payload"])).hexdigest()
                with self.assertRaisesRegex(BundleError, message):
                    Bundle.from_bytes(encode_json(envelope))

    def test_source_paths_and_utf8_bounds(self):
        outside = self.scratch / "outside.keel"
        outside.write_text("package outside\n", encoding="utf-8")
        (self.root / "escape.keel").symlink_to(outside)
        answer = self.document["packages"][0]["modules"][0]["symbols"][0]
        for path in ("", "../outside.keel", "alpha/../outside.keel", "alpha/./src/lib.keel",
                     "alpha//src/lib.keel", "C:/src/lib.keel", "alpha\\src\\lib.keel", "a\0.keel",
                     str(outside), "escape.keel"):
            with self.subTest(path=path), self.assertRaises(BundleError):
                answer["source_span"] = span(path, 1, 1, 1, 2)
                build_bundle(self.document, self.root)
        for bad_span in (span(ALPHA, 200, 1, 200, 1), span(ALPHA, 1, 900, 1, 900),
                         span(ALPHA, 3, 6, 3, 7)):
            with self.subTest(span=bad_span), self.assertRaises(BundleError):
                answer["source_span"] = bad_span
                build_bundle(self.document, self.root)


if __name__ == "__main__":
    unittest.main()
