"""Regression tests for LSP multiline semantic tokens, indexed batch queries, and dep-graph pruning."""

import json
import os
import queue
import threading
import time
import weakref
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



class _LspFrameReader:
    """Cross-platform (Windows + POSIX) LSP frame reader backed by a daemon thread and Queue."""

    def __init__(self, stdout):
        self._stdout = stdout
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="lsp-frame-reader", daemon=True)
        self._thread.start()

    def _run(self):
        try:
            while True:
                header = b""
                while b"\r\n\r\n" not in header:
                    ch = self._stdout.read(1)
                    if not ch:
                        self._queue.put(("eof_header", header))
                        return
                    header += ch
                length = None
                for line in header.decode("ascii").split("\r\n"):
                    if line.lower().startswith("content-length:"):
                        length = int(line.split(":", 1)[1].strip())
                if length is None:
                    self._queue.put(("error", ValueError(f"Missing Content-Length header: {header!r}")))
                    return
                body = b""
                while len(body) < length:
                    chunk = self._stdout.read(length - len(body))
                    if not chunk:
                        self._queue.put(("eof_body", (len(body), length)))
                        return
                    body += chunk
                self._queue.put(("frame", json.loads(body.decode("utf-8"))))
        except Exception as exc:
            self._queue.put(("error", exc))

    def read_frame(self, timeout=30.0):
        deadline = time.monotonic() + timeout
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Timed out waiting for LSP frame after {timeout}s")
        try:
            kind, payload = self._queue.get(timeout=rem)
        except queue.Empty:
            raise TimeoutError(f"Timed out waiting for LSP frame after {timeout}s") from None
        if kind == "frame":
            return payload
        if kind == "eof_header":
            raise EOFError(f"Unexpected EOF reading LSP header; partial={payload!r}")
        if kind == "eof_body":
            got, expected = payload
            raise EOFError(f"Unexpected EOF reading LSP body ({got}/{expected})")
        raise payload


_LSP_READERS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _read_lsp_frame(proc, timeout=30.0):
    reader = _LSP_READERS.get(proc)
    if reader is None:
        reader = _LspFrameReader(proc.stdout)
        _LSP_READERS[proc] = reader
    return reader.read_frame(timeout=timeout)


def _send_lsp(proc, frame: bytes):
    proc.stdin.write(frame)
    proc.stdin.flush()


