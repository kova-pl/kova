#!/usr/bin/env python3
"""Regression tests for MCP CLI stdin UTF-8 lead validation and 1 MiB frame limit."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", os.environ.get("KOVA", ROOT / "build/kova"))).resolve()
FIXTURE = ROOT / "tests" / "mcp" / "fixtures" / "model.kova"
CLI_SOURCE = ROOT / "tools" / "mcp" / "cli.kova"


def encode_frame(payload: bytes) -> bytes:
    return f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload


class McpCliStdinLimitsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="kova-mcp-cli-limits-")
        cls.work = Path(cls._tmp.name)
        env = {**os.environ, "KOVA_STD_DIR": str(ROOT / "std")}
        snap = subprocess.run(
            [str(KOVA), "check", str(FIXTURE), "--emit-sema-json"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if snap.returncode != 0:
            raise RuntimeError(f"failed to emit snapshot: {snap.stderr}")
        cls.snapshot = cls.work / "snapshot.json"
        cls.snapshot.write_text(snap.stdout, encoding="utf-8")

        cls.binary = cls.work / ("kova-mcp.exe" if os.name == "nt" else "kova-mcp")
        build = subprocess.run(
            [str(KOVA), "build", str(CLI_SOURCE), "-o", str(cls.binary)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if build.returncode != 0:
            raise RuntimeError(f"failed to build MCP CLI: {build.stdout}\n{build.stderr}")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def spawn_cli(self):
        return subprocess.Popen(
            [str(self.binary), "--snapshot", str(self.snapshot)],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def test_invalid_utf8_lead_bytes_fail_without_blocking(self):
        for bad_byte in (0xC0, 0xF5, 0xFF):
            with self.subTest(bad_byte=hex(bad_byte)):
                proc = self.spawn_cli()
                try:
                    assert proc.stdin is not None
                    # Write a chunk ending with an invalid RFC 3629 lead byte and keep stdin open.
                    proc.stdin.write(b"Content-Length: 2\r\n\r\n" + bytes([bad_byte]))
                    proc.stdin.flush()
                    returncode = proc.wait(timeout=5)
                    stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                    self.assertEqual(returncode, 1, stderr)
                    self.assertEqual(stderr.strip(), "invalid UTF-8 on MCP stdin")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None:
                            pipe.close()

    def test_oversized_content_length_frame_rejected_before_execution(self):
        proc = self.spawn_cli()
        try:
            assert proc.stdin is not None and proc.stdout is not None
            # Discover the registered REPL tool name via tools/list.
            list_req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8")
            proc.stdin.write(encode_frame(list_req))
            proc.stdin.flush()

            header = b""
            while b"\r\n\r\n" not in header:
                chunk = proc.stdout.read(1)
                self.assertTrue(chunk, "MCP CLI closed stdout before tools/list response")
                header += chunk
            content_len = int(header.decode("ascii").split(":", 1)[1].strip())
            body = proc.stdout.read(content_len)
            tools_resp = json.loads(body.decode("utf-8"))
            tool_name = tools_resp["result"]["tools"][0]["name"]

            # Build a valid Content-Length frame > 1 MiB (1048576 bytes) with a stateful binding cell.
            base_call = json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": {"code": "let leaked = k.vars()"},
                },
            }).encode("utf-8")
            pad_len = max(1, 1048600 - len(base_call))
            oversized_body = base_call[:-1] + (b" " * pad_len) + b"}"
            oversized_frame = encode_frame(oversized_body)
            self.assertGreater(len(oversized_frame), 1048576)

            proc.stdin.write(oversized_frame)
            proc.stdin.flush()
            returncode = proc.wait(timeout=15)
            remaining_out = proc.stdout.read()
            stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            self.assertEqual(returncode, 1, stderr)
            self.assertEqual(stderr.strip(), "MCP stdin frame exceeds 1 MiB")
            self.assertEqual(remaining_out, b"", "oversized frame must not produce a tool response")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()


if __name__ == "__main__":
    unittest.main()
