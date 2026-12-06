#!/usr/bin/env python3
"""Loopback HTTP/1.1 Range transport, offset-space validator, and fault-injection fixture for KOV-380 (R-23).

Implements the frozen 04 remote cache wire rules over real TCP loopback sockets:
- Explicit `ContentRef` binding (`namespace`, `uncompressed_digest`, `uncompressed_size_bytes`, `artifact_class`)
- Capability negotiation (`GET /v1/capabilities`)
- Strict separation between `identity_uncompressed` and `representation_wire` byte offset spaces
- `If-Range` / `representation_etag` validation on HTTP 206 Partial Content resume
- Pre-publish full digest verification and deterministic fallback to local compilation on any fault
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import zlib


PROTOCOL_VERSION = "kovar-rcache-v1"
VALID_OFFSET_SPACES = {"identity_uncompressed", "representation_wire"}


@dataclass(frozen=True)
class ContentRef:
    """Frozen content reference contract aligned with design doc 04."""

    namespace: str
    uncompressed_sha256: str
    uncompressed_size_bytes: int
    artifact_class: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "digest_alg": "sha256",
            "uncompressed_sha256": self.uncompressed_sha256,
            "uncompressed_size_bytes": self.uncompressed_size_bytes,
            "artifact_class": self.artifact_class,
        }


@dataclass(frozen=True)
class LinkProfile:
    """Deterministic RTT and bandwidth shaper parameters for loopback experiments."""

    profile_id: str
    rtt_ms: float
    bandwidth_mbps: float

    def transfer_delay_sec(self, wire_bytes: int) -> float:
        bits = float(wire_bytes) * 8.0
        bps = self.bandwidth_mbps * 1_000_000.0
        return (self.rtt_ms / 1000.0) + (bits / bps)


@dataclass
class StoredRepresentation:
    raw_bytes: bytes
    zlib_bytes: bytes
    identity_etag: str
    zlib_etag: str


class RemoteCacheFixtureServer:
    """Real multithreaded loopback HTTP/1.1 server supporting capabilities, Range 206, and fault modes."""

    def __init__(self) -> None:
        self._blobs: dict[tuple[str, str], StoredRepresentation] = {}
        self._fault_mode: str | None = None
        self._fault_triggered_count: int = 0
        self._lock = threading.Lock()
        self._RequestHandler = self._make_handler()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._RequestHandler)
        self.port: int = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def put_blob(self, namespace: str, raw_bytes: bytes, *, zlib_level: int = 6) -> ContentRef:
        digest = hashlib.sha256(raw_bytes).hexdigest()
        zbytes = zlib.compress(raw_bytes, level=zlib_level)
        zhash = hashlib.sha256(zbytes).hexdigest()
        rep = StoredRepresentation(
            raw_bytes=raw_bytes,
            zlib_bytes=zbytes,
            identity_etag=f'"id:{digest}"',
            zlib_etag=f'"rep:zlib:{zhash}:{len(zbytes)}"',
        )
        with self._lock:
            self._blobs[(namespace, digest)] = rep
        return ContentRef(
            namespace=namespace,
            uncompressed_sha256=digest,
            uncompressed_size_bytes=len(raw_bytes),
            artifact_class="cgu_obj",
        )

    def rotate_zlib_representation(self, namespace: str, digest: str, *, new_level: int = 1) -> None:
        """Re-encode compressed representation to change wire length/ETag while preserving uncompressed content."""
        with self._lock:
            old = self._blobs[(namespace, digest)]
            comp = zlib.compressobj(level=new_level)
            zbytes = comp.compress(old.raw_bytes) + comp.flush(zlib.Z_SYNC_FLUSH) + comp.flush()
            zhash = hashlib.sha256(zbytes).hexdigest()
            self._blobs[(namespace, digest)] = StoredRepresentation(
                raw_bytes=old.raw_bytes,
                zlib_bytes=zbytes,
                identity_etag=old.identity_etag,
                zlib_etag=f'"rep:zlib:{zhash}:{len(zbytes)}"',
            )

    def set_fault_mode(self, mode: str | None) -> None:
        with self._lock:
            self._fault_mode = mode
            self._fault_triggered_count = 0

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/v1/capabilities":
                    body = json.dumps(
                        {
                            "protocol_version": PROTOCOL_VERSION,
                            "supported_encodings": ["identity", "zlib"],
                            "supports_range_resume": True,
                            "offset_spaces": sorted(VALID_OFFSET_SPACES),
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                parts = self.path.strip("/").split("/")
                if len(parts) != 4 or parts[0] != "v1" or parts[1] != "cas":
                    self._send_err(404, b"invalid_path")
                    return
                _, _, ns, digest = parts

                with outer._lock:
                    fault = outer._fault_mode
                    trig_idx = outer._fault_triggered_count
                    rep = outer._blobs.get((ns, digest))

                if fault == "stall_timeout":
                    time.sleep(0.20)
                    self._send_err(504, b"stalled")
                    return

                if rep is None:
                    self._send_err(404, b"blob_not_found")
                    return

                enc = self.headers.get("X-Kovar-Encoding", "identity")
                offset_space = self.headers.get("X-Kovar-Offset-Space", "identity_uncompressed")
                if enc == "identity" and offset_space != "identity_uncompressed":
                    self._send_err(400, b"offset_space_mismatch_for_identity")
                    return
                if enc == "zlib" and offset_space != "representation_wire":
                    self._send_err(400, b"offset_space_mismatch_for_zlib")
                    return
                if enc not in {"identity", "zlib"}:
                    self._send_err(400, b"unsupported_encoding")
                    return

                payload = rep.raw_bytes if enc == "identity" else rep.zlib_bytes
                etag = rep.identity_etag if enc == "identity" else rep.zlib_etag

                range_hdr = self.headers.get("Range")
                if_range = self.headers.get("If-Range")
                start = 0
                status = 200

                if range_hdr is not None:
                    if if_range is not None and if_range != etag:
                        start = 0
                        status = 200
                    else:
                        if not range_hdr.startswith("bytes=") or not range_hdr.endswith("-"):
                            self._send_err(416, b"invalid_range")
                            return
                        start = int(range_hdr[len("bytes=") : -1])
                        if start < 0 or start >= len(payload):
                            self._send_err(416, b"range_not_satisfiable")
                            return
                        status = 206

                slice_bytes = bytearray(payload[start:])
                if fault == "bitflip_once" and trig_idx == 0 and len(slice_bytes) > 8:
                    with outer._lock:
                        outer._fault_triggered_count += 1
                    slice_bytes[len(slice_bytes) // 2] ^= 0x5A

                if fault in {"truncate_once", "truncate_then_reencode"} and trig_idx == 0 and len(slice_bytes) > 16:
                    with outer._lock:
                        outer._fault_triggered_count += 1
                    if fault == "truncate_then_reencode" and enc == "zlib":
                        outer.rotate_zlib_representation(ns, digest, new_level=1)
                    cutoff = max(8, len(slice_bytes) // 2)
                    self.send_response(status)
                    self.send_header("ETag", etag)
                    self.send_header("X-Kovar-Encoding", enc)
                    self.send_header("X-Kovar-Offset-Space", offset_space)
                    self.send_header("Content-Length", str(len(slice_bytes)))
                    if status == 206:
                        self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(bytes(slice_bytes[:cutoff]))
                    self.wfile.flush()
                    return

                self.send_response(status)
                self.send_header("ETag", etag)
                self.send_header("X-Kovar-Encoding", enc)
                self.send_header("X-Kovar-Offset-Space", offset_space)
                self.send_header("Content-Length", str(len(slice_bytes)))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(bytes(slice_bytes))

            def _send_err(self, code: int, msg: bytes) -> None:
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(msg)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(msg)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

        return Handler


def atomic_publish_cas(cas_dir: Path, expected_sha256: str, raw_bytes: bytes) -> Path:
    """Verify full content digest before sealing and renaming into local CAS."""
    actual = hashlib.sha256(raw_bytes).hexdigest()
    if actual != expected_sha256:
        raise ValueError(f"CAS digest mismatch: expected {expected_sha256}, got {actual}")
    cas_dir.mkdir(parents=True, exist_ok=True)
    target = cas_dir / expected_sha256
    with tempfile.NamedTemporaryFile(dir=cas_dir, prefix=f"{expected_sha256}.tmp.", delete=False) as tf:
        tf.write(raw_bytes)
        tf.flush()
        tmp_path = Path(tf.name)
    tmp_path.chmod(0o444)
    tmp_path.replace(target)
    return target


def fetch_or_recompute(
    server_url: str,
    cref: ContentRef,
    *,
    encoding: str,
    override_offset_space: str | None = None,
    link_profile: LinkProfile | None = None,
    timeout_sec: float = 0.08,
    cas_dir: Path,
    local_recompute_fn: Callable[[], bytes],
) -> dict[str, Any]:
    """Fetch artifact with Range resume + strict offset-space/ETag checks, degrading cleanly to local recompute."""
    offset_space = override_offset_space or (
        "identity_uncompressed" if encoding == "identity" else "representation_wire"
    )
    url = f"{server_url}/v1/cas/{cref.namespace}/{cref.uncompressed_sha256}"
    wire_buf = bytearray()
    active_etag: str | None = None
    remote_requests = 0
    remote_wire_bytes = 0
    resumed_206 = False
    etag_rotated_restarted = False
    fallback_reason: str | None = None

    t0 = time.perf_counter_ns()
    for _attempt in range(2):
        headers = {
            "X-Kovar-Encoding": encoding,
            "X-Kovar-Offset-Space": offset_space,
        }
        if len(wire_buf) > 0 and active_etag is not None:
            headers["Range"] = f"bytes={len(wire_buf)}-"
            headers["If-Range"] = active_etag

        req = urllib.request.Request(url, headers=headers, method="GET")
        remote_requests += 1
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                status = resp.status
                resp_etag = resp.headers.get("ETag")
                try:
                    chunk = resp.read()
                    truncated = False
                except http.client.IncompleteRead as inc:
                    chunk = inc.partial
                    truncated = True

                remote_wire_bytes += len(chunk)
                if link_profile is not None:
                    time.sleep(link_profile.transfer_delay_sec(len(chunk)))

                if status == 200 and len(wire_buf) > 0:
                    etag_rotated_restarted = True
                    wire_buf.clear()
                elif status == 206:
                    resumed_206 = True

                active_etag = resp_etag
                wire_buf.extend(chunk)
                if truncated:
                    continue
                break
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            fallback_reason = f"transport_or_http_error:{type(exc).__name__}"
            break

    if fallback_reason is None:
        try:
            raw_bytes = bytes(wire_buf) if encoding == "identity" else zlib.decompress(bytes(wire_buf))
            if len(raw_bytes) != cref.uncompressed_size_bytes:
                raise ValueError("uncompressed_size_mismatch")
            atomic_publish_cas(cas_dir, cref.uncompressed_sha256, raw_bytes)
            wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
            return {
                "source": "remote_cache",
                "fallback_reason": None,
                "resumed_206": resumed_206,
                "etag_rotated_restarted": etag_rotated_restarted,
                "remote_requests": remote_requests,
                "remote_wire_bytes": remote_wire_bytes,
                "uncompressed_bytes": len(raw_bytes),
                "wall_ms": wall_ms,
            }
        except Exception as exc:  # noqa: BLE001
            fallback_reason = f"integrity_or_decode_error:{type(exc).__name__}"

    recomputed = local_recompute_fn()
    atomic_publish_cas(cas_dir, cref.uncompressed_sha256, recomputed)
    wall_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    return {
        "source": "local_recompute_fallback",
        "fallback_reason": fallback_reason,
        "resumed_206": resumed_206,
        "etag_rotated_restarted": etag_rotated_restarted,
        "remote_requests": remote_requests,
        "remote_wire_bytes": remote_wire_bytes,
        "uncompressed_bytes": len(recomputed),
        "wall_ms": wall_ms,
    }


def select_cost_aware_strategy(
    cref: ContentRef,
    link: LinkProfile,
    *,
    est_local_compile_ms: float,
    est_compression_ratio: float = 0.28,
    ewma_consecutive_faults: int = 0,
) -> str:
    if ewma_consecutive_faults >= 2:
        return "local_recompute"
    """Break-even net-cost selector comparing predicted remote RTT+transfer+inflate vs local compile."""
    if cref.uncompressed_size_bytes < 65536 and link.rtt_ms >= 25.0:
        return "local_recompute"
    wire_est = cref.uncompressed_size_bytes * est_compression_ratio
    remote_est_ms = link.rtt_ms + (wire_est * 8.0 / (link.bandwidth_mbps * 1000.0)) + (
        cref.uncompressed_size_bytes / (350.0 * 1024.0)
    )
    if remote_est_ms < 0.85 * est_local_compile_ms:
        return "remote_zlib"
    return "local_recompute"
