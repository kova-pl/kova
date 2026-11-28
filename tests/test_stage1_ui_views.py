import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.request import urlopen


COMPILER = Path(sys.argv[1]).resolve()
if len(sys.argv) == 2:
    WIRE_TEST = COMPILER.with_name("keelc_view_wire_tests" + COMPILER.suffix)
    FIXTURES = Path(__file__).resolve().with_name("stage1_conformance")
else:
    WIRE_TEST, FIXTURES = map(Path, sys.argv[2:])


def compile_source(*args, expected=0, env=None, compiler=COMPILER):
    result = subprocess.run([compiler, *args], capture_output=True, text=True, env=env)
    assert result.returncode == expected, (args, result.stdout, result.stderr)
    return result.stdout


def emit_view(source, output, env=None):
    compile_source("ui", "check", source, f"--emit-view-hir={output}", env=env)
    subprocess.run([WIRE_TEST, "--round-trip", output], check=True)
    return [json.loads(line) for line in output.read_text().splitlines()]


def check_basic(temp):
    fixture = FIXTURES / "ui_view_basic.keel"
    analysis = temp / "analysis.json"
    compile_source("check", fixture, f"--emit-analysis={analysis}", "--analysis-filter=x.ui.view")
    report = json.loads(analysis.read_text())
    panel, = report["functions"]
    assert panel["qualified_name"] == "conformance.ui_view_basic.panel"
    assert panel["annotations"][0]["qualified_name"] == "x.ui.view"
    props, = [record for record in report["structs"] if record["link_name"] == "PanelProps"]
    assert [(field["name"], field["type"], field["has_default"]) for field in props["fields"]] == [
        ("title", "Rx[String]", False),
        ("opacity", "f32", True),
        ("bg", "ColorToken", True),
        ("items", "i32", True),
    ]
    for source in (fixture, FIXTURES / "core_i5_pos_view_local.keel"):
        snapshot = json.loads(compile_source("check", source, "--emit-sema-json"))
        assert not snapshot["diagnostics"], snapshot["diagnostics"]
        assert "ui_views" not in snapshot
    assert compile_source("run", fixture) == fixture.with_suffix(".stdout").read_text()

    unit, = emit_view(fixture, temp / "panel.jsonl")
    debug, = emit_view(fixture, temp / "panel-debug.jsonl", env={**os.environ, "KEEL_KIR_LOCS": "1"})
    assert unit == debug
    assert unit["schema"] == "keel.view_hir.v1"
    assert unit["module"] == "conformance.ui_view_basic" and unit["fn_name"] == "panel"
    assert unit["target_abi_id"] in (65540, 65544)
    entry, then, otherwise = unit["templates"]
    assert [node["primitive"] for node in entry["nodes"]] == [0, 3, 7, 6]
    assert [node["boundary_flags"] for node in entry["nodes"]] == [1, 3, 1, 0]
    root = entry["nodes"][0]
    assert root["dirty_tier"] == 3
    assert root["source_span"]["line"] == 20
    props = {p["property_id"]: p["value"]["bits"] for p in unit["style_constants"][root["style_idx"]]["props"]}

    def f32_bits(value):
        return struct.unpack("<I", struct.pack("<f", value))[0]

    assert props[7] == 2 and props[10] == f32_bits(120)
    assert props[16] == f32_bits(8) and props[18] == f32_bits(12)
    assert [bag["platform_mask"] for bag in root["platform_bags"]] == [1, 23]
    assert [(edge["kind"], edge["index"]) for edge in root["children"]] == [(1, 1), (0, 1)]
    assert root["children"][0]["else_template"] == 2
    assert root["children"][0]["expression"][0]["value"]["bits"] == 1
    assert then["nodes"][0]["boundary_flags"] == 0
    for branch, text in [(then, "Hello from ViewHIR"), (otherwise, "Hidden")]:
        leaf, = branch["nodes"]
        assert leaf["primitive"] == 1
        label, = [p["value"]["text"] for p in leaf["props"] if p["property_id"] == 9]
        assert label == text


def check_base_controls(temp):
    fixture = FIXTURES / "ui_base_controls.keel"
    assert compile_source("run", fixture) == fixture.with_suffix(".stdout").read_text()

    source = temp / "base.keel"
    source.write_text("package x.ui\nstruct LocalProps { children: []i64 }\n")
    diagnostics = json.loads(compile_source(
        "check", source, "--format=json", expected=1
    ))["diagnostics"]
    assert [d["code"] for d in diagnostics] == ["E0906"], diagnostics


