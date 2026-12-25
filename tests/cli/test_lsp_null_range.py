"""Regression tests for LSP didChange with explicit range: null."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


def run_lsp(session: bytes, cwd: str) -> list[dict]:
    result = subprocess.run(
        [COMPILER, "lsp"],
        input=session,
        cwd=cwd,
        capture_output=True,
        timeout=180,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"kova lsp exited with {result.returncode}:\n"
            f"{result.stderr.decode(errors='replace')[-12000:]}"
        )
    return list(lsp_responses(result.stdout))


class LspNullRangeTest(unittest.TestCase):
    def test_null_range_replaces_full_document_and_updates_semantics(self):
        old_text = "fn main() -> i64 { missing }\n"
        new_text = (
            "/// Returns the answer.\n"
            "fn answer() -> i64 { 42 }\n"
            "fn main() -> i64 { answer() }\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-null-range-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(old_text.encode("utf-8"))
            document = {"uri": path.as_uri()}

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **document,
                            "version": 1,
                            "languageId": "kova",
                            "text": old_text,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [{"range": None, "text": new_text}],
                    },
                )
                + lsp_frame(
                    "textDocument/hover",
                    request_id=2,
                    params={
                        "textDocument": document,
                        "position": {"line": 2, "character": 19},
                    },
                )
                + lsp_frame("shutdown", request_id=3)
                + lsp_frame("exit")
            )

            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
            ]
            self.assertEqual([p["version"] for p in publishes], [1, 2])
            self.assertGreater(len(publishes[0]["diagnostics"]), 0)
            self.assertEqual(publishes[1]["diagnostics"], [])

            hover = next(m for m in messages if m.get("id") == 2)
            markup = hover["result"]["contents"]["value"]
            self.assertIn("fn answer() -> i64", markup)
            self.assertIn("Returns the answer.", markup)

    def test_missing_range_matches_null_range_full_replacement(self):
        old_text = "fn main() -> i64 { missing }\n"
        new_text = (
            "/// Returns the answer.\n"
            "fn answer() -> i64 { 42 }\n"
            "fn main() -> i64 { answer() }\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-missing-range-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(old_text.encode("utf-8"))
            document = {"uri": path.as_uri()}

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **document,
                            "version": 1,
                            "languageId": "kova",
                            "text": old_text,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [{"text": new_text}],
                    },
                )
                + lsp_frame(
                    "textDocument/hover",
                    request_id=2,
                    params={
                        "textDocument": document,
                        "position": {"line": 2, "character": 19},
                    },
                )
                + lsp_frame("shutdown", request_id=3)
                + lsp_frame("exit")
            )

            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
            ]
            self.assertEqual([p["version"] for p in publishes], [1, 2])
            self.assertGreater(len(publishes[0]["diagnostics"]), 0)
            self.assertEqual(publishes[1]["diagnostics"], [])

            hover = next(m for m in messages if m.get("id") == 2)
            markup = hover["result"]["contents"]["value"]
            self.assertIn("fn answer() -> i64", markup)
            self.assertIn("Returns the answer.", markup)

    def test_multiple_changes_with_null_range_preserve_order_and_version_check(self):
        old_text = "fn main() -> i64 { 0 }\n"
        replaced_text = "fn answer() -> i64 { 1 }\nfn main() -> i64 { missing }\n"
        with tempfile.TemporaryDirectory(prefix="kova-lsp-null-order-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(old_text.encode("utf-8"))
            document = {"uri": path.as_uri()}

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **document,
                            "version": 1,
                            "languageId": "kova",
                            "text": old_text,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {"range": None, "text": replaced_text},
                            {
                                "range": {
                                    "start": {"line": 1, "character": 19},
                                    "end": {"line": 1, "character": 26},
                                },
                                "text": "answer()",
                            },
                        ],
                    },
                )
                # Stale version must be ignored even when range is null.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {"range": None, "text": "fn main() -> i64 { broken }\n"}
                        ],
                    },
                )
                + lsp_frame(
                    "textDocument/hover",
                    request_id=2,
                    params={
                        "textDocument": document,
                        "position": {"line": 1, "character": 19},
                    },
                )
                + lsp_frame("shutdown", request_id=3)
                + lsp_frame("exit")
            )

            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
            ]
            self.assertEqual([p["version"] for p in publishes], [1, 2])
            self.assertEqual(publishes[1]["diagnostics"], [])

            hover = next(m for m in messages if m.get("id") == 2)
            self.assertIn("fn answer() -> i64", hover["result"]["contents"]["value"])

    def test_invalid_range_object_is_rejected_without_updating_document(self):
        initial_text = (
            "/// Initial helper.\n"
            "fn initial_fn() -> i64 { 1 }\n"
            "fn main() -> i64 { initial_fn() }\n"
        )
        updated_text = (
            "/// Replaced helper.\n"
            "fn replaced_fn() -> i64 { 2 }\n"
            "fn main() -> i64 { replaced_fn() }\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-invalid-range-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(initial_text.encode("utf-8"))
            document = {"uri": path.as_uri()}

            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **document,
                            "version": 1,
                            "languageId": "kova",
                            "text": initial_text,
                        }
                    },
                )
                # Invalid non-empty range object missing end/character fields.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {
                                "range": {"start": {"line": 0}},
                                "text": "fn main() -> i64 { broken }\n",
                            }
                        ],
                    },
                )
                # Invalid non-empty range object with reversed bounds.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {
                                "range": {
                                    "start": {"line": 2, "character": 0},
                                    "end": {"line": 1, "character": 0},
                                },
                                "text": "fn main() -> i64 { broken }\n",
                            }
                        ],
                    },
                )
                # Empty object range is also invalid.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {
                                "range": {},
                                "text": "fn main() -> i64 { broken }\n",
                            }
                        ],
                    },
                )
                # Hover must still reflect the original document.
                + lsp_frame(
                    "textDocument/hover",
                    request_id=2,
                    params={
                        "textDocument": document,
                        "position": {"line": 2, "character": 19},
                    },
                )
                # A subsequent valid null-range didChange at version 2 must succeed,
                # proving the rejected changes did not advance document version.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [{"range": None, "text": updated_text}],
                    },
                )
                + lsp_frame(
                    "textDocument/hover",
                    request_id=3,
                    params={
                        "textDocument": document,
                        "position": {"line": 2, "character": 19},
                    },
                )
                + lsp_frame("shutdown", request_id=4)
                + lsp_frame("exit")
            )

            messages = run_lsp(session, directory)
            publishes = [
                m["params"]
                for m in messages
                if m.get("method") == "textDocument/publishDiagnostics"
            ]
            self.assertEqual([p["version"] for p in publishes], [1, 2])
            self.assertEqual(publishes[0]["diagnostics"], [])
            self.assertEqual(publishes[1]["diagnostics"], [])

            hover_before = next(m for m in messages if m.get("id") == 2)
            self.assertIn("fn initial_fn() -> i64", hover_before["result"]["contents"]["value"])
            self.assertIn("Initial helper.", hover_before["result"]["contents"]["value"])

            hover_after = next(m for m in messages if m.get("id") == 3)
            self.assertIn("fn replaced_fn() -> i64", hover_after["result"]["contents"]["value"])
            self.assertIn("Replaced helper.", hover_after["result"]["contents"]["value"])


if __name__ == "__main__":
    unittest.main()
