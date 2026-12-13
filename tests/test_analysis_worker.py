import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Thread


COMPILER = Path(sys.argv[1]).resolve()


def export(entry, output, filter_name="", target=""):
    process = subprocess.run(
        [COMPILER, "check", entry, f"--emit-analysis={output}",
         *([f"--analysis-filter={filter_name}"] if filter_name else []),
         *([f"--target={target}"] if target else [])],
        capture_output=True,
        timeout=30,
    )
    assert process.returncode == 0, (process.args, process.stdout, process.stderr)
    return output.read_bytes()


def check_declaration_annotation_layout(source, *expected):
    """Assert annotations are standalone lines, adjacent to their targets."""
    lines = source.splitlines()
    seen = []
    for index, line in enumerate(lines):
        match = re.match(r"(\s*)@([A-Za-z_][A-Za-z0-9_.]*)", line)
        if not match:
            continue
        indent, name = match.groups()
        rest = line[match.end():].lstrip()
        if rest.startswith("("):
            depth = 0
            quote = None
            escaped = False
            for offset, char in enumerate(rest):
                if quote:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                elif char in ('"', "'"):
                    quote = char
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if not depth:
                        assert not rest[offset + 1:].strip(), (index + 1, line)
                        break
            else:
                continue
        else:
            assert not rest, (index + 1, line)
        seen.append(name)
        cursor = index + 1
        while cursor < len(lines):
            target = lines[cursor]
            assert target.strip(), (index + 1, line, "blank line before target")
            nested = re.match(r"(\s*)@[A-Za-z_][A-Za-z0-9_.]*", target)
            if nested and nested.group(1) == indent:
                cursor += 1
                continue
            assert re.match(
                r"\s*(?:(?:pub\s+)?(?:comptime\s+)?(?:extern\s+\"[^\"]+\"\s+)?"
                r"(?:fn|struct|enum|impl|trait)\s+[A-Za-z_][A-Za-z0-9_]*"
                r"|(?:pub\s+)?[A-Za-z_][A-Za-z0-9_]*\s*(?::|,|\())", target
            ), (index + 1, line, target)
            assert len(target) - len(target.lstrip()) == len(indent), (index + 1, line, target)
            break
        else:
            raise AssertionError((index + 1, line, "annotation has no declaration"))
    for name in expected:
        assert name in seen, (name, seen)


def check_annotation_identity(root):
    # The compiler currently requires unique struct names within an import graph.
    # Exercise the same bare schema name in two separate graphs.
    for package in ("demo.ann", "other.ann"):
        project = root / package
        schema = project / package.replace(".", "/")
        schema.parent.mkdir(parents=True)
        schema_source = (
            f"package {package}\n"
            "@annotation(targets: [.fn, .struct])\n"
            "pub struct Foo {}\n"
        )
        check_declaration_annotation_layout(schema_source, "annotation")
        schema.with_suffix(".kova").write_text(schema_source, newline="\n")
        entry = project / "main.kova"
        entry_source = (
            f"package app\nimport {package}.{{Foo}}\n"
            f"@{package}.Foo\nfn qualified() -> i64 {{ return 1 }}\n"
            "@Foo\nfn bare() -> i64 { return 2 }\n"
            "@Foo\nstruct Tagged {}\n"
        )
        check_declaration_annotation_layout(entry_source, "Foo", f"{package}.Foo")
        entry.write_text(entry_source, newline="\n")
        output = project / "analysis.json"
        qualified = export(entry, output, f"{package}.Foo")
        assert qualified == export(entry, output, "Foo")
        report = json.loads(qualified)
        functions = {function["name"]: function for function in report["functions"]}
        assert set(functions) == {"qualified", "bare"}, functions
        for item, spelling in [(functions["qualified"], f"{package}.Foo"),
                               (functions["bare"], "Foo"), (report["structs"][0], "Foo")]:
            annotation, = item["annotations"]
            assert annotation["name"] == spelling, annotation
            assert annotation["qualified_name"] == f"{package}.Foo", annotation
        unrelated = "other.ann" if package == "demo.ann" else "demo.ann"
        excluded = json.loads(export(entry, output, f"{unrelated}.Foo"))
        assert excluded["functions"] == excluded["structs"] == []


def disable_worker_ecoqos(process):
    import ctypes
    from ctypes import wintypes

    # Opt out of Session 0 execution-speed throttling without raising priority.
    # Older Windows versions may lack the API or reject the information class.
    try:
        set_info = ctypes.WinDLL("kernel32").SetProcessInformation
        set_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        set_info.restype = wintypes.BOOL
        # PROCESS_POWER_THROTTLING_STATE v1, control execution speed, disable throttling.
        state = (wintypes.DWORD * 3)(1, 1, 0)
        process_power_throttling = 4
        set_info(int(process._handle), process_power_throttling, ctypes.byref(state), ctypes.sizeof(state))
    except (AttributeError, OSError):
        pass


