"""Real TLS/wire integration; native POSIX runs the Windows TLS engine too."""
import contextlib
from pathlib import Path
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import zlib

PROBE = OPENSSL = None
MAGIC = 0x53424F4B
AUTH = b"\x22" * 32 + b"\x11" * 32
HEADER = struct.Struct("<IHHIIQII")


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def command(*args, cwd):
    result = subprocess.run([OPENSSL, *args], cwd=cwd, capture_output=True, text=True, timeout=15)
    require(result.returncode == 0, result.stderr)


def certificates(root):
    for name in ("ca", "rogue-ca"):
        command("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-nodes", "-days", "2", "-subj", f"/CN={name}", "-keyout", f"{name}.key",
                "-out", f"{name}.pem", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=root)
    (root / "index").write_text("")
    (root / "serial").write_text("01\n")
    (root / "ca.cnf").write_text(
        "[ca]\ndefault_ca=issuer\n[issuer]\nunique_subject=no\ndatabase=index\n"
        "serial=serial\nnew_certs_dir=.\ndefault_md=sha256\ndefault_days=1\npolicy=policy\n"
        "[policy]\ncommonName=supplied\n[server]\nbasicConstraints=CA:FALSE\n"
        "extendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n"
        "[client]\nbasicConstraints=CA:FALSE\nextendedKeyUsage=clientAuth\n")
    specs = [("server", "keel-obsd", "ca", "server"),
             ("trusted", "keel-agent", "ca", "client"),
             ("wrong-name", "other-agent", "ca", "client"),
             ("duplicate-name", "keel-agent/CN=keel-agent", "ca", "client"),
             ("expired", "keel-agent", "ca", "client"),
             ("expired-server", "keel-obsd", "ca", "server"),
             ("wrong-purpose", "keel-agent", "ca", "server"),
             ("rogue", "keel-agent", "rogue-ca", "client")]
    for name, cn, ca, purpose in specs:
        command("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                "-subj", f"/CN={cn}", "-keyout", f"{name}.key", "-out", f"{name}.csr", cwd=root)
        dates = ["-startdate", "20010101000000Z", "-enddate", "20010102000000Z"] if "expired" in name else []
        command("ca", "-batch", "-notext", "-config", "ca.cnf", "-cert", f"{ca}.pem",
                "-keyfile", f"{ca}.key", "-extensions", purpose, "-in", f"{name}.csr",
                "-out", f"{name}.pem", *dates, cwd=root)


@contextlib.contextmanager
def server(root, cert="server", probe=None, expected_served=None):
    mode = "server" if expected_served is None else "shutdown"
    process = subprocess.Popen([probe or PROBE, mode, str(root / f"{cert}.pem"),
                                str(root / f"{cert}.key"), str(root / "ca.pem")],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        line = process.stdout.readline().strip()
        if not line:
            raise AssertionError(process.communicate(timeout=3)[1])
        yield process, int(line)
    finally:
        if process.poll() is None:
            process.stdin.write("d\n")
            process.stdin.flush()
        try:
            out, err = process.communicate(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise AssertionError("server did not shut down within its I/O budget")
        require(process.returncode == 0, out + err)
        if expected_served is not None:
            require(out.splitlines() == [f"served {expected_served}", "stopped"],
                    f"unexpected successful serve count: {out!r}")


def connect(root, port, identity="trusted", ca="ca", hostname="127.0.0.1", tls12=False):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(str(root / f"{ca}.pem"))
    if identity:
        context.load_cert_chain(str(root / f"{identity}.pem"), str(root / f"{identity}.key"))
    if tls12:
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    raw = socket.create_connection(("127.0.0.1", port), timeout=2)
    try:
        return context.wrap_socket(raw, server_hostname=hostname)
    except BaseException:
        raw.close()
        raise


def frame(op=2, body=AUTH, flags=0, status=0, crc=True):
    data = HEADER.pack(MAGIC, 1, op, len(body), flags, 42, status, 0) + body
    checksum = zlib.crc32(data) if crc else 1
    return data[:28] + struct.pack("<I", checksum) + body


def exact(stream, size):
    result = b""
    while len(result) < size:
        part = stream.recv(size - len(result))
        require(part, "truncated TLS reply")
        result += part
    return result


def exchange(root, port, request=None):
    with connect(root, port) as stream:
        data = frame() if request is None else request
        # Deliberately fragment both header and payload at the TLS record boundary.
        for start in range(0, len(data), 7):
            stream.sendall(data[start:start + 7])
        header = exact(stream, HEADER.size)
        magic, version, op, size, flags, request_id, status, checksum = HEADER.unpack(header)
        require((magic, version, op, request_id) == (MAGIC, 1, HEADER.unpack(data[:32])[2], 42), "wire identity")
        body = exact(stream, size)
        require(zlib.crc32(header[:28] + b"\0" * 4 + body) == checksum, "wire CRC")
        # suppress_ragged_eofs=False makes a bare TCP close fail this check.
        stream.suppress_ragged_eofs = False
        require(stream.recv(1) == b"", "missing TLS close_notify")
        stream.unwrap().close()
        return status, flags, body


def unacknowledged_shutdown(stream, stall):
    stream.sendall(frame())
    header = exact(stream, HEADER.size)
    fields = HEADER.unpack(header)
    require(fields[6] == 0, "trusted request failed before shutdown")
    body = exact(stream, fields[3])
    require(zlib.crc32(header[:28] + b"\0" * 4 + body) == fields[7], "wire CRC")
    stream.suppress_ragged_eofs = False
    require(stream.recv(1) == b"", "missing server close_notify")
    # Reading close_notify does not send the acknowledgement; only unwrap does.
    # Either close TCP now, or keep it open until the server's deadline expires.
    if stall:
        with socket.socket(fileno=stream.detach()) as raw:
            raw.settimeout(2)
            require(raw.recv(1) == b"", "shutdown timeout left TCP open")


def shutdown_results(root):
    with server(root, expected_served=1) as (_, port):
        require(exchange(root, port)[0] == 0, "acknowledged shutdown")
    for stall in (False, True):
        with server(root, expected_served=0) as (_, port):
            with connect(root, port) as stream:
                unacknowledged_shutdown(stream, stall)
    # The shared client returns its reply and destroys its stream without a
    # close_notify acknowledgement. Its valid replies must not imply serve success.
    with server(root, expected_served=0) as (_, port):
        shared_client(root, port)


def rejected(root, port, **options):
    try:
        with connect(root, port, **options) as stream:
            stream.sendall(frame(op=1, body=b""))
            require(stream.recv(1) == b"", "unauthenticated peer received application data")
    except (ssl.SSLError, ConnectionError):
        pass


def shared_client(root, port, success=True, host="127.0.0.1", ca="ca"):
    result = subprocess.run([PROBE, "client", str(port), host, str(root / "trusted.pem"),
                             str(root / "trusted.key"), str(root / f"{ca}.pem")],
                            capture_output=True, text=True, timeout=8)
    require((result.returncode == 0) == success, result.stdout + result.stderr)


def unicode_deployment(root):
    if sys.platform != "win32":
        return

    def libraries(probe):
        result = subprocess.run([str(probe), "libraries", str(root / "server.pem"),
                                 str(root / "server.key"), str(root / "ca.pem")],
                                capture_output=True, text=True, encoding="utf-8", timeout=8)
        require(result.returncode == 0, result.stdout + result.stderr)
        paths = [Path(line) for line in result.stdout.splitlines()]
        require(len(paths) == 2, "expected the loaded OpenSSL pair")
        return paths

    source = Path(PROBE).resolve()
    deployed = root / "deployment-\u6d4b\u8bd5-\U0001f9ed"
    deployed.mkdir()
    probe = deployed / source.name
    shutil.copy2(source, probe)
    # Preserve any compiler runtime dependencies shipped beside the probe.
    for dependency in source.parent.glob("*.dll"):
        shutil.copy2(dependency, deployed / dependency.name)
    for dependency in libraries(source):
        shutil.copy2(dependency, deployed / dependency.name)
    require(all(path.parent.resolve() == deployed.resolve() for path in libraries(probe)),
            "OpenSSL fell back instead of loading beside the Unicode executable")
    with server(root, probe=str(probe)) as (_, port):
        require(exchange(root, port)[0] == 0, "Unicode deployment mTLS exchange")
        rejected(root, port, identity="wrong-name")
        require(exchange(root, port)[0] == 0, "Unicode deployment credential rejection recovery")


def run(root):
    certificates(root)
    unicode_deployment(root)
    shutdown_results(root)
    with server(root) as (process, port):
        require(exchange(root, port)[0] == 0, "trusted overview")
        shared_client(root, port)
        shared_client(root, port, False, ca="rogue-ca")
        shared_client(root, port, False, host="localhost")
        for identity in (None, "rogue", "expired", "wrong-name", "duplicate-name", "wrong-purpose"):
            rejected(root, port, identity=identity)
            require(exchange(root, port)[0] == 0, f"recovery after {identity}")
        rejected(root, port, ca="rogue-ca")
        rejected(root, port, hostname="localhost")
        rejected(root, port, tls12=True)
        require(exchange(root, port, frame(body=AUTH[:-1] + b"\x10"))[0] == 3, "bad token")
        require(exchange(root, port, frame(body=b"\x23" + AUTH[1:]))[0] == 3, "bad build ID")

        # Real lease lifecycle over TLS, including admission replay and ring release.
        predicate = struct.pack("<BBBBIq", 2, 0, 0, 0, 0, 1) + struct.pack("<BBBBIq", 13, 0, 0, 0, 0, 0)
        payload = AUTH + b"\x01" * 16 + struct.pack("<QII", 4_000_000_000, 11, 2) + predicate
        status, flags, lease = exchange(root, port, frame(3, payload, 0x100))
        require((status, flags, len(lease)) == (0, 0x200, 16), "fresh lease admission")
        require(exchange(root, port, frame(3, payload, 0x100)) == (0, 0x400, lease), "replayed lease")
        require(exchange(root, port, frame(6, AUTH + lease[:8]))[0] == 0, "lease close")
        require(exchange(root, port, frame(3, payload, 0x100))[0] == 4, "retired replay")

        for data in (frame(crc=False), frame(flags=1), frame(status=3),
                     HEADER.pack(MAGIC, 1, 2, 65537, 0, 42, 0, 0)):
            try:
                with connect(root, port) as stream:
                    stream.sendall(data)
                    require(stream.recv(1) == b"", "malformed frame accepted")
            except (ssl.SSLError, ConnectionError):
                pass

        # A peer that sends no handshake, or only part of a frame, cannot monopolize the listener.
        with socket.create_connection(("127.0.0.1", port), timeout=2) as stalled:
            require(stalled.recv(1) == b"", "handshake timeout")
        with connect(root, port) as stalled:
            stalled.sendall(frame()[:5])
            require(stalled.recv(1) == b"", "frame timeout")
        require(exchange(root, port)[0] == 0, "recovery after stalled peers")
        process.stdin.write("r\n")
        process.stdin.flush()
        restarted = int(process.stdout.readline())
        require(exchange(root, restarted)[0] == 0, "listener restart")
        # Request shutdown with a stalled handshake already accepted.
        with socket.create_connection(("127.0.0.1", restarted), timeout=2):
            time.sleep(0.03)
            start = time.monotonic()
            process.stdin.write("d\n")
            process.stdin.flush()
            require(process.stdout.readline().strip() == "stopped", "destroy did not finish")
            require(time.monotonic() - start < 2, "shutdown exceeded budget")
            require(process.wait(timeout=2) == 0, "server exit")
        try:
            socket.create_connection(("127.0.0.1", restarted), timeout=0.2).close()
            raise AssertionError("destroy left the listener open")
        except ConnectionRefusedError:
            pass

    with server(root, "expired-server") as (_, port):
        rejected(root, port)
        shared_client(root, port, False)
    print("dwu-054: mTLS interoperability, credential rejection, wire checks and shutdown passed")


if __name__ == "__main__":
    PROBE, OPENSSL = sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix="keel-dwu054-") as directory:
        run(Path(directory))
