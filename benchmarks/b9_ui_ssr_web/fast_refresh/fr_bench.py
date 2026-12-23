"""Drive the real dev daemon and the offline ESM rebundle baseline."""

from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
import json
import os
import queue
import re
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time


HERE = os.path.dirname(__file__)
TIMEOUT = 30


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_sse_frame(response, sock, deadline, *, require_event=False):
    """Read one SSE frame, skipping comments and continuing past heartbeats."""
    fields = {}
    data = []

    def read_line():
        remaining = deadline - time.monotonic()
        require(remaining > 0, "timed out waiting for preview SSE event")
        sock.settimeout(remaining)
        line = response.readline()
        require(line and time.monotonic() <= deadline,
                "timed out waiting for preview SSE event")
        return line.rstrip(b"\r\n")

    while True:
        line = read_line()
        if not line:
            if data or b"event" in fields or b"id" in fields:
                if data:
                    fields[b"data"] = b"\n".join(data)
                return fields
            if require_event:
                continue
            return fields
        if line.startswith(b":"):
            continue
        name, separator, value = line.partition(b":")
        if separator and value.startswith(b" "):
            value = value[1:]
        if name == b"data":
            data.append(value)
        elif name in (b"event", b"id"):
            require(name not in fields, f"duplicate preview SSE {name.decode()} field")
            fields[name] = value


@contextmanager
def preview_events(port):
    sock = socket.create_connection(("127.0.0.1", port), timeout=TIMEOUT)
    response = None
    try:
        sock.sendall(
            b"GET /events?generation=0 HTTP/1.1\r\n"
            + f"Host: 127.0.0.1:{port}\r\n".encode()
            + b"Accept: text/event-stream\r\nConnection: close\r\n\r\n")
        response = sock.makefile("rb")
        require(response.readline().startswith(b"HTTP/1.1 200 "),
                "could not subscribe to Kova preview SSE")
        headers = {}
        while True:
            line = response.readline()
            require(line, "preview SSE closed during response headers")
            line = line.rstrip(b"\r\n")
            if not line:
                break
            name, _, value = line.partition(b":")
            headers[name.lower()] = value.strip().lower()
        require(headers.get(b"content-type", b"").startswith(b"text/event-stream"),
                "preview SSE returned the wrong content type")
        yield sock, response
    finally:
        if response is not None:
            response.close()
        sock.close()


def view_data(package, edit=0):
    suffix = f"-edit-{edit:04}" if edit else ""
    return {"text": f"bench-p{package:03}{suffix}", "padding": package + 1 + edit}


def kova_source(package, edit=0, imports=""):
    data = view_data(package, edit)
    return (
        f"package p{package:03}\nimport x.ui\n{imports}"
        f"pub @x.ui.view fn card_{package:03}() -> UiNode {{\n"
        f'    return Text(TextProps {{ text: Rx.const("{data["text"]}"), '
        f'style: Style {{ padding: Edges.all({data["padding"]}) }} }})\n'
        "}\n"
    )


def node_source(package, edit=0):
    return f"export const card{package:03} = () => ({json.dumps(view_data(package, edit))})\n"


def make_workspace(workspace, packages, engine):
    source = workspace / "src"
    source.mkdir(parents=True)
    if engine == "kova":
        (workspace / "mod.kova").write_text('Mod {name: "p000", version: "0.1.0"}\n')
        imports = "".join(f"import p{i:03}.{{card_{i:03}}}\n" for i in range(1, packages))
        (source / "main.kova").write_text(kova_source(0, imports=imports) + "fn main() -> i64 { return 0 }\n")
        for i in range(1, packages):
            (source / f"p{i:03}.kova").write_text(kova_source(i))
    else:
        imports = "".join(f'import {{card{i:03}}} from "./p{i:03}.mjs"\n' for i in range(packages))
        exports = "export const views = [" + ", ".join(f"card{i:03}" for i in range(packages)) + "]\n"
        (source / "main.mjs").write_text(imports + exports)
        for i in range(packages):
            (source / f"p{i:03}.mjs").write_text(node_source(i))
    return source