def check_reactive_capabilities(temp):
    fixture = FIXTURES / "ui_reactive_graph.keel"
    assert compile_source("run", fixture) == fixture.with_suffix(".stdout").read_text()

    def rejects(name, body, code, message):
        source = temp / f"rx_{name}.keel"
        source.write_text("import x.ui\n" + body + "\n")
        diagnostics = json.loads(compile_source(
            "check", source, "--format=json", expected=1
        ))["diagnostics"]
        assert any(
            d["code"] == code and message in d["message"] and d["file"] == source.name
            for d in diagnostics
        ), (name, diagnostics)

    for token in ("TrackCtx", "ReadCtx", "WriteCtx"):
        rejects(f"forge_{token}", f"fn probe() {{ let _ = {token} {{}} }}",
                "E0212", f"cannot construct struct `{token}` with private field")

    rejects("untracked", """
fn probe(read: ReadCtx, signal: SignalHandle) -> Option[i64] {
    return read.get_i64(signal)
}
""", "E0201", "unknown method `get_i64` on ReadCtx")

    rejects("read_write", """
fn probe(read: ReadCtx, signal: SignalHandle) {
    let _ = read.set_i64(signal, 2)
}
""", "E0201", "unknown method `set_i64` on ReadCtx")

    rejects("immutable_write", """
fn probe(write: WriteCtx, signal: SignalHandle) {
    let _ = write.set_i64(signal, 2)
}
""", "E0203", "requires a mutable receiver")

    rejects("compute_write", """
fn probe(mut write: WriteCtx, signal: SignalHandle) {
    let _ = write.create_memo(|cx: TrackCtx, _: i64| {
        let _ = cx.set_i64(signal, 2)
        return 0
    }, 0)
}
""", "E0201", "unknown method `set_i64` on TrackCtx")

    rejects("alias_write", """
fn probe(mut write: WriteCtx, signal: SignalHandle) {
    let _ = write.create_effect(|_: TrackCtx, _: i64| {
        let mut alias = write
        let _ = alias.set_i64(signal, 2)
        return 0
    }, |_: WriteCtx, _: i64, _: i64| {}, 0)
}
""", "E0712", "a closure capturing an `@view` cannot escape its local scope")

    rejects("copy_owner", """
fn probe() {
    let graph = ReactiveGraph.create()
    let alias = graph
    alias.destroy()
    graph.destroy()
}
""", "E0713", "implicit copy of `@unique` value `graph`")

    rejects("bind_without_track", """
fn probe(read: ReadCtx) {
    let _ = Rx[i64].bind(3, read, |_: TrackCtx| 2)
}
""", "E0202", "expected TrackCtx, found ReadCtx")


def check_dependency_ui_override(temp):
    dependency = temp / "dependency"
    ui = dependency / "src/ui.keel"
    ui.parent.mkdir(parents=True)
    ui.write_text("""package x.ui

@annotation(targets: [.fn])
pub struct view {}

pub struct UiNode { pub text: String }
pub struct TextProps { pub text: String }
pub fn Text(props: TextProps) -> UiNode {
    return UiNode { text: "dependency label" }
}
""")
    (dependency / "keel.mod").write_text('{name: "custom_ui", version: "0.1.0"}\n')
    for alias in ("x", "vendor"):
        app = temp / f"override-{alias}"
        source = app / "src/main.keel"
        source.parent.mkdir(parents=True)
        (app / "keel.mod").write_text(
            f'{{name: "app", deps: {{{alias}: {{package: "custom_ui", path: "../dependency"}}}}}}\n'
        )
        source.write_text(f"""import {alias}.ui

@x.ui.view fn screen() -> UiNode {{
    return Text(TextProps {{ text: "call-site label" }})
}}

fn main() {{
    println(screen().text)
}}
""")
        compile_source("fetch", app)
        assert compile_source("run", source) == "dependency label\n"
        analysis = app / "analysis.json"
        compile_source("check", source, f"--emit-analysis={analysis}", "--analysis-filter=x.ui.view")
        ui_source, = [item for item in json.loads(analysis.read_text())["sources"] if item["package"] == "x.ui"]
        assert ui_source.get("from_dependency") and not ui_source.get("from_bundled"), ui_source
        output = app / "view.jsonl"
        diagnostics = json.loads(compile_source(
            "ui", "check", source, f"--emit-view-hir={output}", "--format=json", expected=1
        ))["diagnostics"]
        error, = diagnostics
        assert error["code"] == "E_UI_VIEW_HIR" and error["line"] == 4
        assert "overridden UI builder `Text`" in error["message"]
        assert not output.exists()


