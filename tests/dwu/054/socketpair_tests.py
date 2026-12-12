"""Run the real accepted-socket TLS path without needing a TCP bind."""
import contextlib
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import time

import run_tests as tls

PROBE, OPENSSL = sys.argv[1:]


def frame(opcode=tls.OVERVIEW, body=tls.AUTH, *, flags=0, status=tls.OK, crc=True):
    data = tls.Frame(opcode, body, flags, status=status).encode()
    if crc:
        return data
    return data[:28] + bytes(4) + data[32:]


@contextlib.contextmanager
def connection(root, served, identity="trusted", cert="server", ca="ca", hostname="127.0.0.1",
               tls12=False, raw=False):
    parent, child = socket.socketpair()
    parent.settimeout(2)
    process = subprocess.Popen([PROBE, str(root / f"{cert}.pem"), str(root / f"{cert}.key"),
                                str(root / "ca.pem"), str(child.fileno())],
                               pass_fds=(child.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    child.close()
    stream = parent
    established = False
    try:
        if not raw:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(str(root / f"{ca}.pem"))
            if identity:
                context.load_cert_chain(str(root / f"{identity}.pem"), str(root / f"{identity}.key"))
            if tls12:
                context.maximum_version = ssl.TLSVersion.TLSv1_2
            stream = context.wrap_socket(parent, server_hostname=hostname)
        established = True
        yield stream
    except (ssl.SSLError, ConnectionError):
        if served:
            raise
        if not established:
            yield None
    finally:
        stream.close()
        out, err = process.communicate(timeout=3)
        tls.require(process.returncode == (0 if served else 1), (out + err).decode())


def run(root):
    tls.certificates(root, OPENSSL)
    for request, expected in ((frame(), tls.OK), (frame(tls.MANIFEST, b""), tls.OK),
                              (frame(body=tls.AUTH[:-1] + b"\x10"), tls.DENIED),
                              (frame(body=b"\x23" + tls.AUTH[1:]), tls.DENIED)):
        with connection(root, True) as stream:
            for start in range(0, len(request), 7):
                stream.sendall(request[start:start + 7])
            header = tls.exact(stream, 32)
            size, status = tls.HEADER.unpack(header)[3], tls.HEADER.unpack(header)[6]
            tls.require(status == expected, "unexpected authorization status")
            body = tls.exact(stream, size)
            tls.require(tls.zlib.crc32(header[:28] + b"\0" * 4 + body) == tls.HEADER.unpack(header)[7], "CRC")
            stream.suppress_ragged_eofs = False
            tls.require(stream.recv(1) == b"", "missing TLS close_notify")
            stream.unwrap().close()
    for stall in (False, True):
        with connection(root, False) as stream:
            stream.sendall(frame())
            tls.require(tls.receive_frame(stream).status == tls.OK, "unexpected authorization status")
            if stall:
                tls.require(stream.recv(1) == b"", "missing TLS close_notify")
            time.sleep(0.35)
    for options in ({"identity": None}, {"identity": "rogue"}, {"identity": "expired"},
                    {"identity": "wrong-name"}, {"identity": "duplicate-name"},
                    {"identity": "wrong-purpose"}, {"cert": "expired-server"},
                    {"ca": "rogue-ca"}, {"hostname": "localhost"}, {"tls12": True}):
        with connection(root, False, **options) as stream:
            if stream is not None:
                stream.sendall(frame(tls.MANIFEST, b""))
                tls.require(stream.recv(1) == b"", "rejected peer received data")
    for request in (frame(crc=False), frame(flags=1), frame(status=tls.DENIED),
                    tls.HEADER.pack(tls.MAGIC, 1, tls.OVERVIEW, 65537, 0, 42, 0, 0), frame()[:5]):
        with connection(root, False) as stream:
            stream.sendall(request)
            tls.require(stream.recv(1) == b"", "invalid frame accepted")
    start = time.monotonic()
    with connection(root, False, raw=True) as stream:
        tls.require(stream.recv(1) == b"", "stalled handshake was not closed")
    tls.require(time.monotonic() - start < 2, "handshake exceeded budget")
    print("dwu-054 socketpair: authenticated TLS, rejection, wire authorization and close_notify passed")


with tempfile.TemporaryDirectory(prefix="keel-dwu054-pair-") as directory:
    run(Path(directory))