@contextmanager
def agent(args, work, env):
    with tempfile.TemporaryFile(dir=work) as stderr:
        process = subprocess.Popen(
            args, cwd=work, env=env, stdout=subprocess.PIPE, stderr=stderr, start_new_session=True,
        )
        messages = queue.Queue()

        def receive():
            for line in process.stdout:
                messages.put((time.perf_counter_ns(), line))
            messages.put((None, b""))

        thread = threading.Thread(target=receive, daemon=True)
        thread.start()

        def next_message():
            try:
                timestamp, line = messages.get(timeout=TIMEOUT)
            except queue.Empty as exc:
                raise ValueError(f"timed out waiting for {args[0]}") from exc
            require(line, f"{args[0]} exited before emitting an event")
            return timestamp, json.loads(line)

        try:
            yield next_message
        except (OSError, ValueError) as exc:
            stderr.seek(0)
            diagnostic = stderr.read().decode(errors="replace").strip()
            raise ValueError(f"{args[0]} refresh: {exc}" + (f"\n{diagnostic}" if diagnostic else "")) from exc
        finally:
            # The dispatcher starts kova-ui as a child. Close the whole group
            # so descendants release the event pipe before the reader is joined.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            thread.join(timeout=5)
            if thread.is_alive() or process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
            thread.join()
            process.stdout.close()


def request(port, path, *, timeout=TIMEOUT):
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        require(response.status == 200, f"preview {path} returned HTTP {response.status}")
        return response.getheader("X-Keel-Generation"), response.read()
    finally:
        connection.close()


def kview_payload(wire):
    """Read the HTML and CSS referenced by the published KVW1 HTML section."""
    header = struct.Struct("<4sHHIIIQHH")
    directory = struct.Struct("<4sIII")
    require(len(wire) >= header.size, "truncated KVW1 header")
    magic, major, minor, features, _, length, _, count, reserved = header.unpack_from(wire)
    end = header.size + count * directory.size
    require((magic, major, minor, length, reserved) == (b"KVW1", 1, 0, len(wire), 0)
            and features & 1 and end <= len(wire), "invalid KVW1 header")
    sections = {}
    for offset in range(header.size, end, directory.size):
        tag, start, size, entries = directory.unpack_from(wire, offset)
        require(tag not in sections and start % 4 == 0 and end <= start <= len(wire) - size,
                "invalid KVW1 section bounds")
        sections[tag] = (wire[start:start + size], entries)

    require(b"STRP" in sections and b"HTML" in sections, "KVW1 SSR sections missing")
    pool, count = sections[b"STRP"]
    strings = []
    position = 0
    for _ in range(count):
        require(position + 4 <= len(pool), "truncated KVW1 string length")
        size, = struct.unpack_from("<I", pool, position)
        position += 4
        require(position + size <= len(pool), "truncated KVW1 string")
        strings.append(pool[position:position + size].decode("utf-8"))
        position += size
    require(position == len(pool), "trailing KVW1 string bytes")
    html, count = sections[b"HTML"]
    require(count == 2 and len(html) == 16, "invalid KVW1 HTML section size")
    fragments, styles, fragment, style = struct.unpack("<IIII", html)
    require(fragments == styles == 1 and max(fragment, style) < len(strings), "invalid KVW1 HTML indexes")
    match = re.fullmatch(r'<span class="([ a-z0-9_]+)">([a-z0-9-]+)</span>', strings[fragment])
    require(match is not None, "unexpected KVW1 SSR fragment")
    classes, text = match.groups()
    padding = [(name, int(size)) for name, size in re.findall(r"\.(k_[0-9a-f]+)\{padding:(\d+)px\}", strings[style])]
    require(len(padding) == 1 and padding[0][0] in classes.split(), "missing KVW1 padding rule")
    return {"text": text, "padding": padding[0][1]}


def verify_kova_event(response, sock, port, event, edit):
    require(event.get("event") == "fast_refresh_path0" and event.get("path") == "path0"
            and event.get("generation") == edit and event.get("last_good_generation") == edit,
            f"expected Kova Path 0 generation {edit}, received {event}")
    deadline = time.monotonic() + TIMEOUT
    frame = read_sse_frame(response, sock, deadline, require_event=True)
    require(frame.get(b"id") == str(edit).encode()
            and frame.get(b"event") == b"fast_refresh_path0",
            "preview SSE did not publish the expected Path 0 event")
    require(b"data" in frame, "preview SSE event has no payload")
    record = json.loads(frame[b"data"])
    ids = record.get("dirty_views", [])
    require(record.get("generation") == edit and record.get("kview_url") == "/patch.kview"
            and len(ids) == 1 and ids[0].isdigit(), "expected one dirty view in the latest Kova patch")
    remaining = deadline - time.monotonic()
    require(remaining > 0, "timed out waiting for Kova patch")
    generation, wire = request(port, f"/patch.kview?view_id={ids[0]}", timeout=remaining)
    require(generation == str(edit), "Kova patch has the wrong HTTP generation")
    received = time.perf_counter_ns()
    return kview_payload(wire), received