def check_flex_boundaries(temp):
    source = temp / "flex_boundaries.keel"
    source.write_text("""import x.ui

@x.ui.view fn centered_row() -> UiNode {
    return Row(RowProps { style: Style { width: 160, height: 80, align: Align.Center }, children: [
        Text(TextProps { text: Rx.const("auto"), style: Style { flex: 1.0 } }),
        Container(ContainerProps { style: Style { flex: 1.0 }, children: [
            Text(TextProps { text: Rx.const("nested") }),
        ] }),
        Text(TextProps { text: Rx.const("fixed"), style: Style { flex: 1.0, height: 20 } }),
    ] })
}

@x.ui.view fn centered_column() -> UiNode {
    return Column(ColumnProps { style: Style { width: 160, height: 80, align: Align.Center }, children: [
        Text(TextProps { text: Rx.const("auto"), style: Style { flex: 1.0 } }),
        Text(TextProps { text: Rx.const("fixed"), style: Style { flex: 1.0, width: 20 } }),
    ] })
}

@x.ui.view fn stretched_row() -> UiNode {
    return Row(RowProps { style: Style { width: 160, height: 80 }, children: [
        Text(TextProps { text: Rx.const("stretched"), style: Style { flex: 1.0 } }),
    ] })
}

@x.ui.view fn intrinsic_row() -> UiNode {
    return Row(RowProps { style: Style { width: 160 }, children: [
        Text(TextProps { text: Rx.const("auto"), style: Style { flex: 1.0 } }),
    ] })
}
""")
    units = emit_view(source, temp / "flex_boundaries.jsonl")
    assert {
        unit["fn_name"]: [node["boundary_flags"] for node in unit["templates"][0]["nodes"]]
        for unit in units
    } == {
        "centered_row": [1, 0, 0, 0, 1],
        "centered_column": [1, 0, 1],
        "stretched_row": [1, 1],
        "intrinsic_row": [0, 0],
    }


def check_color_tokens(temp):
    source = temp / "colors.keel"
    source.write_text("""import x.ui

@x.ui.view fn colors() -> UiNode {
    return Column(ColumnProps { children: [
        Text(TextProps { text: Rx.const("default") }),
        Text(TextProps {
            text: Rx.const("accent"),
            color: ColorToken.Accent,
            style: Style { bg: ColorToken.Accent, border_color: ColorToken.BorderSubtle },
        }),
    ] })
}
""")
    unit, = emit_view(source, temp / "colors.jsonl")
    _, default, accent = unit["templates"][0]["nodes"]
    for node, expected in [(default, 0x172033FF), (accent, 0x2563EBFF)]:
        color, = [p["value"] for p in node["props"] if p["property_id"] == 5]
        assert color == {"codec_id": 4, "bits": expected, "text": ""}
    style = unit["style_constants"][accent["style_idx"]]["props"]
    colors = {p["property_id"]: p["value"] for p in style if p["property_id"] in (4, 6)}
    assert colors == {
        4: {"codec_id": 4, "bits": 0x2563EBFF, "text": ""},
        6: {"codec_id": 4, "bits": 0xDCE2ECFF, "text": ""},
    }


def check_call_spans(temp):
    source = temp / "spans.keel"
    source.write_text("""import x.ui

@x.ui.view fn spans() -> UiNode {
    return Column(ColumnProps { children: [
        Text(TextProps { text: Rx.const("same") }),
        Text(TextProps { text: Rx.const("same") }),
        When(WhenProps {
            cond: Rx.const(true),
            then_view: || Text(TextProps { text: Rx.const("same") }),
            else_view: || Text(TextProps { text: Rx.const("same") }),
        }),
    ] })
}
""")
    unit, = emit_view(source, temp / "spans.jsonl")
    spans = [
        (node["source_span"]["line"], node["source_span"]["col"])
        for template in unit["templates"]
        for node in template["nodes"]
        if node["primitive"] == 1
    ]
    assert spans == [(5, 9), (6, 9), (9, 27), (10, 27)], spans


