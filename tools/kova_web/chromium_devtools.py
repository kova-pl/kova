# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Launch an isolated Chromium instance for web conformance tests."""

import base64
from contextlib import contextmanager
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request


def find_chromium() -> str | None:
    override = os.environ.get("KOVA_CHROMIUM")
    if override:
        binary = shutil.which(override)
        if not binary:
            raise RuntimeError("KOVA_CHROMIUM must name an executable")
        return binary
    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        binary = shutil.which(name)
        if binary:
            return binary
    for app, executable in (("Google Chrome", "Google Chrome"), ("Chromium", "Chromium")):
        for directory in (pathlib.Path("/Applications"), pathlib.Path.home() / "Applications"):
            binary = shutil.which(str(directory / f"{app}.app/Contents/MacOS/{executable}"))
            if binary:
                return binary
    return None


@contextmanager
def chromium_devtools(binary: str):
    with tempfile.TemporaryDirectory(prefix="kova-chromium-", ignore_cleanup_errors=True) as tmp:
        profile = pathlib.Path(tmp) / "profile"
        with tempfile.TemporaryFile() as stderr, subprocess.Popen(
            [
                binary,
                "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                "--remote-debugging-port=0", f"--user-data-dir={profile}", "--no-first-run",
                "--disable-background-networking", "--disable-extensions", "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            start_new_session=True,
        ) as proc:
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                deadline = time.monotonic() + 15
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
                        endpoint = f"http://127.0.0.1:{port}"
                        with opener.open(f"{endpoint}/json/list", timeout=1) as response:
                            targets = json.load(response)
                        for target in targets:
                            if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                                with opener.open(f"{endpoint}/json/version", timeout=1) as response:
                                    version = json.load(response)["Browser"]
                                break
                        else:
                            time.sleep(0.05)
                            continue
                        break
                    except (FileNotFoundError, IndexError, ValueError, urllib.error.URLError, TimeoutError):
                        time.sleep(0.05)
                else:
                    stderr.seek(0)
                    raise RuntimeError(f"Chromium DevTools startup failed: {stderr.read().decode(errors='replace')}")
                yield target["webSocketDebuggerUrl"], version
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=3)
                except ProcessLookupError:
                    pass
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()


def evaluate_chromium(ws_url: str, js_expression: str) -> Any:
    """Minimal RFC-6455 WebSocket client for Chromium CDP Runtime.evaluate(awaitPromise=true)."""
    m = re.match(r"^ws://([^:/]+):(\d+)(/.*)$", ws_url)
    if not m:
        raise RuntimeError(f"unexpected ws url {ws_url}")
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    with socket.create_connection((host, port), timeout=10.0) as sock:
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("Chromium closed the WebSocket handshake")
            buf += chunk
        if not buf.startswith(b"HTTP/1.1 101 "):
            raise RuntimeError(f"Chromium rejected the WebSocket upgrade: {buf.splitlines()[0]!r}")
        pending = bytearray(buf.split(b"\r\n\r\n", 1)[1])

        payload = json.dumps(
            {
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": js_expression,
                    "awaitPromise": True,
                    "returnByValue": True,
                },
            }
        ).encode("utf-8")
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        header = bytearray([0x81])
        plen = len(payload)
        if plen < 126:
            header.append(0x80 | plen)
        elif plen < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", plen))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", plen))
        sock.sendall(bytes(header) + mask + masked)

        def recv_exact(k: int) -> bytes:
            out = pending[:k]
            del pending[:k]
            while len(out) < k:
                chunk = sock.recv(k - len(out))
                if not chunk:
                    raise RuntimeError("EOF on CDP websocket")
                out.extend(chunk)
            return bytes(out)

        while True:
            b0, b1 = recv_exact(2)
            length = b1 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", recv_exact(8))
            if b1 & 0x80:
                rmask = recv_exact(4)
                frame = bytes(x ^ rmask[i % 4] for i, x in enumerate(recv_exact(length)))
            else:
                frame = recv_exact(length)
            if (b0 & 0x0F) == 0x01:
                msg = json.loads(frame.decode("utf-8"))
                if msg.get("id") == 1:
                    if "error" in msg:
                        raise RuntimeError(f"CDP error: {msg['error']}")
                    if "exceptionDetails" in msg.get("result", {}):
                        raise RuntimeError(f"CDP JS error: {msg['result']['exceptionDetails']}")
                    return msg["result"]["result"].get("value")