def _cold_open_diagnostics(directory, docs):
    """Run a fresh cold LSP session and return {uri: diagnostics} for all open docs."""
    session = lsp_frame("initialize", request_id=1, params={}) + lsp_frame("initialized", params={})
    for uri, version, text in docs:
        session += lsp_frame("textDocument/didOpen", params={
            "textDocument": {"uri": uri, "version": version, "languageId": "kova", "text": text}
        })
    session += lsp_frame("shutdown", request_id=2) + lsp_frame("exit")
    result = subprocess.run([COMPILER, "lsp"], input=session, cwd=directory,
                            capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr.decode("utf-8")[-8000:]
    latest = {}
    for msg in lsp_responses(result.stdout):
        if msg.get("method") == "textDocument/publishDiagnostics":
            params = msg["params"]
            latest[params["uri"]] = params["diagnostics"]
    return latest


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
                + lsp_frame("textDocument/didChange", params={
                    "textDocument": {"uri": f_helper.as_uri(), "version": 3},
                    "contentChanges": [{"text": helper_src}],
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
            # - didChange on helper (body-only, graph clean) -> ONLY 2 publishes (helper v2 + main v1 with E0202)
            # - didChange reverting helper to -> i64 -> ONLY 2 publishes (helper v3 + main v1 recovered to [])
            tail = publishes[10:]
            self.assertEqual(len(tail), 6, tail)
            self.assertEqual((tail[0]["uri"], tail[0]["version"]), (f_ind1.as_uri(), 2))
            self.assertEqual((tail[1]["uri"], tail[1]["version"]), (f_ind1.as_uri(), 2))
            self.assertEqual(
                sorted(p["uri"] for p in tail[2:4]),
                sorted([f_helper.as_uri(), f_main.as_uri()]),
            )
            helper_diag_v2 = [p for p in tail[2:4] if p["uri"] == f_helper.as_uri()][0]
            self.assertEqual(helper_diag_v2["version"], 2)
            self.assertEqual(helper_diag_v2["diagnostics"], [])
            main_diag = [p for p in tail[2:4] if p["uri"] == f_main.as_uri()][0]
            self.assertEqual(
                [diag.get("code") for diag in main_diag["diagnostics"]],
                ["E0202"],
                main_diag,
            )
            self.assertEqual(
                sorted(p["uri"] for p in tail[4:6]),
                sorted([f_helper.as_uri(), f_main.as_uri()]),
            )
            helper_diag_v3 = [p for p in tail[4:6] if p["uri"] == f_helper.as_uri()][0]
            self.assertEqual(helper_diag_v3["version"], 3)
            self.assertEqual(helper_diag_v3["diagnostics"], [])
            main_diag_recovered = [p for p in tail[4:6] if p["uri"] == f_main.as_uri()][0]
            self.assertEqual(main_diag_recovered["diagnostics"], [], main_diag_recovered)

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


    def test_symlink_retarget_and_delete_didchange_didclose_cold_warm_equivalence(self):
        if not hasattr(os, "symlink"):
            self.skipTest("os.symlink not available")
        v1_src = "package demo\nfn main() -> i64 { return 1 }\n"
        v2_err_src = "package demo\nimport nonexistent_symlink_dep\nfn main() -> i64 { return 0 }\n"
        for mode in ("retarget", "delete"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix=f"kova-lsp-symlink-{mode}-") as directory:
                d = Path(directory)
                target_a = d / "target_a.kova"
                target_b = d / "target_b.kova"
                link = d / "link.kova"
                target_a.write_text(v1_src, encoding="utf-8")
                target_b.write_text("package demo\nfn main() -> i64 { return 2 }\n", encoding="utf-8")
                try:
                    os.symlink(target_a, link)
                except (OSError, NotImplementedError) as exc:
                    self.skipTest(f"symlink creation unavailable: {exc}")
                link_uri = link.as_uri()

                proc = subprocess.Popen(
                    [COMPILER, "lsp"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=directory,
                )
                try:
                    _send_lsp(proc, lsp_frame("initialize", request_id=1, params={}))
                    init_reply = _read_lsp_frame(proc)
                    self.assertEqual(init_reply.get("id"), 1)
                    _send_lsp(proc, lsp_frame("initialized", params={}))
                    _send_lsp(proc, lsp_frame("textDocument/didOpen", params={
                        "textDocument": {"uri": link_uri, "version": 1, "languageId": "kova", "text": v1_src}
                    }))
                    open_pub = _read_lsp_frame(proc)
                    self.assertEqual(open_pub.get("method"), "textDocument/publishDiagnostics")
                    self.assertEqual(open_pub["params"]["uri"], link_uri)
                    self.assertEqual(open_pub["params"]["version"], 1)
                    self.assertEqual(open_pub["params"]["diagnostics"], [])

                    # Mutate the symlink while the document remains open
                    link.unlink()
                    if mode == "retarget":
                        os.symlink(target_b, link)

                    _send_lsp(proc, lsp_frame("textDocument/didChange", params={
                        "textDocument": {"uri": link_uri, "version": 2},
                        "contentChanges": [{"text": v2_err_src}],
                    }))
                    change_pub = _read_lsp_frame(proc)
                    self.assertEqual(change_pub.get("method"), "textDocument/publishDiagnostics")
                    self.assertEqual(change_pub["params"]["uri"], link_uri)
                    self.assertEqual(change_pub["params"]["version"], 2)
                    warm_diags = change_pub["params"]["diagnostics"]
                    self.assertTrue(
                        any(diag.get("code") == "E0151" for diag in warm_diags),
                        f"expected E0151 after symlink {mode} didChange, got: {warm_diags}",
                    )

                    # Cold vs Warm strict equivalence on identical post-mutation state
                    cold_map = _cold_open_diagnostics(directory, [(link_uri, 2, v2_err_src)])
                    self.assertEqual(warm_diags, cold_map[link_uri])

                    # didClose must still match the open document and clear diagnostics to []
                    _send_lsp(proc, lsp_frame("textDocument/didClose", params={
                        "textDocument": {"uri": link_uri}
                    }))
                    close_pub = _read_lsp_frame(proc)
                    self.assertEqual(close_pub.get("method"), "textDocument/publishDiagnostics")
                    self.assertEqual(close_pub["params"]["uri"], link_uri)
                    self.assertEqual(close_pub["params"]["diagnostics"], [])

                    _send_lsp(proc, lsp_frame("shutdown", request_id=2))
                    shut_reply = _read_lsp_frame(proc)
                    self.assertEqual(shut_reply.get("id"), 2)
                    _send_lsp(proc, lsp_frame("exit"))
                    rc = proc.wait(timeout=30)
                    stderr = proc.stderr.read().decode("utf-8", errors="replace")
                    self.assertEqual(rc, 0, stderr[-8000:])
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=10)
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            pipe.close()

    def test_unopened_file_semantic_query_preserves_diag_broadcast_and_clears_e0151_cold_warm_equivalence(self):
        ind_v1 = "package ind\nfn a() -> i64 { return 1 }\n"
        ind_v2 = "package ind\nfn a() -> i64 { return 2 }\n"
        ind_v3 = "package ind\nfn a() -> i64 { return 3 }\n"
        main_src = "package app\nimport helper\nfn main() -> i64 { return val() }\n"
        helper_src = "package helper\npub fn val() -> i64 { return 42 }\n"

        with tempfile.TemporaryDirectory(prefix="kova-lsp-unopened-query-diag-") as directory:
            d = Path(directory)
            f_ind = d / "ind.kova"
            f_main = d / "main.kova"
            f_helper = d / "helper.kova"
            f_ind.write_text(ind_v1, encoding="utf-8")
            f_main.write_text(main_src, encoding="utf-8")
            ind_uri = f_ind.as_uri()
            main_uri = f_main.as_uri()
            helper_uri = f_helper.as_uri()

            proc = subprocess.Popen(
                [COMPILER, "lsp"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=directory,
            )
            try:
                _send_lsp(proc, lsp_frame("initialize", request_id=1, params={}))
                self.assertEqual(_read_lsp_frame(proc).get("id"), 1)
                _send_lsp(proc, lsp_frame("initialized", params={}))

                # Open ind.kova -> 1 publish
                _send_lsp(proc, lsp_frame("textDocument/didOpen", params={
                    "textDocument": {"uri": ind_uri, "version": 1, "languageId": "kova", "text": ind_v1}
                }))
                pub_ind = _read_lsp_frame(proc)["params"]
                self.assertEqual(pub_ind["uri"], ind_uri)
                self.assertEqual(pub_ind["diagnostics"], [])

                # Open main.kova while helper.kova is absent -> 2 publishes, main has E0151
                _send_lsp(proc, lsp_frame("textDocument/didOpen", params={
                    "textDocument": {"uri": main_uri, "version": 1, "languageId": "kova", "text": main_src}
                }))
                open_pubs = [_read_lsp_frame(proc)["params"], _read_lsp_frame(proc)["params"]]
                open_by_uri = {p["uri"]: p["diagnostics"] for p in open_pubs}
                self.assertEqual(open_by_uri[ind_uri], [])
                self.assertTrue(
                    any(diag.get("code") == "E0151" for diag in open_by_uri[main_uri]),
                    f"expected E0151 before helper.kova exists, got: {open_by_uri[main_uri]}",
                )

                # Create helper.kova on disk (unopened) and issue a semantic query on it.
                # This rebuilds the package graph in QueryDb without broadcasting diagnostics.
                f_helper.write_text(helper_src, encoding="utf-8")
                _send_lsp(proc, lsp_frame("textDocument/hover", request_id=2, params={
                    "textDocument": {"uri": helper_uri},
                    "position": {"line": 1, "character": 8},
                }))
                hover_reply = _read_lsp_frame(proc)
                self.assertEqual(hover_reply.get("id"), 2)
                self.assertNotIn("error", hover_reply)

                # Body-only edit on unrelated ind.kova MUST NOT prune main.kova because
                # diagnostic broadcast state is still dirty after the unopened-file graph rebuild.
                _send_lsp(proc, lsp_frame("textDocument/didChange", params={
                    "textDocument": {"uri": ind_uri, "version": 2},
                    "contentChanges": [{"text": ind_v2}],
                }))
                after_pubs = [_read_lsp_frame(proc)["params"], _read_lsp_frame(proc)["params"]]
                after_by_uri = {p["uri"]: p["diagnostics"] for p in after_pubs}
                self.assertEqual(sorted(after_by_uri.keys()), sorted([ind_uri, main_uri]))
                self.assertEqual(after_by_uri[ind_uri], [])
                self.assertEqual(after_by_uri[main_uri], [])

                # Cold vs Warm strict equivalence for every open document
                cold_map = _cold_open_diagnostics(directory, [
                    (ind_uri, 2, ind_v2),
                    (main_uri, 1, main_src),
                ])
                self.assertEqual(after_by_uri, cold_map)

                # Subsequent body-only edit on ind.kova resumes pruning (only 1 publish before shutdown reply)
                _send_lsp(proc, lsp_frame("textDocument/didChange", params={
                    "textDocument": {"uri": ind_uri, "version": 3},
                    "contentChanges": [{"text": ind_v3}],
                }))
                _send_lsp(proc, lsp_frame("shutdown", request_id=3))
                pruned_pub = _read_lsp_frame(proc)
                self.assertEqual(pruned_pub.get("method"), "textDocument/publishDiagnostics")
                self.assertEqual(pruned_pub["params"]["uri"], ind_uri)
                self.assertEqual(pruned_pub["params"]["version"], 3)
                self.assertEqual(pruned_pub["params"]["diagnostics"], [])
                shut_reply = _read_lsp_frame(proc)
                self.assertEqual(shut_reply.get("id"), 3)

                _send_lsp(proc, lsp_frame("exit"))
                rc = proc.wait(timeout=30)
                stderr = proc.stderr.read().decode("utf-8", errors="replace")
                self.assertEqual(rc, 0, stderr[-8000:])
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()

    def test_equal_length_multibyte_utf16_didchange_cold_warm_equivalence(self):
        # All 4 versions have identical UTF-8 byte length; v1 -> v2 swaps 7 ASCII bytes
        # for Chinese (3B / 1 UTF-16 unit) + emoji surrogate pair (4B / 2 UTF-16 units),
        # while v2 -> v3 preserves both UTF-8 byte length and UTF-16 code-unit length.
        v1_src = "package demo\nfn main() -> i64 { /* aaaaaaa */ return 1     }\n"
        v2_src = "package demo\nfn main() -> i64 { /* 中😀 */ return \"bad\" }\n"
        v3_src = "package demo\nfn main() -> i64 { /* 文🚀 */  return \"no\" }\n"
        v4_src = "package demo\nfn main() -> i64 { /* 文🚀 */ return 0     }\n"
        self.assertEqual(len(v1_src.encode("utf-8")), len(v2_src.encode("utf-8")))
        self.assertEqual(len(v2_src.encode("utf-8")), len(v3_src.encode("utf-8")))
        self.assertEqual(len(v3_src.encode("utf-8")), len(v4_src.encode("utf-8")))
        self.assertEqual(len(v2_src.encode("utf-16-le")), len(v3_src.encode("utf-16-le")))

        with tempfile.TemporaryDirectory(prefix="kova-lsp-utf16-eqlen-") as directory:
            f_main = Path(directory) / "main.kova"
            f_main.write_text(v1_src, encoding="utf-8")
            main_uri = f_main.as_uri()

            proc = subprocess.Popen(
                [COMPILER, "lsp"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=directory,
            )
            try:
                _send_lsp(proc, lsp_frame("initialize", request_id=1, params={}))
                self.assertEqual(_read_lsp_frame(proc).get("id"), 1)
                _send_lsp(proc, lsp_frame("initialized", params={}))

                _send_lsp(proc, lsp_frame("textDocument/didOpen", params={
                    "textDocument": {"uri": main_uri, "version": 1, "languageId": "kova", "text": v1_src}
                }))
                pub1 = _read_lsp_frame(proc)["params"]
                self.assertEqual((pub1["uri"], pub1["version"]), (main_uri, 1))
                self.assertEqual(pub1["diagnostics"], [])

                _send_lsp(proc, lsp_frame("textDocument/didChange", params={
                    "textDocument": {"uri": main_uri, "version": 2},
                    "contentChanges": [{"text": v2_src}],
                }))
                pub2 = _read_lsp_frame(proc)["params"]
                self.assertEqual((pub2["uri"], pub2["version"]), (main_uri, 2))
                self.assertEqual([d.get("code") for d in pub2["diagnostics"]], ["E0202"], pub2)
                cold2 = _cold_open_diagnostics(directory, [(main_uri, 2, v2_src)])
                self.assertEqual(pub2["diagnostics"], cold2[main_uri])

                _send_lsp(proc, lsp_frame("textDocument/didChange", params={
                    "textDocument": {"uri": main_uri, "version": 3},
                    "contentChanges": [{"text": v3_src}],
                }))
                pub3 = _read_lsp_frame(proc)["params"]
                self.assertEqual((pub3["uri"], pub3["version"]), (main_uri, 3))
                self.assertEqual([d.get("code") for d in pub3["diagnostics"]], ["E0202"], pub3)
                self.assertEqual(
                    pub3["diagnostics"][0]["range"]["start"]["character"],
                    pub2["diagnostics"][0]["range"]["start"]["character"] + 1,
                )
                cold3 = _cold_open_diagnostics(directory, [(main_uri, 3, v3_src)])
                self.assertEqual(pub3["diagnostics"], cold3[main_uri])

                _send_lsp(proc, lsp_frame("textDocument/didChange", params={
                    "textDocument": {"uri": main_uri, "version": 4},
                    "contentChanges": [{"text": v4_src}],
                }))
                pub4 = _read_lsp_frame(proc)["params"]
                self.assertEqual((pub4["uri"], pub4["version"]), (main_uri, 4))
                self.assertEqual(pub4["diagnostics"], [])
                cold4 = _cold_open_diagnostics(directory, [(main_uri, 4, v4_src)])
                self.assertEqual(pub4["diagnostics"], cold4[main_uri])

                _send_lsp(proc, lsp_frame("shutdown", request_id=2))
                self.assertEqual(_read_lsp_frame(proc).get("id"), 2)
                _send_lsp(proc, lsp_frame("exit"))
                rc = proc.wait(timeout=30)
                stderr = proc.stderr.read().decode("utf-8", errors="replace")
                self.assertEqual(rc, 0, stderr[-8000:])
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()

if __name__ == "__main__":
    unittest.main()
