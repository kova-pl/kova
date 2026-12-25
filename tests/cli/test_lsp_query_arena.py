"""Regressions for persistent LSP QueryDb arena lifetime and transitive warming."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


def lsp_frame(method: str, request_id=None, params=None) -> bytes:
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def lsp_responses(stream: bytes) -> list[dict]:
    messages = []
    offset = 0
    while offset < len(stream):
        header_end = stream.index(b"\r\n\r\n", offset)
        headers = stream[offset:header_end].decode("ascii")
        length = None
        for line in headers.split("\r\n"):
            if line.lower().startswith("content-length:"):
                length = int(line.split(":", 1)[1].strip())
        assert length is not None, f"missing Content-Length in {headers!r}"
        body_start = header_end + 4
        body_end = body_start + length
        messages.append(json.loads(stream[body_start:body_end].decode("utf-8")))
        offset = body_end
    return messages


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class LspQueryArenaTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(COMPILER.is_file(), f"Set KOVA_BIN to a Stage-1 compiler ({COMPILER})")
        directory = tempfile.TemporaryDirectory(prefix="kova-lsp-query-arena-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.env = dict(
            os.environ,
            KOVA_INSTALLED_ROOT=str(ROOT),
            KOVA_SOURCE_ROOT=str(ROOT),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_FRONTEND_CACHE="0",
        )

    def _run_lsp(self, cwd: Path, chunks: list[bytes], timeout: int = 180) -> list[dict]:
        proc = subprocess.Popen(
            [str(COMPILER), "lsp"],
            cwd=cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            stdout, stderr = proc.communicate(input=b"".join(chunks), timeout=timeout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        stderr_text = stderr.decode("utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, stderr_text[-4000:])
        return lsp_responses(stdout)

    def test_did_open_warm_then_did_change_diagnostics_hover_and_definition(self):
        """Warm persistent QueryDb after didOpen, then verify didChange refreshes diagnostics, hover, and definition."""
        project = self.directory / "single_doc"
        project.mkdir()
        main_file = project / "main.kova"
        doc = {"uri": main_file.as_uri()}

        v1 = (
            "fn compute(x: i64) -> i64 {\n"
            "    return x + 1\n"
            "}\n"
            "fn main() -> i64 {\n"
            "    return compute(41)\n"
            "}\n"
        )
        v2_broken = (
            "// shifted line 0\n"
            "// shifted line 1\n"
            "fn compute(x: i64) -> i64 {\n"
            "    return x + 2\n"
            "}\n"
            "fn main() -> i64 {\n"
            "    return compute(\"bad\")\n"
            "}\n"
        )
        v3_updated = (
            "// header line 0\n"
            "// header line 1\n"
            "// header line 2\n"
            "fn compute(x: i64, y: i64) -> i64 {\n"
            "    return x + y\n"
            "}\n"
            "fn main() -> i64 {\n"
            "    return compute(20, 22)\n"
            "}\n"
        )
        main_file.write_text(v1, encoding="utf-8")

        chunks = [
            lsp_frame("initialize", request_id=1, params={}),
            lsp_frame("initialized", params={}),
            lsp_frame(
                "textDocument/didOpen",
                params={"textDocument": {**doc, "version": 1, "languageId": "kova", "text": v1}},
            ),
            # Initial semantic requests to warm query_arena
            lsp_frame(
                "textDocument/hover",
                request_id=2,
                params={"textDocument": doc, "position": {"line": 4, "character": 12}},
            ),
            lsp_frame(
                "textDocument/definition",
                request_id=3,
                params={"textDocument": doc, "position": {"line": 4, "character": 12}},
            ),
            # Repeat unchanged hover (QueryDb green path)
            lsp_frame(
                "textDocument/hover",
                request_id=4,
                params={"textDocument": doc, "position": {"line": 4, "character": 12}},
            ),
            # didChange introducing a type error
            lsp_frame(
                "textDocument/didChange",
                params={
                    "textDocument": {**doc, "version": 2},
                    "contentChanges": [{"text": v2_broken}],
                },
            ),
            # didChange fixing the error and moving `compute` to line 3 with new signature
            lsp_frame(
                "textDocument/didChange",
                params={
                    "textDocument": {**doc, "version": 3},
                    "contentChanges": [{"text": v3_updated}],
                },
            ),
            lsp_frame(
                "textDocument/hover",
                request_id=5,
                params={"textDocument": doc, "position": {"line": 7, "character": 12}},
            ),
            lsp_frame(
                "textDocument/definition",
                request_id=6,
                params={"textDocument": doc, "position": {"line": 7, "character": 12}},
            ),
            lsp_frame("shutdown", request_id=7),
            lsp_frame("exit"),
        ]

        messages = self._run_lsp(project, chunks)

        diags = [
            m["params"]["diagnostics"]
            for m in messages
            if m.get("method") == "textDocument/publishDiagnostics"
            and m.get("params", {}).get("uri") == main_file.as_uri()
        ]
        self.assertGreaterEqual(len(diags), 3, diags)
        self.assertEqual(diags[0], [], f"v1 should have no diagnostics: {diags[0]}")
        self.assertGreater(len(diags[1]), 0, f"v2_broken should report a diagnostic: {diags}")
        self.assertEqual(diags[-1], [], f"v3_updated should clear diagnostics: {diags[-1]}")

        hover_v1 = next(m for m in messages if m.get("id") == 2)["result"]
        hover_v1_green = next(m for m in messages if m.get("id") == 4)["result"]
        self.assertIsNotNone(hover_v1)
        self.assertEqual(hover_v1, hover_v1_green)
        self.assertIn("compute", hover_v1["contents"]["value"])

        def_v1 = next(m for m in messages if m.get("id") == 3)["result"]
        self.assertIsNotNone(def_v1)
        def_v1_loc = def_v1[0] if isinstance(def_v1, list) else def_v1
        self.assertEqual(def_v1_loc["uri"], main_file.as_uri())
        self.assertEqual(def_v1_loc["range"]["start"]["line"], 0)

        hover_v3 = next(m for m in messages if m.get("id") == 5)["result"]
        self.assertIsNotNone(hover_v3)
        hover_v3_text = hover_v3["contents"]["value"]
        self.assertIn("compute", hover_v3_text)
        self.assertIn("y", hover_v3_text, f"hover after didChange returned stale signature: {hover_v3_text}")

        def_v3 = next(m for m in messages if m.get("id") == 6)["result"]
        self.assertIsNotNone(def_v3)
        def_v3_loc = def_v3[0] if isinstance(def_v3, list) else def_v3
        self.assertEqual(def_v3_loc["uri"], main_file.as_uri())
        self.assertEqual(def_v3_loc["range"]["start"]["line"], 3)

    def test_transitive_dependencies_a_to_b_to_c_definition(self):
        """Strict 2-hop A -> B -> C warming keeps C's HIR/streams in query_arena without A importing C."""
        project = self.directory / "transitive_proj"
        project.mkdir()
        (project / "mod.kova").write_text('Mod { name: "chain_demo" }\n', encoding="utf-8")

        c_file = project / "c.kova"
        b_file = project / "b.kova"
        a_file = project / "a.kova"

        c_src_v1 = (
            "package chain_demo.c\n"
            "pub struct Leaf {\n"
            "    pub val: i64,\n"
            "}\n"
            "impl Leaf {\n"
            "    pub fn read(self) -> i64 {\n"
            "        return self.val\n"
            "    }\n"
            "}\n"
        )
        c_src_v2_broken = (
            "package chain_demo.c\n"
            "pub struct Leaf {\n"
            "    pub val: i64,\n"
            "}\n"
            "impl Leaf {\n"
            "    pub fn read(self) -> String {\n"
            "        return \"oops\"\n"
            "    }\n"
            "}\n"
        )
        c_src_v3_shifted = (
            "package chain_demo.c\n"
            "// shifted comment\n"
            "pub struct Leaf {\n"
            "    pub val: i64,\n"
            "}\n"
            "impl Leaf {\n"
            "    pub fn read(self) -> i64 {\n"
            "        return self.val\n"
            "    }\n"
            "}\n"
        )
        b_src = (
            "package chain_demo.b\n"
            "import chain_demo.c.{Leaf}\n"
            "pub fn make_leaf() -> Leaf {\n"
            "    return Leaf { val: 7 }\n"
            "}\n"
        )
        # Strictly 2-hop: a.kova ONLY imports chain_demo.b (never chain_demo.c).
        a_src = (
            "package chain_demo.a\n"
            "import chain_demo.b.{make_leaf}\n"
            "pub fn main() -> i64 {\n"
            "    return make_leaf().read()\n"
            "}\n"
        )

        c_file.write_text(c_src_v1, encoding="utf-8")
        b_file.write_text(b_src, encoding="utf-8")
        a_file.write_text(a_src, encoding="utf-8")

        a_doc = {"uri": a_file.as_uri()}
        b_doc = {"uri": b_file.as_uri()}
        c_doc = {"uri": c_file.as_uri()}

        chunks = [
            lsp_frame("initialize", request_id=1, params={}),
            lsp_frame("initialized", params={}),
            # Open ONLY a.kova; B and C stay unopened so warming must recurse 2 hops A -> B -> C.
            lsp_frame(
                "textDocument/didOpen",
                params={"textDocument": {**a_doc, "version": 1, "languageId": "kova", "text": a_src}},
            ),
            # Hover in A on `make_leaf` (returns `Leaf` defined 2 hops away in C)
            lsp_frame(
                "textDocument/hover",
                request_id=2,
                params={"textDocument": a_doc, "position": {"line": 3, "character": 13}},
            ),
            # Jump from A -> B (`make_leaf`)
            lsp_frame(
                "textDocument/definition",
                request_id=4,
                params={"textDocument": a_doc, "position": {"line": 3, "character": 13}},
            ),
            # Jump from unopened B -> C (`Leaf`) using transitively warmed B and C
            lsp_frame(
                "textDocument/definition",
                request_id=5,
                params={"textDocument": b_doc, "position": {"line": 3, "character": 12}},
            ),
            # Open C and change `read()` return type to String -> must invalidate 2 hops away in A
            lsp_frame(
                "textDocument/didOpen",
                params={"textDocument": {**c_doc, "version": 1, "languageId": "kova", "text": c_src_v1}},
            ),
            lsp_frame(
                "textDocument/didChange",
                params={
                    "textDocument": {**c_doc, "version": 2},
                    "contentChanges": [{"text": c_src_v2_broken}],
                },
            ),
            # Restore `read() -> i64` and shift `Leaf` down by 1 line in C
            lsp_frame(
                "textDocument/didChange",
                params={
                    "textDocument": {**c_doc, "version": 3},
                    "contentChanges": [{"text": c_src_v3_shifted}],
                },
            ),
            # Jump from unopened B -> C (`Leaf`) must reflect shifted line 2 in C
            lsp_frame(
                "textDocument/definition",
                request_id=6,
                params={"textDocument": b_doc, "position": {"line": 3, "character": 12}},
            ),
            lsp_frame("shutdown", request_id=7),
            lsp_frame("exit"),
        ]

        messages = self._run_lsp(project, chunks)

        a_diags = [
            m["params"]["diagnostics"]
            for m in messages
            if m.get("method") == "textDocument/publishDiagnostics"
            and m.get("params", {}).get("uri") == a_file.as_uri()
        ]
        # Expect publishDiagnostics for a.kova on didOpen(a), didOpen(c), didChange(c->broken), didChange(c->fixed).
        self.assertGreaterEqual(len(a_diags), 4, a_diags)
        self.assertEqual(a_diags[0], [], f"a.kova v1 should compile cleanly: {a_diags[0]}")
        self.assertEqual(a_diags[1], [], f"a.kova after didOpen(c) v1 should stay clean: {a_diags[1]}")
        self.assertTrue(
            any(d.get("code") == "E0202" for d in a_diags[2]),
            f"a.kova should report a 2-hop E0202 type error after c.kova changed Leaf.read to String: {a_diags}",
        )
        self.assertEqual(a_diags[-1], [], f"a.kova should clear diagnostics after c.kova fix: {a_diags[-1]}")

        hover_make_leaf = next(m for m in messages if m.get("id") == 2)["result"]
        self.assertIsNotNone(hover_make_leaf)
        self.assertIn("make_leaf", hover_make_leaf["contents"]["value"])
        self.assertIn("Leaf", hover_make_leaf["contents"]["value"])

        def_a_to_b = next(m for m in messages if m.get("id") == 4)["result"]
        self.assertIsNotNone(def_a_to_b)
        loc_ab = def_a_to_b[0] if isinstance(def_a_to_b, list) else def_a_to_b
        self.assertEqual(loc_ab["uri"], b_file.as_uri())
        self.assertEqual(loc_ab["range"]["start"]["line"], 2)

        def_b_to_c_v1 = next(m for m in messages if m.get("id") == 5)["result"]
        self.assertIsNotNone(def_b_to_c_v1)
        loc_bc_v1 = def_b_to_c_v1[0] if isinstance(def_b_to_c_v1, list) else def_b_to_c_v1
        self.assertEqual(loc_bc_v1["uri"], c_file.as_uri())
        self.assertEqual(loc_bc_v1["range"]["start"]["line"], 1)

        def_b_to_c_v3 = next(m for m in messages if m.get("id") == 6)["result"]
        self.assertIsNotNone(def_b_to_c_v3)
        loc_bc_v3 = def_b_to_c_v3[0] if isinstance(def_b_to_c_v3, list) else def_b_to_c_v3
        self.assertEqual(loc_bc_v3["uri"], c_file.as_uri())
        self.assertEqual(loc_bc_v3["range"]["start"]["line"], 2)

    def test_cyclic_dependency_warming_terminates_cleanly(self):
        """Cyclic package imports must not cause infinite recursion during recursive warming."""
        project = self.directory / "cyclic_proj"
        project.mkdir()
        (project / "mod.kova").write_text('Mod { name: "cycle_demo" }\n', encoding="utf-8")

        x_file = project / "x.kova"
        y_file = project / "y.kova"
        x_src = (
            "package cycle_demo.x\n"
            "import cycle_demo.y.{from_y}\n"
            "pub fn from_x() -> i64 { return from_y() }\n"
        )
        y_src = (
            "package cycle_demo.y\n"
            "import cycle_demo.x.{from_x}\n"
            "pub fn from_y() -> i64 { return from_x() }\n"
        )
        x_file.write_text(x_src, encoding="utf-8")
        y_file.write_text(y_src, encoding="utf-8")

        x_doc = {"uri": x_file.as_uri()}
        chunks = [
            lsp_frame("initialize", request_id=1, params={}),
            lsp_frame("initialized", params={}),
            lsp_frame(
                "textDocument/didOpen",
                params={"textDocument": {**x_doc, "version": 1, "languageId": "kova", "text": x_src}},
            ),
            lsp_frame(
                "textDocument/hover",
                request_id=2,
                params={"textDocument": x_doc, "position": {"line": 2, "character": 8}},
            ),
            lsp_frame(
                "textDocument/semanticTokens/full",
                request_id=3,
                params={"textDocument": x_doc},
            ),
            lsp_frame("shutdown", request_id=4),
            lsp_frame("exit"),
        ]

        messages = self._run_lsp(project, chunks, timeout=60)
        tokens_reply = next(m for m in messages if m.get("id") == 3)
        self.assertIn("result", tokens_reply)
        self.assertGreater(len(tokens_reply["result"]["data"]), 0)

    def test_consecutive_requests_and_arena_rotation_destruction(self):
        """Crossing the 256 MiB query_arena rotation threshold mid-session must rebuild cleanly without crashes or dangling reads."""
        project = self.directory / "rotate_proj"
        project.mkdir()
        (project / "mod.kova").write_text('Mod { name: "rot_demo" }\n', encoding="utf-8")

        big_file = project / "big.kova"
        main_file = project / "main.kova"

        # Write ~8.5 MiB on disk for big.kova so each didClose reads it directly
        # into query_arena without sending large LSP frames over stdin.
        comment_line = "// " + ("x" * 1020) + "\n"
        big_disk_src = (
            "package rot_demo.big\n"
            "pub fn big_val() -> i64 { return 42 }\n"
            + (comment_line * 8600)
        )
        self.assertGreater(len(big_disk_src.encode("utf-8")), 8_500_000)
        big_file.write_text(big_disk_src, encoding="utf-8")

        main_v1 = (
            "package rot_demo.main\n"
            "import rot_demo.big.{big_val}\n"
            "pub fn main() -> i64 {\n"
            "    return big_val()\n"
            "}\n"
        )
        main_v2 = (
            "package rot_demo.main\n"
            "import rot_demo.big.{big_val}\n"
            "// post-rotation edit\n"
            "fn helper(v: i64, bonus: i64) -> i64 {\n"
            "    return v + bonus + big_val()\n"
            "}\n"
            "pub fn main() -> i64 {\n"
            "    return helper(10, 32)\n"
            "}\n"
        )
        main_file.write_text(main_v1, encoding="utf-8")

        main_doc = {"uri": main_file.as_uri()}
        big_doc = {"uri": big_file.as_uri()}

        chunks = [
            lsp_frame("initialize", request_id=1, params={}),
            lsp_frame("initialized", params={}),
            lsp_frame(
                "textDocument/didOpen",
                params={"textDocument": {**main_doc, "version": 1, "languageId": "kova", "text": main_v1}},
            ),
            # Initialize query_arena + query_engine before driving rotation
            lsp_frame(
                "textDocument/hover",
                request_id=2,
                params={"textDocument": main_doc, "position": {"line": 3, "character": 12}},
            ),
            lsp_frame(
                "textDocument/definition",
                request_id=3,
                params={"textDocument": main_doc, "position": {"line": 3, "character": 12}},
            ),
        ]

        # 34 * ~8.8 MiB > 256 MiB (LSP_QUERY_ARENA_ROTATE_BYTES = 268,435,456),
        # deterministically triggering lsp_server_maybe_rotate_query_arena mid-session.
        for i in range(1, 35):
            tiny_overlay = (
                "package rot_demo.big\n"
                f"pub fn big_val() -> i64 {{ return {i} }}\n"
            )
            chunks.append(
                lsp_frame(
                    "textDocument/didOpen",
                    params={
                        "textDocument": {
                            **big_doc,
                            "version": i,
                            "languageId": "kova",
                            "text": tiny_overlay,
                        }
                    },
                )
            )
            chunks.append(
                lsp_frame(
                    "textDocument/didClose",
                    params={"textDocument": big_doc},
                )
            )

        # Post-rotation (before shutdown): still-open main.kova must re-sync into
        # the freshly created query_arena + engine and serve hover/definition/didChange.
        chunks.extend(
            [
                lsp_frame(
                    "textDocument/hover",
                    request_id=100,
                    params={"textDocument": main_doc, "position": {"line": 3, "character": 12}},
                ),
                lsp_frame(
                    "textDocument/definition",
                    request_id=101,
                    params={"textDocument": main_doc, "position": {"line": 3, "character": 12}},
                ),
                lsp_frame(
                    "textDocument/didChange",
                    params={
                        "textDocument": {**main_doc, "version": 2},
                        "contentChanges": [{"text": main_v2}],
                    },
                ),
                lsp_frame(
                    "textDocument/hover",
                    request_id=102,
                    params={"textDocument": main_doc, "position": {"line": 7, "character": 12}},
                ),
                lsp_frame(
                    "textDocument/definition",
                    request_id=103,
                    params={"textDocument": main_doc, "position": {"line": 7, "character": 12}},
                ),
                lsp_frame(
                    "textDocument/definition",
                    request_id=104,
                    params={"textDocument": main_doc, "position": {"line": 4, "character": 25}},
                ),
                lsp_frame("shutdown", request_id=105),
                lsp_frame("exit"),
            ]
        )

        messages = self._run_lsp(project, chunks, timeout=240)

        pre_hover = next(m for m in messages if m.get("id") == 2)["result"]
        self.assertIsNotNone(pre_hover)
        self.assertIn("big_val", pre_hover["contents"]["value"])

        pre_def = next(m for m in messages if m.get("id") == 3)["result"]
        self.assertIsNotNone(pre_def)
        pre_def_loc = pre_def[0] if isinstance(pre_def, list) else pre_def
        self.assertEqual(pre_def_loc["uri"], big_file.as_uri())
        self.assertEqual(pre_def_loc["range"]["start"]["line"], 1)

        post_hover = next(m for m in messages if m.get("id") == 100)["result"]
        self.assertIsNotNone(post_hover)
        self.assertIn("big_val", post_hover["contents"]["value"])

        post_def = next(m for m in messages if m.get("id") == 101)["result"]
        self.assertIsNotNone(post_def)
        post_def_loc = post_def[0] if isinstance(post_def, list) else post_def
        self.assertEqual(post_def_loc["uri"], big_file.as_uri())
        self.assertEqual(post_def_loc["range"]["start"]["line"], 1)

        post_edit_hover = next(m for m in messages if m.get("id") == 102)["result"]
        self.assertIsNotNone(post_edit_hover)
        self.assertIn("helper", post_edit_hover["contents"]["value"])
        self.assertIn("bonus", post_edit_hover["contents"]["value"])

        post_edit_helper_def = next(m for m in messages if m.get("id") == 103)["result"]
        self.assertIsNotNone(post_edit_helper_def)
        helper_loc = post_edit_helper_def[0] if isinstance(post_edit_helper_def, list) else post_edit_helper_def
        self.assertEqual(helper_loc["uri"], main_file.as_uri())
        self.assertEqual(helper_loc["range"]["start"]["line"], 3)

        post_edit_big_def = next(m for m in messages if m.get("id") == 104)["result"]
        self.assertIsNotNone(post_edit_big_def)
        big_loc = post_edit_big_def[0] if isinstance(post_edit_big_def, list) else post_edit_big_def
        self.assertEqual(big_loc["uri"], big_file.as_uri())
        self.assertEqual(big_loc["range"]["start"]["line"], 1)


if __name__ == "__main__":
    unittest.main()