@contextmanager
def analysis_worker():
    with TemporaryFile() as stderr, subprocess.Popen(
        [COMPILER, "check", "--analysis-worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
    ) as process:
        if os.name == "nt":
            disable_worker_ecoqos(process)
        responses = Queue()

        def read_responses():
            for line in process.stdout:
                responses.put(line)
            responses.put(b"")

        reader = Thread(target=read_responses, daemon=True)
        reader.start()

        def exchange(request):
            line = request if isinstance(request, bytes) else json.dumps(request).encode()
            process.stdin.write(line + b"\n")
            process.stdin.flush()
            reply = responses.get(timeout=30)
            if not reply:
                stderr.seek(0)
                raise AssertionError(stderr.read().decode(errors="replace"))
            return reply, json.loads(reply)

        exchange.pid = process.pid
        try:
            yield exchange
            process.stdin.close()
            assert process.wait(timeout=10) == 0
            assert responses.get(timeout=10) == b""
        finally:
            if process.poll() is None:
                process.kill()
            reader.join(timeout=10)


def check_overlay_parity(root):
    source = root / "src"
    source.mkdir(parents=True)
    manifest = root / "mod.kova"
    manifest.write_text('Mod {name: "app", version: "0.1.0"}\n')
    entry = source / "main.kova"
    entry.write_text("""package app
import leaf.{leaf_value}
import marker
import shared.{Payload, calculate, seed}

const SEED = comptime seed()
fn caller(item: Payload) -> i64 { return calculate(item) + SEED }
fn from_leaf() -> i64 { return leaf_value() }
fn main() -> i64 { return 0 }
""", newline="\n")
    leaf = source / "leaf.kova"
    leaf_original = "package leaf\npub fn leaf_value() -> i64 { return 1 }\n"
    leaf.write_text(leaf_original, newline="\n")
    marker = source / "marker.kova"
    marker.write_text("package marker\npub fn marker_value() -> i64 { return 1 }\n", newline="\n")
    shared = source / "shared.kova"
    shared_original = """package shared
pub comptime fn seed() -> i64 { return 5 }
@annotation(targets: [.fn])
struct tracked {}
pub struct Payload { pub number: i64 }
@tracked
@no_suspend
pub fn calculate(item: Payload) -> i64 { return item.number + 1 }
"""
    check_declaration_annotation_layout(shared_original, "annotation", "tracked", "no_suspend")
    shared.write_text(shared_original, newline="\n")
    leaf_edit = leaf_original.replace("return 1", "return 2")
    shared_edit = """package shared
pub comptime fn seed() -> i64 { return 9 }
@annotation(targets: [.fn])
struct tracked {}
pub struct Payload { pub number: i64, pub flag: bool }
extern "C" fn keel_coro_yield()
@tracked
@io
pub fn calculate(item: Payload) -> i64 {
    unsafe { keel_coro_yield() }
    return item.number + 7
}
"""
    check_declaration_annotation_layout(shared_edit, "annotation", "tracked", "io")
    output = root / "worker.json"
    clean = root / "clean.json"
    request = {"entry": str(entry), "project_root": str(root), "output": str(output)}

    def one_shot_edits(edits):
        originals = {path: path.read_bytes() if path.exists() else None for path in edits}
        try:
            for path, text in edits.items():
                path.write_text(text, newline="\n")
            return export(entry, clean)
        finally:
            for path, data in originals.items():
                if data is None:
                    path.unlink()
                else:
                    path.write_bytes(data)

    with analysis_worker() as send:
        def check(request_id, edits=None, **options):
            message = {**request, "id": request_id, **options}
            if edits:
                message["overlays"] = {str(path): text for path, text in edits.items()}
                message["changed"] = list(message["overlays"])
            raw, response = send(message)
            assert response["id"] == request_id, response
            return raw, response

        def compare(request_id, edits=None):
            _, response = check(request_id, edits)
            assert response["ok"] and response["output"] == str(output), response
            assert response["elapsed_ms"] >= 0
            expected = one_shot_edits(edits or {})
            assert output.read_bytes() == expected
            return json.loads(expected)

        warm = compare("warm")
        compare("leaf overlay", {leaf: leaf_edit})
        compare("empty overlay", {marker: ""})
        edited = compare("shared overlay", {shared: shared_edit})
        old_fns = {item["name"]: item for item in warm["functions"]}
        new_fns = {item["name"]: item for item in edited["functions"]}
        old_call, = old_fns["caller"]["calls"]
        new_call, = new_fns["caller"]["calls"]
        assert not old_call["may_suspend"] and new_call["may_suspend"]
        assert new_fns["caller"]["effects"]["may_suspend"]
        assert old_fns["caller"]["kir_body"] != new_fns["caller"]["kir_body"]
        assert old_fns["calculate"]["kir_body"] != new_fns["calculate"]["kir_body"]
        assert warm["structs"][0]["layout_fingerprint"] != edited["structs"][0]["layout_fingerprint"]

        previous = output.read_bytes()
        for invalid in ("pub fn leaf_value( {", 'pub fn leaf_value() -> i64 { return "bad" }'):
            bad_source = f"package leaf\n{invalid}\n"
            _, failed = check("bad edit", {leaf: bad_source})
            assert failed["ok"] is False and failed["error"], failed
            assert any(item["severity"] == "error" for item in failed["diagnostics"]), failed
            assert output.read_bytes() == previous
            leaf.write_text(bad_source, newline="\n")
            clean_error = subprocess.run(
                [COMPILER, "check", entry, f"--emit-analysis={clean}", "--json"],
                capture_output=True,
                timeout=30,
            )
            leaf.write_text(leaf_original, newline="\n")
            assert clean_error.returncode == 1, clean_error
            assert failed["diagnostics"] == json.loads(clean_error.stdout)["diagnostics"]
        compare("fixed", {leaf: leaf_edit})
        compare("overlays removed")

        _, malformed = send(b"{")
        assert malformed["id"] is None and malformed["ok"] is False and malformed["diagnostics"] == []
        _, wrong_type = check("bad options", overlays=[])
        assert wrong_type["ok"] is False and wrong_type["diagnostics"] == []

        target = "wasm32-unknown-unknown"
        raw, inline = send({"id": "inline", "entry": str(entry), "target": target, "filter": "app"})
        assert inline["ok"] and inline["analysis"]["schema"] == "keel.analysis.v1", inline
        expected = export(entry, clean, "app", target)
        assert b'"analysis":' + expected.rstrip(b"\n") + b"," in raw

        leaf.write_text(leaf_edit, newline="\n")
        compare("on-disk edit")
        leaf.unlink()
        _, missing = check("lost module", changed=[str(leaf)])
        assert missing["ok"] is False and missing["diagnostics"], missing
        compare("restored module in memory", {leaf: leaf_original})
        leaf.write_text(leaf_original, newline="\n")
        compare("restored on disk")

        manifest.write_text("Mod { invalid manifest\n")
        _, failed = check("invalid manifest")
        assert failed["ok"] is False, failed
        manifest.write_text('Mod {name: "app", version: "0.1.1"}\n')
        compare("restored manifest")
        _, shutdown = send({"id": "done", "cmd": "shutdown"})
        assert shutdown == {"id": "done", "ok": True}, shutdown


def check_unsaved_entry(root):
    entry = root / "new.kova"
    text = "package app\nfn main() -> i64 { return 23 }\n"
    with analysis_worker() as send:
        _, result = send({"id": 1, "entry": str(entry), "overlays": {str(entry): text}})
        assert result["ok"], result
        assert not entry.exists()
        entry.write_text(text, newline="\n")
        assert result["analysis"] == json.loads(export(entry, root / "new.json"))
        entry.unlink()
        _, result = send({"id": 2, "entry": str(entry)})
        assert not result["ok"] and result["diagnostics"][0]["code"] == "E0151", result


def check_failed_graph_cache(root):
    root.mkdir()
    entry = root / "main.kova"
    entry.write_text("fn main() {}\n")
    request = {"entry": str(entry)}
    payload = "// " + " " * (1024 * 1024) + "\n"
    with analysis_worker() as send:
        _, original = send({**request, "id": "warm"})
        assert original["ok"], original

        def fail(index):
            name = f"bad{index}"
            (root / f"{name}.kova").write_text(f"package {name}\n" + payload + "pub fn broken(\n")
            _, result = send({**request, "id": index,
                              "overlays": {str(entry): f"import {name}\nfn main() {{}}\n"}})
            assert not result["ok"] and result["diagnostics"], result

        def resident_kib():
            return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(send.pid)], timeout=10))

        fail(0)
        if sys.platform == "darwin" or sys.platform.startswith("linux"):
            fail(1)
            before = resident_kib()
            for index in range(2, 42):
                fail(index)
            assert resident_kib() - before < 24 * 1024, "worker retained source buffers from failed graphs"
        _, recovered = send({**request, "id": "recovered"})
        assert recovered["ok"] and recovered["analysis"] == original["analysis"], recovered


