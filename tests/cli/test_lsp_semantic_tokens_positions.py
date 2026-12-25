"""Semantic token positions use UTF-16 columns across line endings."""

import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


class SemanticTokenPositions(unittest.TestCase):
    def test_large_document_scales(self):
        timings = []
        with tempfile.TemporaryDirectory(prefix="kova-semantic-scaling-") as directory:
            path = Path(directory) / "main.kova"
            document = {"uri": path.as_uri()}
            for count in (2000, 8000):
                source = "// a line with 中文 and 😀\n" * count + "fn main() -> i64 { return 0 }\n"
                path.write_bytes(source.encode())
                session = (lsp_frame("initialize", request_id=1, params={})
                    + lsp_frame("initialized", params={})
                    + lsp_frame("textDocument/didOpen", params={"textDocument": {
                        **document, "version": 1, "languageId": "kova", "text": source}})
                    + lsp_frame("textDocument/semanticTokens/full", request_id=2,
                                params={"textDocument": document})
                    + lsp_frame("shutdown", request_id=3) + lsp_frame("exit"))
                started = time.perf_counter()
                result = subprocess.run([COMPILER, "lsp"], input=session, cwd=directory,
                                        capture_output=True, timeout=180)
                timings.append(time.perf_counter() - started)
                self.assertEqual(result.returncode, 0, result.stderr.decode()[-12000:])
                reply, = [message for message in lsp_responses(result.stdout) if message.get("id") == 2]
                self.assertGreaterEqual(len(reply["result"]["data"]), count * 5)
        self.assertLess(timings[1], timings[0] * 8 + 1, timings)

    def test_unicode_crlf_and_multiline_comment(self):
        source = ('fn main() -> i64 {\r\n'
                  '    // 中文😀\r\n'
                  '    let text = "中文😀"\r\n'
                  '    /* 中文😀\r\n       second line */\r\n'
                  '    let copy = text\r\n'
                  '    return 0\r\n}\r\n')
        with tempfile.TemporaryDirectory(prefix="kova-semantic-tokens-") as directory:
            path = Path(directory) / "main.kova"
            path.write_bytes(source.encode())
            document = {"uri": path.as_uri()}
            session = (lsp_frame("initialize", request_id=1, params={})
                + lsp_frame("initialized", params={})
                + lsp_frame("textDocument/didOpen", params={"textDocument": {
                    **document, "version": 1, "languageId": "kova", "text": source}})
                + lsp_frame("textDocument/semanticTokens/full", request_id=2,
                            params={"textDocument": document})
                + lsp_frame("shutdown", request_id=3) + lsp_frame("exit"))
            result = subprocess.run([COMPILER, "lsp"], input=session, cwd=directory,
                                    capture_output=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stderr.decode()[-12000:])
            reply, = [message for message in lsp_responses(result.stdout) if message.get("id") == 2]
            data = reply["result"]["data"]
            self.assertEqual(data, [
                0, 0, 2, 10, 0, 0, 3, 4, 5, 1, 0, 7, 2, 14, 0,
                1, 4, 7, 13, 0, 1, 4, 3, 10, 0, 0, 4, 4, 8, 1,
                0, 5, 1, 14, 0, 0, 2, 6, 11, 0, 1, 4, 7, 13, 0,
                1, 0, 21, 13, 0, 1, 4, 3, 10, 0, 0, 4, 4, 8, 1,
                0, 5, 1, 14, 0, 0, 2, 4, 8, 0, 1, 4, 6, 10, 0,
                0, 7, 1, 12, 0,
            ])
            self.assertEqual(len(data) % 5, 0)
            tokens = []
            line = column = 0
            for i in range(0, len(data), 5):
                delta_line, delta_column, size, kind, flags = data[i:i + 5]
                line += delta_line
                column = delta_column if delta_line else column + delta_column
                tokens.append((line, column, size, kind, flags))
            self.assertIn((1, 4, 7, 13, 0), tokens)
            self.assertIn((2, 15, 6, 11, 0), tokens)
            self.assertIn((3, 4, 7, 13, 0), tokens)
            self.assertIn((4, 0, 21, 13, 0), tokens)
            self.assertTrue(any(token[:2] == (5, 4) for token in tokens))


if __name__ == "__main__":
    unittest.main()
