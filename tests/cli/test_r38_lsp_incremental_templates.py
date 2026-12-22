"""Regression tests for LSP ranged incremental edits and template hole scanning (R38 PR-02)."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


def decode_semantic_tokens(data: list[int]) -> list[tuple[int, int, int, int, int]]:
    assert len(data) % 5 == 0, f"semantic token data length must be a multiple of 5, got {len(data)}"
    tokens: list[tuple[int, int, int, int, int]] = []
    line = 0
    column = 0
    for i in range(0, len(data), 5):
        delta_line, delta_column, size, kind, flags = data[i : i + 5]
        line += delta_line
        column = delta_column if delta_line else column + delta_column
        tokens.append((line, column, size, kind, flags))
    return tokens


def run_lsp(session: bytes, cwd: str) -> list[dict]:
    result = subprocess.run(
        [COMPILER, "lsp"],
        input=session,
        cwd=cwd,
        capture_output=True,
        timeout=180,
    )
    if result.returncode != 0:
        raise AssertionError(f"kova lsp exited with {result.returncode}:\n{result.stderr.decode(errors='replace')[-12000:]}")
    return list(lsp_responses(result.stdout))


class LspIncrementalAndTemplatesTest(unittest.TestCase):
    def test_ranged_changes_apply_utf16_in_order(self):
        initial = (
            'fn main() -> i64 {\r\n'
            '    let msg = "中文😀old"\r\n'
            '    let x = bad_name\r\n'
            '    return x\r\n'
            '}\r\n'
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-ranged-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(initial.encode("utf-8"))
            document = {"uri": path.as_uri()}
            # Line 1: `    let msg = "中文😀old"`
            # UTF-16 columns:
            # 0..14: `    let msg = "` (15)
            # 15: `中` (1), 16: `文` (1), 17..18: `😀` (2)
            # 19..22: `old` (3)
            # Change 1 replaces `old` with `new_val` (UTF-16 range 19..22)
            # Change 2 replaces `bad_name` on line 2 (cols 12..20) with `42`
            # Change 3 inserts ` + 1` right after `42` on line 2 (cols 14..14)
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
                            "text": initial,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {
                                "range": {
                                    "start": {"line": 1, "character": 19},
                                    "end": {"line": 1, "character": 22},
                                },
                                "text": "new_val",
                            },
                            {
                                "range": {
                                    "start": {"line": 2, "character": 12},
                                    "end": {"line": 2, "character": 20},
                                },
                                "text": "42",
                            },
                            {
                                "range": {
                                    "start": {"line": 2, "character": 14},
                                    "end": {"line": 2, "character": 14},
                                },
                                "text": " + 1",
                            },
                        ],
                    },
                )
                + lsp_frame(
                    "textDocument/semanticTokens/full",
                    request_id=2,
                    params={"textDocument": document},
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
            self.assertGreater(len(publishes[0]["diagnostics"]), 0, "initial bad_name should diagnose")
            self.assertEqual(publishes[1]["diagnostics"], [], "ranged edit should clear bad_name error")

            reply = next(m for m in messages if m.get("id") == 2)
            tokens = decode_semantic_tokens(reply["result"]["data"])
            # Line 1 string literal `"中文😀new_val"` starts at col 14, UTF-16 length = 1+1+1+2+7+1 = 13
            self.assertIn((1, 14, 13, 11, 0), tokens)
            # Line 2: `    let x = 42 + 1` -> `42` at col 12 len 2 (number=12), `+` at col 15 len 1 (op=14), `1` at col 17 len 1 (number=12)
            self.assertIn((2, 12, 2, 12, 0), tokens)
            self.assertIn((2, 15, 1, 14, 0), tokens)
            self.assertIn((2, 17, 1, 12, 0), tokens)

    def test_failed_ranged_change_preserves_text_version_and_revision(self):
        initial = "fn main() -> i64 {\n    let x = 10\n    return x\n}\n"
        with tempfile.TemporaryDirectory(prefix="kova-lsp-failed-change-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(initial.encode("utf-8"))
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
                            "text": initial,
                        }
                    },
                )
                # Failed didChange #1: valid first edit + reversed range in second edit.
                # Must roll back atomically and keep version=1 and revision unchanged.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {
                                "range": {
                                    "start": {"line": 1, "character": 12},
                                    "end": {"line": 1, "character": 14},
                                },
                                "text": "999",
                            },
                            {
                                "range": {
                                    "start": {"line": 1, "character": 5},
                                    "end": {"line": 1, "character": 2},
                                },
                                "text": "bad",
                            },
                        ],
                    },
                )
                # Failed didChange #2: negative position.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {
                                "range": {
                                    "start": {"line": -1, "character": 0},
                                    "end": {"line": 0, "character": 0},
                                },
                                "text": "bad",
                            }
                        ],
                    },
                )
                # Failed didChange #3: incomplete range object.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {
                                "range": {},
                                "text": "bad",
                            }
                        ],
                    },
                )
                + lsp_frame(
                    "textDocument/semanticTokens/full",
                    request_id=2,
                    params={"textDocument": document},
                )
                # Now send a valid didChange with version=2; it must succeed because
                # the failed attempts did not advance textDocument.version.
                + lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**document, "version": 2},
                        "contentChanges": [
                            {
                                "range": {
                                    "start": {"line": 1, "character": 12},
                                    "end": {"line": 1, "character": 14},
                                },
                                "text": "1234",
                            }
                        ],
                    },
                )
                + lsp_frame(
                    "textDocument/semanticTokens/full",
                    request_id=3,
                    params={"textDocument": document},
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
            # Only didOpen (v1) and the final valid didChange (v2) should publish diagnostics.
            self.assertEqual([p["version"] for p in publishes], [1, 2])
            self.assertEqual(publishes[0]["diagnostics"], [])
            self.assertEqual(publishes[1]["diagnostics"], [])

            tokens_before = decode_semantic_tokens(
                next(m for m in messages if m.get("id") == 2)["result"]["data"]
            )
            # Original `10` has length 2 at (1, 12), NOT `999` (length 3).
            self.assertIn((1, 12, 2, 12, 0), tokens_before)
            self.assertNotIn((1, 12, 3, 12, 0), tokens_before)

            tokens_after = decode_semantic_tokens(
                next(m for m in messages if m.get("id") == 3)["result"]["data"]
            )
            # Updated `1234` has length 4 at (1, 12).
            self.assertIn((1, 12, 4, 12, 0), tokens_after)

    def test_template_hole_semantic_tokens_and_signature_help(self):
        source = (
            'fn fmt(value: String) -> String {\n'
            '    return value\n'
            '}\n'
            '\n'
            'fn pair(label: String, count: i64) -> String {\n'
            '    return label\n'
            '}\n'
            '\n'
            'fn main() -> i64 {\n'
            '    let tail = "!"\n'
            '    let s = f"val={fmt("ok")}" + tail\n'
            '    let p = f"esc=\\"ok\\" {{raw}} {pair("a\\"b}", 7)}" + s\n'
            '    return 0\n'
            '}\n'
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-template-holes-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(source.encode("utf-8"))
            document = {"uri": path.as_uri()}

            # Line 10: `    let s = f"val={fmt("ok")}" + tail`
            #           0123456789012345678901234567890123456
            #           12..18: f"val= (len 6)
            #           19..22: fmt (len 3)
            #           22: (
            #           23..27: "ok" (len 4)
            #           27: )
            #           28: }
            #           29: " (len 1)
            #           31: + (len 1)
            #           33..37: tail (len 4)
            # Line 11: `    let p = f"esc=\"ok\" {{raw}} {pair("a\"b}", 7)}" + s`
            line11 = source.splitlines()[11]
            pair_arg1_col = line11.index('"a\\"b}"')
            pair_arg2_col = line11.index('7')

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
                            "text": source,
                        }
                    },
                )
                + lsp_frame(
                    "textDocument/semanticTokens/full",
                    request_id=2,
                    params={"textDocument": document},
                )
                + lsp_frame(
                    "textDocument/signatureHelp",
                    request_id=3,
                    params={
                        "textDocument": document,
                        "position": {"line": 10, "character": 23},
                    },
                )
                + lsp_frame(
                    "textDocument/signatureHelp",
                    request_id=4,
                    params={
                        "textDocument": document,
                        "position": {"line": 11, "character": pair_arg1_col + 1},
                    },
                )
                + lsp_frame(
                    "textDocument/signatureHelp",
                    request_id=5,
                    params={
                        "textDocument": document,
                        "position": {"line": 11, "character": pair_arg2_col},
                    },
                )
                + lsp_frame(
                    "textDocument/signatureHelp",
                    request_id=6,
                    params={
                        "textDocument": document,
                        "position": {"line": 10, "character": 28},
                    },
                )
                + lsp_frame("shutdown", request_id=7)
                + lsp_frame("exit")
            )

            messages = run_lsp(session, directory)
            tokens = decode_semantic_tokens(
                next(m for m in messages if m.get("id") == 2)["result"]["data"]
            )
            line10_tokens = [t for t in tokens if t[0] == 10]
            # Verify template segments, hole identifier/string, and trailing `+ tail` do not overrun.
            self.assertIn((10, 12, 6, 11, 0), line10_tokens)  # f"val=
            self.assertIn((10, 19, 3, 5, 0), line10_tokens)   # fmt (function)
            self.assertIn((10, 23, 4, 11, 0), line10_tokens)  # "ok" (string)
            self.assertIn((10, 29, 1, 11, 0), line10_tokens)  # closing "
            self.assertIn((10, 31, 1, 14, 0), line10_tokens)  # + (operator)
            self.assertIn((10, 33, 4, 8, 0), line10_tokens)   # tail (variable)

            line11_tokens = [t for t in tokens if t[0] == 11]
            pair_col = line11.index("pair")
            plus_col = line11.rindex("+")
            s_col = line11.rindex("s")
            self.assertIn((11, pair_col, 4, 5, 0), line11_tokens)      # pair (function)
            self.assertIn((11, pair_arg1_col, 7, 11, 0), line11_tokens) # "a\"b}" (string)
            self.assertIn((11, pair_arg2_col, 1, 12, 0), line11_tokens) # 7 (number)
            self.assertIn((11, plus_col, 1, 14, 0), line11_tokens)      # + (operator)
            self.assertIn((11, s_col, 1, 8, 0), line11_tokens)          # s (variable)

            sig_fmt = next(m for m in messages if m.get("id") == 3)["result"]
            self.assertIsNotNone(sig_fmt)
            self.assertEqual(sig_fmt["activeSignature"], 0)
            self.assertEqual(sig_fmt["activeParameter"], 0)
            self.assertIn("fmt", sig_fmt["signatures"][0]["label"])
            self.assertEqual(len(sig_fmt["signatures"][0]["parameters"]), 1)

            sig_pair_0 = next(m for m in messages if m.get("id") == 4)["result"]
            self.assertIsNotNone(sig_pair_0)
            self.assertEqual(sig_pair_0["activeParameter"], 0)
            self.assertIn("pair", sig_pair_0["signatures"][0]["label"])
            self.assertEqual(len(sig_pair_0["signatures"][0]["parameters"]), 2)

            sig_pair_1 = next(m for m in messages if m.get("id") == 5)["result"]
            self.assertIsNotNone(sig_pair_1)
            self.assertEqual(sig_pair_1["activeParameter"], 1)
            self.assertIn("pair", sig_pair_1["signatures"][0]["label"])

            sig_outside = next(m for m in messages if m.get("id") == 6)["result"]
            self.assertIsNone(sig_outside)


if __name__ == "__main__":
    unittest.main()