def check_diagnostics():
    cases = {
        "effect_polymorphism": ("E0802", "requires unconditional `@no_suspend`"),
        "extern": ("E_UI_VIEW_SUBSET", "a call to an extern C function"),
        "external_write": ("E_UI_VIEW_SUBSET", "a write to external mutable state"),
        "kind": ("E0801", "`@view` cannot target enum"),
        "suspend": ("E_UI_SUSPENDING_VIEW", "cannot call suspendable function `ui_view_suspend_neg.wait`"),
        "unsafe": ("E_UI_VIEW_SUBSET", "an unsafe block"),
        "while": ("E_UI_VIEW_SUBSET", "a while loop"),
        "write_ctx_alias": ("E_UI_VIEW_SUBSET", "a write to external mutable state"),
        "builtin_fn": ("E0801", "`@view` cannot target fn"),
    }
    for name, (code, message) in cases.items():
        source = FIXTURES / f"ui_view_{name}_neg.keel"
        diagnostics = json.loads(compile_source(
            "ui", "check", source, "--format=json", expected=1
        ))["diagnostics"]
        assert any(
            d["code"] == code and message in d["message"]
            and Path(d["file"]).name == source.name and d["line"] > 0 and d["col"] > 0
            for d in diagnostics
        ), (name, diagnostics)

    for name in ("signal_get", "named_effect", "named_effect_alias", "pure_setter"):
        compile_source("check", FIXTURES / f"ui_view_{name}.keel")

    for name in ("core_i5_pos_view_local", "ui_view_tracked"):
        fixture = FIXTURES / f"{name}.keel"
        assert compile_source("run", fixture) == fixture.with_suffix(".stdout").read_text()
    assert compile_source("run", FIXTURES / "lang3_closures_sugar.keel") == ""

    for name, code in [
        ("core_i5_neg_view_new", "E0712"),
        ("core_i5_neg_view_escape", "E0712"),
        ("core_i37_neg_view_storage", "E0712"),
        ("enum_dyn_trait_neg", "E0712"),
        ("wb56_neg_comptime_view", "E0811"),
    ]:
        diagnostics = json.loads(compile_source(
            "check", FIXTURES / f"{name}.keel", "--format=json", expected=1
        ))["diagnostics"]
        assert any(d["code"] == code for d in diagnostics), (name, diagnostics)


def check_child_contract(temp):
    child = temp / "child.keel"
    child_source = """package child
import x.ui
pub @x.ui.view fn title() -> UiNode {
    return Text(TextProps { text: Rx.const("first") })
}
"""
    child.write_text(child_source)
    parent = temp / "parent.keel"
    parent.write_text("""package parent
import child
import x.ui
@x.ui.view fn page() -> UiNode {
    return Column(ColumnProps { children: [title()] })
}
""")
    output = temp / "package.jsonl"
    exports = compile_source("check", child, "--emit-bmeta")
    contract = json.loads(exports)
    title, = contract["summary"]["fns"]
    assert title["name"] == "title"
    assert {"name": "x.ui.view", "args": []} in title["annotations"]

    def read_units():
        return {record["fn_name"]: record for record in emit_view(parent, output)}

    before = read_units()
    imported, = before["page"]["child_imports"]
    assert imported == {
        "name": "child.title",
        "child_view_id": before["title"]["view_id"],
        "bmeta_contract_hash": int(contract["fingerprint"], 16),
    }
    root, = before["page"]["templates"][0]["nodes"]
    assert [(child["kind"], child["index"]) for child in root["children"]] == [(3, 0)]
    child.write_text(child_source.replace("first", "second"))
    after = read_units()
    assert after["title"] != before["title"]
    assert after["page"] == before["page"]

    child.unlink()
    child.with_suffix(".bmeta").write_text(exports)
    assert read_units() == {"page": before["page"]}


