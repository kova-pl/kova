"""Semantic token positions use UTF-16 columns across line endings."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.migrated_l3.test_tooling_ffi import lsp_frame, lsp_responses


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()


class SemanticTokenPositions(unittest.TestCase):
    def test_unicode_crlf_and_multiline_comment(self):
        source = ('fn main() -> i64 {\r\n'
                  '    // 中文😀\r\n'
                  '    let text = "中文😀"\r\n'
                  '    /* 中文😀\r\n       second line */\r\n'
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
            self.assertTrue(any(token[:2] == (5, 4) for token in tokens))


if __name__ == "__main__":
    unittest.main()