def check_referenced_contracts(root):
    root.mkdir()
    markers_source = """package markers
@annotation(targets: [.fn])
pub struct entrypoint {}
@annotation(targets: [.struct])
pub struct settings {}
pub struct Counter { pub count: i64 }
"""
    check_declaration_annotation_layout(markers_source, "annotation", "annotation")
    (root / "markers.kova").write_text(markers_source, newline="\n")
    entry = root / "main.kova"
    entry_source = """package app
import markers
import leaf.{child}
@markers.settings
struct Settings { count: i64 = 1 }
@markers.entrypoint
fn parent() -> i64 { return child().count }
"""
    check_declaration_annotation_layout(
        entry_source, "markers.settings", "markers.entrypoint"
    )
    entry.write_text(entry_source, newline="\n")
    leaf_source = """package leaf
import markers
@markers.entrypoint
pub fn child() -> Counter { return Counter { count: 42 } }
"""
    check_declaration_annotation_layout(leaf_source, "markers.entrypoint")
    (root / "leaf.kova").write_text(leaf_source, newline="\n")
    selection = "markers.entrypoint,markers.settings"
    full = json.loads(export(entry, root / "full.json", selection))
    assert {"app", "leaf", "markers"} <= {p["name"] for p in full["packages"]}
    assert any(item["qualified_name"] == "app.Settings" for item in full["structs"])
    full["packages"] = [package for package in full["packages"] if package["name"] == "leaf"]
    with analysis_worker() as send:
        _, reply = send({"id": 1, "entry": str(entry), "filter": selection, "referenced_contracts": True})
        assert reply["ok"] and reply["analysis"] == full, reply


