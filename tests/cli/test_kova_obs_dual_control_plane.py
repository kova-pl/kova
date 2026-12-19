"""Check the production dependency boundary and exercise the local OBS service."""

import contextlib
import json
import os
from pathlib import Path
import re
import socketserver
import struct
import subprocess
import tempfile
import threading
import unittest
import zlib

KOVA_OBS_ROOT = Path(__file__).resolve().parents[2]
KOVA_OBS_BIN = KOVA_OBS_ROOT / "build/kova"
KOVA_OBS_HEADER = struct.Struct("<4sHHIIQII")


class KovaObsRuntime(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        header = self.rfile.read(32)
        magic, version, op, size, flags, seq, status, crc = KOVA_OBS_HEADER.unpack(header)
        body = self.rfile.read(size)
        if (magic, version, flags, status) != (b"KOBS", 1, 0, 0):
            return
        if zlib.crc32(header[:28] + bytes(4) + body) != crc:
            return
        if op == 1 and not body:
            payload = bytes(32) + b"".join(
                struct.pack("<IHBB", i, i, 7, 6 if i in (17, 18) else 4)
                for i in range(1, 29)
            )
        elif op == 2 and body == bytes(32) + bytes([42]) * 32:
            payload = struct.pack("<QQII", 0, 0, 0, 3)
        else:
            return
        frame = bytearray(KOVA_OBS_HEADER.pack(magic, 1, op, len(payload), 0, seq, 0, 0) + payload)
        struct.pack_into("<I", frame, 28, zlib.crc32(frame))
        self.wfile.write(frame)


@contextlib.contextmanager
def kova_obs_runtime(directory, pid):
    with socketserver.UnixStreamServer(str(directory / f"kova_obs_{pid}.sock"), KovaObsRuntime) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(timeout=3)


class KovaObsDualControlPlane(unittest.TestCase):
    def test_kova_obs_imports(self):
        compiler = KOVA_OBS_ROOT / "compiler"
        allowed = {"runtime_abi", "storage/vec", "storage/storage", "obsd_main",
                   "kova_obs_core", "kova_obs_cards", "obs_server", "obs_client",
                   "obs_agent_stream", "obs_audit", "obs_mtls", "obs_protocol",
                   "obs_capture_session", "obs_runtime_contract", "obs_runtime_contract_types",
                   "obs_runtime_contract_negotiate", "obs_runtime_contract_envelope"}
        for root in ("kova_obs_core", "kova_obs_cards", "obsd_main", "obs_server"):
            pending, seen = [compiler / (root + ".kova")], set()
            while pending:
                path = pending.pop()
                if path in seen:
                    continue
                seen.add(path)
                module = path.relative_to(compiler).with_suffix("").as_posix()
                self.assertIn(module, allowed, f"unexpected dependency from {root}")
                source = path.read_text(encoding="utf-8")
                for name in re.findall(r"(?m)^\s*(?:pub\s+)?import\s+([\w.]+)", source):
                    if name.startswith(("std.", "rt.")):
                        continue
                    relative = name.rstrip(".").removeprefix("stage1.").replace(".", "/") + ".kova"
                    local = path.parent / relative
                    pending.append(local if local.exists() else compiler / relative)
            if root in ("obsd_main", "obs_server"):
                self.assertIn(compiler / "kova_obs_core.kova", seen)
            self.assertIn(compiler / "obs_agent_stream.kova", seen)

    def test_kova_obs_build(self):
        with tempfile.TemporaryFile() as log:
            result = subprocess.run(["ninja", "-C", "build", "kova-obsd"], cwd=KOVA_OBS_ROOT,
                                    stdout=log, stderr=subprocess.STDOUT, timeout=300)
            if result.returncode:
                log.seek(0)
                self.fail(b"".join(log.readlines()[-80:]).decode(errors="replace"))
        output = subprocess.check_output([KOVA_OBS_BIN.with_name("kova-obsd"), "--version"], timeout=240)
        self.assertIn(b"kova-obsd", output)

    def test_kova_obs_run_registration(self):
        with tempfile.TemporaryDirectory(prefix="kova_obs_", dir="/tmp") as directory:
            root = Path(directory)
            src = root / "kova_obs_child.kova"
            src.write_text('import std.process.{env_get}\n'
                           'fn main() { println(env_get("KOVA_OBS_RUNTIME_DIR") ?? { "" }) }\n',
                           encoding="utf-8")
            env = dict(os.environ, KOVA_DAEMON="0", KOVA_DAEMON_SOCK=str(root / "dev.sock"))
            env.pop("KOVA_OBS_RUNTIME_DIR", None)
            result = subprocess.run([KOVA_OBS_BIN, "run", src], capture_output=True, timeout=240, env=env)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            self.assertEqual(result.stdout.strip(), os.fsencode(directory))

    def test_kova_obs_local(self):
        with tempfile.TemporaryDirectory(prefix="kova_obs_", dir="/tmp") as directory:
            root = Path(directory)
            env = {key: value for key, value in os.environ.items()
                   if not key.endswith(("_OBS_TARGET", "_OBS_BUILD_ID"))}
            env.update(KOVA_DAEMON="0", KOVA_DAEMON_SOCK=str(root / "daemon.sock"),
                       KOVA_OBS_RUNTIME_DIR=directory, KOVA_OBS_TOKEN="2a" * 32)

            def kova_obs_cli(*args, success=True):
                result = subprocess.run([KOVA_OBS_BIN, "obs", *args], env=env,
                                        capture_output=True, timeout=240)
                self.assertEqual(result.returncode == 0, success, (args, result.stdout, result.stderr))
                return result.stdout if success else result.stderr + result.stdout

            try:
                self.assertIn(b"no local", kova_obs_cli("overview", success=False))
                with kova_obs_runtime(root, 101):
                    self.assertIn(b'"worker_count":3', kova_obs_cli("overview", "--format", "json"))
                    for command, kind in (("incident", "incident"), ("memory", "memory_spike"),
                                          ("diff", "diff_latency")):
                        args = ["--operation", "Api-Key:PLAINTEXT"] if command == "diff" else []
                        for fmt in ("agent", "json"):
                            raw = kova_obs_cli(command, "--format", fmt, *args)
                            self.assertLessEqual(len(raw), 2048)
                            self.assertNotIn(b"PLAINTEXT", raw)
                            card = json.loads(raw)
                            self.assertEqual((card["v"], card["kind"]), (1, kind))
                            direct = kova_obs_cli(command, "--format", fmt, *args,
                                                  "--target", str(root / "kova_obs_101.sock"))
                            self.assertEqual(raw, direct)
                    with kova_obs_runtime(root, 102):
                        error = kova_obs_cli("overview", success=False)
                        for pid in (101, 102):
                            self.assertIn(f"kova_obs_{pid}.sock".encode(), error)
                env["KOVA_OBS_TARGET"] = "https://production.invalid"
                self.assertIn(b"explicit --target", kova_obs_cli("incident", success=False))
            finally:
                subprocess.run([KOVA_OBS_BIN, "daemon", "stop"], env=env, capture_output=True, timeout=240)
