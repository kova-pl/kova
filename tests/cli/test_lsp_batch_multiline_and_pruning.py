"""Regression tests for LSP multiline semantic tokens, indexed batch queries, and dep-graph pruning."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


def _decode_semantic_tokens(data):
    assert len(data) % 5 == 0
    tokens = []
    line = 0
    col = 0
    for i in range(0, len(data), 5):
        dl, dc, size, kind, flags = data[i:i + 5]
        line += dl
        col = dc if dl else col + dc
        tokens.append((line, col, size, kind, flags))
    return tokens


class LspBatchMultilineAndPruningTests(unittest.TestCase):
    def test_multiline_block_comment_emits_all_non_empty_lines_with_crlf_and_unicode(self):
        source = (
            "fn main() -> i64 {\r\n"
            "    /* line 1 中文😀\r\n"
            "\r\n"
            "       line 3 */\r\n"
            "    return 0\r\n"
            "}\r\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-multiline-comment-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(source.encode("utf-8"))
            doc = {"uri": path.as_uri()}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={
                    "textDocument": {**doc, "version": 1, "languageId": "kova", "text": source}
                })
                + lsp_frame("textDocument/semanticTokens/full", request_id=2, params={"textDocument": doc})
                + lsp_frame("shutdown", request_id=3)
                + lsp_frame("exit")
            )
            result = subprocess.run([COMPILER, "lsp"], input=session, cwd=directory,
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8")[-8000:])
            reply, = [m for m in lsp_responses(result.stdout) if m.get("id") == 2]
            decoded = _decode_semantic_tokens(reply["result"]["data"])
            self.assertEqual(decoded, [
                (0, 0, 2, 10, 0),   # fn
                (0, 3, 4, 5, 1),    # main
                (0, 10, 2, 14, 0),  # ->
                (1, 4, 14, 13, 0),  # /* line 1 中文😀 (10 ASCII + 2 BMP + 2 UTF-16)
                # line 2 is empty -> skipped (no 0-length token)
                (3, 0, 16, 13, 0),  #        line 3 */
                (4, 4, 6, 10, 0),   # return
                (4, 11, 1, 12, 0),  # 0
            ])

    def test_outline_inlay_and_references_exact_positions_with_line_index(self):
        demo_source = (
            "package demo\n"
            "pub struct Point {\n"
            "    pub x: i64,\n"
            "    pub y: i64,\n"
            "}\n"
            "impl Point {\n"
            "    pub fn sum(self) -> i64 { return self.x + self.y }\n"
            "}\n"
            "enum Color { Red, Blue }\n"
            "fn run() -> i64 {\n"
            "    let p = Point { x: 1, y: 2 }\n"
            "    let total = p.sum()\n"
            "    return total\n"
            "}\n"
        )
        caller_source = (
            "package caller\n"
            "import demo\n"
            "fn compute_total() -> i64 {\n"
            "    let a = Point { x: 3, y: 4 }\n"
            "    let b = Point { x: 5, y: 6 }\n"
            "    return a.sum() + b.sum()\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory(prefix="kova-lsp-batch-index-") as directory:
            demo_path = Path(directory) / "demo.kova"
            caller_path = Path(directory) / "caller.kova"
            demo_path.write_text(demo_source, encoding="utf-8")
            caller_path.write_text(caller_source, encoding="utf-8")
            demo_doc = {"uri": demo_path.as_uri()}
            caller_doc = {"uri": caller_path.as_uri()}
            point_pos = {"line": 1, "character": 11}
            session = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={
                    "textDocument": {**demo_doc, "version": 1, "languageId": "kova", "text": demo_source}
                })
                + lsp_frame("textDocument/didOpen", params={
                    "textDocument": {**caller_doc, "version": 1, "languageId": "kova", "text": caller_source}
                })
                + lsp_frame("textDocument/documentSymbol", request_id=2, params={"textDocument": demo_doc})
                + lsp_frame("textDocument/inlayHint", request_id=3, params={
                    "textDocument": demo_doc,
                    "range": {"start": {"line": 0, "character": 0}, "end": {"line": 14, "character": 0}},
                })
                + lsp_frame("workspace/symbol", request_id=4, params={"query": "Point"})
                + lsp_frame("textDocument/references", request_id=5, params={
                    "textDocument": demo_doc,
                    "position": point_pos,
                    "context": {"includeDeclaration": True},
                })
                + lsp_frame("textDocument/rename", request_id=6, params={
                    "textDocument": demo_doc,
                    "position": point_pos,
                    "newName": "Vec2",
                })
                + lsp_frame("shutdown", request_id=7)
                + lsp_frame("exit")
            )
            result = subprocess.run([COMPILER, "lsp"], input=session, cwd=directory,
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8")[-8000:])
            msgs = {m.get("id"): m for m in lsp_responses(result.stdout) if "id" in m}
            outline = msgs[2]["result"]
            self.assertEqual(
                [(s["name"], [c["name"] for c in s["children"]]) for s in outline],
                [
                    ("Point", ["x", "y", "sum"]),
                    ("Color", ["Red", "Blue"]),
                    ("run", []),
                ],
            )
            # Verify exact line/character on run() selectionRange
            self.assertEqual(outline[2]["selectionRange"], {
                "start": {"line": 9, "character": 3},
                "end": {"line": 9, "character": 6},
            })
            hints = msgs[3]["result"]
            self.assertEqual(
                [(h["position"]["line"], h["position"]["character"], h["label"]) for h in hints],
                [
                    (10, 9, ": Point"),
                    (11, 13, ": i64"),
                ],
            )
            ws_syms = msgs[4]["result"]
            self.assertEqual([s["name"] for s in ws_syms], ["Point"])
            self.assertEqual(ws_syms[0]["location"]["range"], {
                "start": {"line": 1, "character": 11},
                "end": {"line": 1, "character": 16},
            })

            def _rng(line, start_col, end_col):
                return {
                    "start": {"line": line, "character": start_col},
                    "end": {"line": line, "character": end_col},
                }

            expected_demo_ranges = [
                _rng(1, 11, 16),
                _rng(5, 5, 10),
                _rng(10, 12, 17),
            ]
            expected_caller_ranges = [
                _rng(3, 12, 17),
                _rng(4, 12, 17),
            ]
            def _loc_key(loc):
                s = loc["range"]["start"]
                return (loc["uri"], s["line"], s["character"])

            def _edit_key(edit):
                s = edit["range"]["start"]
                return (s["line"], s["character"])

            expected_refs = sorted(
                [{"uri": demo_doc["uri"], "range": r} for r in expected_demo_ranges]
                + [{"uri": caller_doc["uri"], "range": r} for r in expected_caller_ranges],
                key=_loc_key,
            )
            self.assertEqual(sorted(msgs[5]["result"], key=_loc_key), expected_refs)

            actual_rename = msgs[6]["result"]
            self.assertEqual(sorted(actual_rename.keys()), ["changes"])
            actual_changes = {
                uri: sorted(edits, key=_edit_key)
                for uri, edits in actual_rename["changes"].items()
            }
            expected_changes = {
                demo_doc["uri"]: [{"range": r, "newText": "Vec2"} for r in expected_demo_ranges],
                caller_doc["uri"]: [{"range": r, "newText": "Vec2"} for r in expected_caller_ranges],
            }
            self.assertEqual(actual_changes, expected_changes)

    def test_diagnostics_pruning_skips_unrelated_packages_but_preserves_importers_and_close_e0151(self):
        with tempfile.TemporaryDirectory(prefix="kova-lsp-prune-") as directory:
            d = Path(directory)
            f_ind1 = d / "ind1.kova"
            f_ind2 = d / "ind2.kova"
            f_helper = d / "helper.kova"
            f_main = d / "main.kova"
            ind1_src = "package ind1\nfn a() -> i64 { return 1 }\n"
            ind2_src = "package ind2\nfn b() -> i64 { return 2 }\n"
            helper_src = "package helper\npub fn val() -> i64 { return 10 }\n"
            main_src = "package app\nimport helper\nfn main() -> i64 { return val() }\n"
            for p, txt in [(f_ind1, ind1_src), (f_ind2, ind2_src), (f_helper, helper_src), (f_main, main_src)]:
                p.write_text(txt, encoding="utf-8")

            # Step 1: open all 4 files, then make a body-only edit to ind1.kova
            # Step 2: make a body-only edit to helper.kova that breaks main.kova's return type
            # Step 3: didSave with text on ind1.kova (must preserve version 2)
            # Step 4: delete helper.kova on disk and didClose -> main.kova must receive E0151
            ind1_v2 = "package ind1\nfn a() -> i64 { return 42 }\n"
            helper_v2 = "package helper\npub fn val() -> String { return \"oops\" }\n"

            session1 = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {"uri": f_ind1.as_uri(), "version": 1, "languageId": "kova", "text": ind1_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {"uri": f_ind2.as_uri(), "version": 1, "languageId": "kova", "text": ind2_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {"uri": f_helper.as_uri(), "version": 1, "languageId": "kova", "text": helper_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {"uri": f_main.as_uri(), "version": 1, "languageId": "kova", "text": main_src}})
                + lsp_frame("textDocument/didChange", params={
                    "textDocument": {"uri": f_ind1.as_uri(), "version": 2},
                    "contentChanges": [{"text": ind1_v2}],
                })
                + lsp_frame("textDocument/didSave", params={
                    "textDocument": {"uri": f_ind1.as_uri()},
                    "text": ind1_v2,
                })
                + lsp_frame("textDocument/didChange", params={
                    "textDocument": {"uri": f_helper.as_uri(), "version": 2},
                    "contentChanges": [{"text": helper_v2}],
                })
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            result = subprocess.run([COMPILER, "lsp"], input=session1, cwd=directory,
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8")[-8000:])
            publishes = [
                m["params"] for m in lsp_responses(result.stdout)
                if m.get("method") == "textDocument/publishDiagnostics"
            ]
            # The 4 didOpen notifications publish 1 + 2 + 3 + 4 = 10 messages (graph dirty on each open).
            # After that:
            # - didChange on ind1 (body-only, graph clean) -> ONLY 1 publish (ind1, version 2)
            # - didSave on ind1 with text (body-only, graph clean) -> ONLY 1 publish (ind1, version 2 preserved!)
            # - didChange on helper (body-only, graph clean) -> ONLY 2 publishes (helper v2 + main v1)
            tail = publishes[10:]
            self.assertEqual(len(tail), 4, tail)
            self.assertEqual((tail[0]["uri"], tail[0]["version"]), (f_ind1.as_uri(), 2))
            self.assertEqual((tail[1]["uri"], tail[1]["version"]), (f_ind1.as_uri(), 2))
            self.assertEqual(
                sorted(p["uri"] for p in tail[2:4]),
                sorted([f_helper.as_uri(), f_main.as_uri()]),
            )
            main_diag = [p for p in tail[2:4] if p["uri"] == f_main.as_uri()][0]
            self.assertTrue(len(main_diag["diagnostics"]) >= 1, main_diag)

            # Verify didClose on unsaved overlay still broadcasts E0151 to importers
            f_helper.unlink()
            session2 = (
                lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {"uri": f_helper.as_uri(), "version": 1, "languageId": "kova", "text": helper_src}})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {"uri": f_main.as_uri(), "version": 1, "languageId": "kova", "text": main_src}})
                + lsp_frame("textDocument/didClose", params={"textDocument": {"uri": f_helper.as_uri()}})
                + lsp_frame("shutdown", request_id=2)
                + lsp_frame("exit")
            )
            result2 = subprocess.run([COMPILER, "lsp"], input=session2, cwd=directory,
                                     capture_output=True, timeout=60)
            self.assertEqual(result2.returncode, 0, result2.stderr.decode("utf-8")[-8000:])
            publishes2 = [
                m["params"] for m in lsp_responses(result2.stdout)
                if m.get("method") == "textDocument/publishDiagnostics"
            ]
            last_main = [p for p in publishes2 if p["uri"] == f_main.as_uri()][-1]
            self.assertTrue(
                any(diag.get("code") == "E0151" for diag in last_main["diagnostics"]),
                last_main,
            )


if __name__ == "__main__":
    unittest.main()