def check_warm_edit_latency(project):
    source = project / "src"
    source.mkdir(parents=True)
    (project / "mod.kova").write_text('Mod {name: "p000", version: "0.1.0"}\n')
    entry = source / "main.kova"
    entry.write_text("package p000\n" + "".join(f"import p{i:03}.{{value_{i:03}}}\n" for i in range(1, 50))
                     + "fn main() -> i64 { return value_017() }\n")

    def module(package, value):
        return f"package p{package:03}\npub fn value_{package:03}() -> i64 {{ return {value} }}\n"

    for i in range(1, 50):
        (source / f"p{i:03}.kova").write_text(module(i, i))
    edited = source / "p017.kova"
    output = project / "worker.json"
    request = {"entry": str(entry), "project_root": str(project), "output": str(output)}

    def measure():
        # Overlay offsets are measured in LF source bytes.
        edited.write_text(module(17, 17), newline="\n")
        samples = []
        with analysis_worker() as send:
            for index in range(41):
                message = {**request, "id": index}
                if index:
                    message.update(overlays={str(edited): module(17, 100 + index)}, changed=[str(edited)])
                start = time.perf_counter_ns()
                _, response = send(message)
                elapsed = (time.perf_counter_ns() - start) / 1_000_000
                assert response["ok"] and response["id"] == index, response
                if index:
                    samples.append(elapsed)
            edited.write_text(module(17, 140), newline="\n")
            assert output.read_bytes() == export(entry, project / "clean.json")
            assert len(json.loads(output.read_bytes())["packages"]) == 50
            # Closing stdin also exits successfully.

        p50 = statistics.median(samples)
        return p50, sorted(samples)[math.ceil(0.95 * len(samples)) - 1], len(samples)

    # NTFS overhead and scheduling jitter affect both local and CI Windows hosts.
    budget_ms = 250 if os.name == "nt" else 130
    # Parallel ctest can inject a transient scheduler/disk spike into one batch.
    for attempt in range(2):
        p50, p95, count = measure()
        print(f"50-package warm edit attempt {attempt + 1} ({count} requests) "
              f"P50 {p50:.2f} ms, P95 {p95:.2f} ms", flush=True)
        if p95 <= budget_ms:
            break
    assert p95 <= budget_ms, f"warm edit P95 {p95:.2f} ms exceeds {budget_ms} ms"


class WorkerDirectory(TemporaryDirectory):
    def cleanup(self):
        deadline = time.monotonic() + 5
        delay = 0.05
        while True:
            try:
                return super().cleanup()
            except PermissionError:
                remaining = deadline - time.monotonic()
                if os.name != "nt" or remaining <= 0:
                    raise
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, 0.2)


with WorkerDirectory(prefix="keel-analysis-worker-") as temporary:
    root = Path(temporary).resolve()
    check_annotation_identity(root)
    check_overlay_parity(root / "parity")
    check_unsaved_entry(root)
    check_failed_graph_cache(root / "failed-graphs")
    check_referenced_contracts(root / "referenced-contracts")
    check_warm_edit_latency(root / "latency")