def node_views(node, bundle, event, edit, work, env):
    expected = "hmr_patch" if edit else "hmr_ready"
    require(event.get("event") == expected and event.get("generation") == edit,
            f"expected Node HMR generation {edit}, received {event}")
    bundle_data = bundle.read_bytes()
    require(hashlib.sha256(bundle_data).hexdigest() == event.get("sha256"),
            "Node bundle does not match its published digest")
    received = time.perf_counter_ns()
    output = subprocess.run(
        [node, "--input-type=module", "-e",
         'import {pathToFileURL} from "node:url";'
         'const {views} = await import(pathToFileURL(process.argv[1]));'
         'console.log(JSON.stringify(views.map(view => view())))', bundle],
        cwd=work, env=env, check=True, capture_output=True, timeout=TIMEOUT,
    )
    return json.loads(output.stdout), received


def saves(next_message, leaf, source, verify, packages, rounds, warmup, iterations):
    measurements = []
    checksums = []
    edit = 0
    staging = leaf.with_suffix(".next")
    for round_index in range(-warmup, rounds):
        times = []
        values = []
        for _ in range(iterations):
            edit += 1
            data = source(packages - 1, edit)
            # Vary the save phase relative to kova ui dev's fixed 40 ms poll.
            time.sleep((edit * 17 % 40) / 1000)
            start = time.perf_counter_ns()
            staging.write_text(data)
            staging.replace(leaf)
            _, event = next_message()
            actual, received = verify(event, edit)
            require(actual == view_data(packages - 1, edit), f"wrong rendered payload for save {edit}")
            times.append((received - start) / 1e6)
            values.append(actual)
        if round_index >= 0:
            measurements.append(times)
            checksums.append(hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest())
    return measurements, checksums


def run_refresh(kova, node, work, env, rounds, warmup, smoke):
    results = {}
    package_counts = (20, 50) if smoke else (50, 200)
    iterations = 3 if smoke else 20
    for packages in package_counts:
        root = work / f"refresh-{packages}"
        root.mkdir()
        kova_workspace = root / "kova"
        node_workspace = root / "node"
        kova_src = make_workspace(kova_workspace, packages, "kova")
        node_src = make_workspace(node_workspace, packages, "node")
        with agent([kova, "ui", "dev", kova_workspace, "--port", "0", "--agent-stream"], root, env) as next_message:
            _, ready = next_message()
            require(ready.get("event") == "dev_ready" and ready.get("generation") == 0,
                    f"Kova dev failed to start: {ready}")
            port = ready["port"]
            generation, css = request(port, "/app.css")
            require(generation == "0" and sorted(map(int, re.findall(rb"\{padding:(\d+)px\}", css)))
                    == list(range(1, packages + 1)), "Kova did not load all workspace packages")
            with preview_events(port) as (sse_socket, response):
                initial = read_sse_frame(response, sse_socket, time.monotonic() + TIMEOUT)
                require(b"event" not in initial and b"data" not in initial,
                        "unexpected initial preview SSE event")
                verify = lambda event, edit: verify_kova_event(response, sse_socket, port, event, edit)
                kova_runs, kova_hashes = saves(
                    next_message, kova_src / f"p{packages - 1:03}.kova",
                    kova_source, verify, packages, rounds, warmup, iterations,
                )

        bundle = root / "patch.mjs"
        with agent([node, os.path.join(HERE, "node_hmr_baseline.mjs"), node_src / "main.mjs", bundle],
                   root, env) as next_message:
            expected = [view_data(i) for i in range(packages)]
            _, ready = next_message()
            ready_views, _ = node_views(node, bundle, ready, 0, root, env)
            require(ready_views == expected,
                    "Node did not load all workspace packages")

            def verify_node(event, edit):
                views, received = node_views(node, bundle, event, edit, root, env)
                require(len(views) == packages and views[:-1] == expected[:-1],
                        "Node rebundle changed an untouched package")
                return views[-1], received

            baseline, baseline_hashes = saves(next_message, node_src / f"p{packages - 1:03}.mjs",
                                              node_source, verify_node, packages, rounds, warmup, iterations)
        require(kova_hashes == baseline_hashes, "Kova and Node patch payloads differ")
        results[str(packages)] = {
            "kova_path0": kova_runs, "node_rebundle": baseline, "patch_payload_sha256": kova_hashes,
        }
    return results
