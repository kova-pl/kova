#!/usr/bin/env python3
"""Exercise live Kova Mach-O patching and KLHP image delivery."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import statistics
import struct
import subprocess
import tempfile
import time


MAC_ARM64 = platform.system() == "Darwin" and platform.machine() == "arm64"
MAGIC = b"KLHP"
QUERY_SYMBOLS = 1
STAGE_IMAGE = 5
COMMIT_IMAGE = 6
TRANSACTION = 0x0123_4567_89AB_CDEF
INCREMENTAL = re.compile(r"\[hotpatch\] incremental pages=(\d+)/(\d+) page_size=(\d+)")


@dataclass
class Build:
    stderr: str
    elapsed_ms: float
    link_ms: float


class Fixture:
    def __init__(self, compiler: Path, root: Path):
        self.compiler = compiler
        self.root = root
        self.source = root / "main.kova"
        self.env = dict(
            os.environ,
            KEEL_GLOBAL_CACHE_DIR=str(root / "cache"),
            KEEL_LOCAL_CACHE_DIR=str(root / "local"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
            KEEL_CGU_CACHE="0",
            KEEL_FRONTEND_CACHE="0",
            KEEL_NO_CACHE="0",
        )

    def build(self, value: int, name: str, *options: str, body: str = "") -> Build:
        self.source.write_text(body or f"fn main() -> i64 {{ return {value} }}\n", encoding="utf-8")
        command = [self.compiler, "build", self.source, "-O0", "-o", name,
                   "--timings", "--format=json", *options]
        start = time.perf_counter_ns()
        result = subprocess.run(command, cwd=self.root, env=self.env, timeout=60,
                                capture_output=True, text=True)
        elapsed_ms = (time.perf_counter_ns() - start) / 1e6
        assert result.returncode == 0, (command, result.stdout, result.stderr)
        timing = json.loads(result.stdout.splitlines()[-1])
        return Build(result.stderr, elapsed_ms, timing["lld_link_us"] / 1000)


def execute(path: Path, expected: int) -> None:
    result = subprocess.run([path], timeout=10, capture_output=True)
    assert result.returncode == expected, (path, result.returncode, result.stderr)


def strict_verify(path: Path) -> None:
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", path],
                   check=True, timeout=10, capture_output=True)


@dataclass
class CodeDirectory:
    command: int
    signature: int
    directory: int
    hash_table: int
    slots: int
    code_limit: int
    page_bytes: int


def code_directory(image: bytes) -> CodeDirectory:
    magic, cpu, _, kind, commands = struct.unpack_from("<5I", image)
    assert (magic, cpu, kind) == (0xFEEDFACF, 0x0100000C, 2)
    command = 32
    for _ in range(commands):
        opcode, size = struct.unpack_from("<2I", image, command)
        if opcode == 0x1D:
            sig, _ = struct.unpack_from("<2I", image, command + 8)
            magic, _, count = struct.unpack_from(">3I", image, sig)
            assert magic == 0xFADE0CC0
            for i in range(count):
                slot, rel = struct.unpack_from(">2I", image, sig + 12 + 8 * i)
                if slot != 0:
                    continue
                cd = sig + rel
                magic, _, _, flags, hashes, _, _, slots, limit = struct.unpack_from(">9I", image, cd)
                assert magic == 0xFADE0C02 and flags & 2 and image[cd + 36:cd + 38] == b"\x20\x02"
                return CodeDirectory(command, sig, cd, cd + hashes, slots, limit, 1 << image[cd + 39])
        command += size
    raise AssertionError("missing LC_CODE_SIGNATURE or CodeDirectory")


def changed_pages(before: bytes, after: bytes) -> None:
    cd = code_directory(before)
    assert code_directory(after) == cd
    assert len(before) == len(after)
    dirty = set()
    for slot in range(cd.slots):
        begin = slot * cd.page_bytes
        end = min(begin + cd.page_bytes, cd.code_limit)
        digest = cd.hash_table + slot * 32
        assert hashlib.sha256(after[begin:end]).digest() == after[digest:digest + 32]
        if before[begin:end] != after[begin:end]:
            dirty.add(slot)
            assert before[digest:digest + 32] != after[digest:digest + 32]
        else:
            assert before[digest:digest + 32] == after[digest:digest + 32]
    assert dirty and len(dirty) < cd.slots
    assert before[cd.code_limit:cd.hash_table] == after[cd.code_limit:cd.hash_table]
    assert before[cd.hash_table + cd.slots * 32:] == after[cd.hash_table + cd.slots * 32:]


def test_macho(fixture: Fixture) -> None:
    output = fixture.root / "program"
    assert "full-relink" in fixture.build(41, output.name, "--hotpatch").stderr
    strict_verify(output)
    execute(output, 41)
    original_inode = output.stat().st_ino
    original = output.read_bytes()
    assert code_directory(original).page_bytes == 4096
    with output.open("rb") as old:
        result = fixture.build(42, output.name, "--hotpatch")
        match = INCREMENTAL.search(result.stderr)
        assert match and match[1] == "1" and match[3] == "4096", result.stderr
        assert output.stat().st_ino != original_inode
        assert old.read() == original
    strict_verify(output)
    execute(output, 42)
    changed_pages(original, output.read_bytes())

    for value, fault, reason in [(43, "missing", 3), (44, "superblob", 3),
                                 (45, "hardened", 2), (46, "hash", 4), (47, "size", 4)]:
        image = bytearray(output.read_bytes())
        cd = code_directory(image)
        if fault == "missing":
            struct.pack_into("<I", image, cd.command, 0)
        elif fault == "superblob":
            image[cd.signature] ^= 1
        elif fault == "hardened":
            image[cd.directory + 14] |= 1
        elif fault == "hash":
            image[cd.hash_table + (cd.slots - 1) * 32] ^= 1
        else:
            image += b"\0"
        output.write_bytes(image)
        result = fixture.build(value, output.name, "--hotpatch")
        assert f"full-relink reason={reason}" in result.stderr, (fault, result.stderr)
        strict_verify(output)
        execute(output, value)

    result = fixture.build(48, output.name, "--hotpatch",
                           body="fn main() -> i64 { println(\"layout edit\"); return 48 }\n")
    assert "full-relink reason=3" in result.stderr, result.stderr
    strict_verify(output)
    execute(output, 48)
    print("macOS ARM64 kernel execution, dirty CodeDirectory slots, and full relinks verified")


def recv_exact(connection: socket.socket, size: int) -> bytes:
    result = bytearray()
    while len(result) < size:
        block = connection.recv(size - len(result))
        assert block, "connection closed during a frame"
        result.extend(block)
    return bytes(result)


def recv_frame_header(connection: socket.socket) -> tuple[int, int]:
    magic, op, reserved, size = struct.unpack("<4sHHI", recv_exact(connection, 12))
    assert (magic, reserved) == (MAGIC, 0)
    return op, size


def recv_frame(connection: socket.socket, expected_op: int) -> bytes:
    op, size = recv_frame_header(connection)
    assert op == expected_op
    assert 0 < size <= 64 * 1024 * 1024
    return recv_exact(connection, size)


def listen_once(listener: socket.socket, peer: Path, response: str) -> bytes:
    listener.settimeout(8)
    with ExitStack() as stack, tempfile.TemporaryDirectory(dir=peer.parent) as stage_dir:
        connection = stack.enter_context(listener.accept()[0])
        connection.settimeout(4)
        opened = time.monotonic()
        op, size = recv_frame_header(connection)
        if op == QUERY_SYMBOLS:
            assert size == 0
            # An image-only peer closes the object protocol probe.
            connection.close()
            connection = stack.enter_context(listener.accept()[0])
            connection.settimeout(4)
            opened = time.monotonic()
            op, size = recv_frame_header(connection)
        assert op == STAGE_IMAGE and 0 < size <= 64 * 1024 * 1024
        incoming = recv_exact(connection, size)
        staged = Path(stage_dir) / peer.name
        staged.write_bytes(incoming)
        staged.chmod(0o755)
        if MAC_ARM64:
            strict_verify(staged)
        execute(peer, 50)
        if response == "timeout":
            assert connection.recv(1) == b"", "timed-out stage received a COMMIT"
            assert 0.25 <= time.monotonic() - opened < 4, "stage deadline was not observed"
            return incoming
        connection.sendall(struct.pack("<IIQ", 0, 0, TRANSACTION))
        assert recv_frame(connection, COMMIT_IMAGE) == struct.pack("<Q", TRANSACTION)
        if response == "unconfirmed":
            return incoming
        os.replace(staged, peer)
        connection.sendall(struct.pack("<IIQ", 0, 0, TRANSACTION))
        return incoming


def test_uds(fixture: Fixture) -> None:
    output = fixture.root / "uds-program"
    peer = fixture.root / "listener-program"
    address = fixture.root / "s"
    option = f"--hotpatch-sock={address}"
    first = fixture.build(50, output.name, option)
    assert "listener unavailable" in first.stderr, first.stderr
    execute(output, 50)
    shutil.copy2(output, peer)

    for value, response in [(51, "timeout"), (52, "unconfirmed"), (53, "commit")]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(address))
            listener.listen(1)
            with ThreadPoolExecutor(max_workers=1) as server:
                received = server.submit(listen_once, listener, peer, response)
                result = fixture.build(value, output.name, option)
                assert received.result(timeout=9) == output.read_bytes()
        address.unlink()
        execute(output, value)
        if response == "commit":
            assert "UDS committed image" in result.stderr, result.stderr
            assert peer.read_bytes() == output.read_bytes()
            execute(peer, value)
        else:
            expected = "listener unavailable" if response == "timeout" else "commit unconfirmed"
            assert expected in result.stderr, result.stderr
            execute(peer, 50)
        if MAC_ARM64:
            assert INCREMENTAL.search(result.stderr), result.stderr
            strict_verify(output)
    print("UDS stage/commit, missing listener, staging timeout, and lost commit acknowledgment verified")


def test_object_only_rejects_publication(fixture: Fixture) -> None:
    output = fixture.root / "not-an-executable.o"
    fixture.source.write_text("fn main() -> i64 { return 0 }\n", encoding="utf-8")
    for object_option in ("--emit-obj", "--target=aarch64"):
        result = subprocess.run(
            [fixture.compiler, "build", fixture.source, "--backend=direct", object_option,
             f"--hotpatch-sock={fixture.root / 's'}", "-o", output],
            cwd=fixture.root, env=fixture.env, timeout=10, capture_output=True, text=True,
        )
        assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
        assert "--hotpatch-sock requires a native executable build" in result.stderr, result.stderr
        assert not output.exists()


def bench(fixture: Fixture, repetitions: int) -> None:
    fixture.build(100, "baseline")
    fixture.build(100, "incremental", "--hotpatch")
    full: list[Build] = []
    patched: list[Build] = []
    for index in range(repetitions):
        value = 101 + index
        for incremental in (index % 2 == 0, index % 2 != 0):
            if incremental:
                result = fixture.build(value, "incremental", "--hotpatch")
                assert INCREMENTAL.search(result.stderr), result.stderr
                patched.append(result)
            else:
                full.append(fixture.build(value, "baseline"))
    strict_verify(fixture.root / "incremental")
    execute(fixture.root / "incremental", 100 + repetitions)

    def report(samples: list[Build]) -> dict:
        return {
            "link_ms_median": round(statistics.median(row.link_ms for row in samples), 3),
            "build_ms_median": round(statistics.median(row.elapsed_ms for row in samples), 3),
            "link_ms_samples": [row.link_ms for row in samples],
        }

    print(json.dumps({"samples": repetitions, "full_relink": report(full),
                      "incremental_patch_and_refresh": report(patched)}, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--bench", type=int, default=0, metavar="SAMPLES")
    args = parser.parse_args()
    if not 0 <= args.bench <= 50:
        parser.error("--bench must be between 0 and 50")
    with tempfile.TemporaryDirectory(prefix="kh-", dir="/tmp") as directory:
        fixture = Fixture(args.compiler.resolve(strict=True), Path(directory))
        test_object_only_rejects_publication(fixture)
        if MAC_ARM64:
            test_macho(fixture)
        test_uds(fixture)
        if MAC_ARM64 and args.bench:
            bench(fixture, args.bench)


if __name__ == "__main__":
    main()