def check_bare_view_refresh(temp):
    project = temp / "bare-view-refresh"
    project.mkdir()
    source = project / "main.keel"
    before = """import x.ui.{view, Text, TextProps, UiNode, Rx}

@view fn page() -> UiNode {
    return Text(TextProps { text: Rx.const("bare view before") })
}
"""
    source.write_text(before)
    tool = COMPILER.with_name("keel-ui" + COMPILER.suffix)
    with subprocess.Popen([tool, "dev", project, "--agent-stream"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        line = Queue()
        reader = Thread(target=lambda: line.put(process.stdout.readline()), daemon=True)
        reader.start()
        try:
            first = line.get(timeout=30)
            assert first, process.stderr.read()
            ready = json.loads(first)
            assert ready["event"] == "dev_ready", ready
            url = f"http://127.0.0.1:{ready['port']}/"

            def html():
                with urlopen(url, timeout=3) as response:
                    return response.read()

            assert b"bare view before" in html()
            edited = source.with_suffix(".new")
            edited.write_text(before.replace("bare view before", "bare view after"))
            edited.replace(source)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if b"bare view after" in html():
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("bare view body edit did not publish a Fast Refresh patch")
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            reader.join(timeout=5)


def check_independent_preview_state(temp):
    project = temp / "independent-state"
    project.mkdir()
    entry = project / "main.keel"
    entry.write_text("""import x.ui

@x.ui.state struct Independent {
    unsupported: u8,
}

@x.ui.view fn page() -> UiNode {
    return Text(TextProps { text: Rx.const("preview") })
}
""")
    result = subprocess.run(
        [COMPILER, "ui", "dev", project, "--once", "--agent-stream"],
        capture_output=True, text=True, timeout=30)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "E_UI_STATE_LAYOUT" in result.stderr and "unsupported" in result.stderr, result.stderr
    assert "dev_ready" not in result.stdout, result.stdout


def check_reactive_fields(temp):
    project = temp / "reactive-preview"
    project.mkdir()
    source = project / "reactive.keel"
    source.write_text("""package reactive
import x.ui

struct State {
    enabled: bool,
    label: SignalHandle,
    branch: SignalHandle,
    caption: String = "Field initial value & static storage",
}

@x.ui.view fn reactive(state: ref State) -> UiNode {
    return Column(ColumnProps { children: [
        Text(TextProps { text: Rx[String].from_signal(state.label, "Signal initial value & text") }),
        When(WhenProps {
            cond: Rx[bool].from_signal(state.branch, true),
            then_view: || Canvas(CanvasProps {}),
            else_view: || Canvas(CanvasProps {}),
        }),
        Text(TextProps { text: Rx.const(Rx[String].from_signal(state.label, "initial").peek_once()) }),
        Text(TextProps { text: Rx.const(state.caption) }),
    ] })
}
""")
    unit, = emit_view(source, temp / "reactive.jsonl")
    assert [(f["codec_id"], f["field_id"], f["offset"], f["width"], f["align"]) for f in unit["field_imports"]] == [
        (9, 1, 4, 8, 4),
        (9, 2, 12, 8, 4),
        (8, 3, 24, 24, 8),
    ]
    root, label, snapshot, caption = unit["templates"][0]["nodes"]
    assert not snapshot["rx_bindings"]
    initial, = [p["value"]["text"] for p in snapshot["props"] if p["property_id"] == 9]
    assert initial == "initial"
    read, = label["rx_bindings"][0]["expression"]
    assert read["op"] == 2 and read["import_idx"] == 0
    branch, = [edge for edge in root["children"] if edge["kind"] == 1]
    assert branch["expression"][0]["op"] == 2 and branch["expression"][0]["import_idx"] == 1
    read, = caption["rx_bindings"][0]["expression"]
    assert read["op"] == 1 and read["import_idx"] == 2

    web = temp / "reactive-web"
    compile_source("ui", "build", source, "--target=web", "-o", web)
    html = (web / "index.html").read_text(encoding="utf-8")
    assert "Signal initial value &amp; text" in html, html
    assert "Field initial value &amp; static storage" in html, html
    ready = json.loads(compile_source("ui", "dev", project, "--once", "--agent-stream"))
    assert ready["event"] == "dev_ready", ready


def check_each(temp):
    source = temp / "items.keel"
    source.write_text("""package items
import x.ui
@x.ui.view fn rows() -> UiNode {
    let items = ListItems[i64].from_array[2]([1, 2])
    return Each(EachProps[i64, i64] {
        items: Rx.const(items),
        key: |item| item,
        render: |item| Text(TextProps { text: Rx.const("row") }),
    })
}
""")
    unit, = emit_view(source, temp / "items.jsonl")
    entry, repeated = unit["templates"]
    edge, = entry["nodes"][0]["children"]
    assert edge["kind"] == 2 and edge["index"] == repeated["template_id"]
    assert edge["expression"][0]["value"] == {"codec_id": 4, "bits": 2, "text": ""}
    assert repeated["nodes"][0]["primitive"] == 1


def check_image(temp):
    source = temp / "image.keel"
    source.write_text("""import x.ui
@x.ui.view fn image() -> UiNode {
    return Image(ImageProps { src: Rx.const("image.png"), alt: "An image" })
}
""")
    unit, = emit_view(source, temp / "image.jsonl")
    node, = unit["templates"][0]["nodes"]
    assert node["primitive"] == 2
    assert {prop["value"]["text"] for prop in node["props"]} >= {"image.png", "An image"}


with TemporaryDirectory(prefix="keel-ui-views-") as work:
    temp = Path(work)
    check_basic(temp)
    check_base_controls(temp)
    check_reactive_capabilities(temp)
    fixture = FIXTURES / "ui_props_basic.keel"
    assert compile_source("run", fixture) == fixture.with_suffix(".stdout").read_text()
    check_dependency_ui_override(temp)
    check_flex_boundaries(temp)
    check_color_tokens(temp)
    check_call_spans(temp)
    check_diagnostics()
    check_child_contract(temp)
    check_bare_view_refresh(temp)
    check_independent_preview_state(temp)
    check_reactive_fields(temp)
    check_each(temp)
    check_image(temp)
