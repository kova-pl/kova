import hashlib
import json
import re
import struct
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


COMPILER = Path(sys.argv[1]).resolve()
FIXTURES = Path(__file__).resolve().with_name("stage1_conformance")


def run(*args, expected=0, cwd=None):
    process = subprocess.run([COMPILER, *args], capture_output=True, text=True, cwd=cwd)
    assert process.returncode == expected, (args, process.stdout, process.stderr)
    return process.stdout


def export(source, output, *flags):
    run("check", f"--emit-analysis={output}", *flags, source)
    return json.loads(output.read_bytes())


def by_name(records):
    return {record["qualified_name"]: record for record in records}


def unversioned_host_triple(triple):
    arch, vendor, os_and_environment = triple.split("-", 2)
    os_name = os_and_environment.split("-", 1)[0]
    if os_name.startswith(("macosx", "darwin")):
        return f"{arch}-apple-darwin"
    return f"{arch}-{vendor}-{os_name}"


def terms(body):
    if isinstance(body, list):
        yield body
        for operand in body:
            yield from terms(operand)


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


def check_schema(temp):
    source = temp / "sample.kova"
    source.write_text("""package demo.analysis

@annotation(targets: [.fn, .struct, .enum])
struct inspect {
    label: String = "",
}

@inspect(label: "entry")
struct Record {
    pub header: Header,
    count: i64 = 20 + 22,
    flag: bool = true,
    maybe: Option[i64] = Some(7),
    modes: [2]i32 = [1, -2],
    tag: Mode = .Known,
    text: String = "雪\\n",
}

struct Header { kind: Mode, serial: i32 = -13 }
@repr(.u8)
enum Mode { Known, Unknown(i64) }
struct Scratch { id: i32 }
struct Irrelevant { token: i64 }

extern "C" fn abs(value: i32) -> i32

@inspect(label: "walk")
fn walk(record: Record) -> i64 {
    let scratch = Scratch { id: 2 }
    let mut n = 0
    while n < record.count {
        n += unsafe { abs(scratch.id) } as i64
    }
    return n
}

fn skip() -> String {
    return "while unsafe extern"
}

fn main() {
    let record = Record { header: Header { kind: .Known } }
    print_i64(walk(record))
}
""", encoding="utf-8", newline="\n")
    check_declaration_annotation_layout(source.read_text(encoding="utf-8"), "annotation", "inspect", "repr", "inspect")
    unfiltered = temp / "full.json"
    filtered = temp / "filtered.json"
    report = export(source, unfiltered)
    assert report["schema"] == "keel.analysis.v1"
    assert report["compiler_version"] == run("--version").split()[1]
    assert str(report["pointer_bytes"]) in ("4", "8")
    assert report["target_triple"]
    assert report["sources"] == [{
        "id": 0,
        "path": source.name,
        "package": "demo.analysis",
        "content_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }]

    small = export(source, filtered, "--analysis-filter=demo.analysis.inspect")
    assert filtered.stat().st_size < unfiltered.stat().st_size
    assert {entry["name"] for entry in small["functions"]} == {"walk"}, small["functions"]
    assert set(by_name(small["structs"])) == {
        "demo.analysis.Record", "demo.analysis.Header", "demo.analysis.Scratch",
    }
    assert export(source, temp / "bare-filter.json", "--analysis-filter=inspect") == small
    group = export(source, temp / "package.json", "--analysis-filter=demo")
    # The unfiltered report also includes the implicitly loaded prelude.
    expected_group = dict(report)
    expected_group["packages"] = [p for p in report["packages"] if p["name"] != "std.prelude"]
    expected_group["functions"] = [f for f in report["functions"] if f["package"] != "std.prelude"]
    assert group == expected_group
    missing = export(source, temp / "missing.json", "--analysis-filter=demo.an")
    assert not missing["structs"] and not missing["enums"] and not missing["functions"]

    mode, = small["enums"]
    assert mode["qualified_name"] == "demo.analysis.Mode"
    assert [(case["name"], case["tag"], case["payload_types"]) for case in mode["variants"]] == [
        ("Known", 0, []), ("Unknown", 1, ["i64"]),
    ]
    records = by_name(small["structs"])
    record = records["demo.analysis.Record"]
    assert record["annotations"][0]["arguments"] == [{"name": "label", "source": '"entry"'}]
    assert re.fullmatch(r"[0-9a-f]{64}", record["layout_fingerprint"])
    fields = {field["name"]: field for field in record["fields"]}
    assert fields["header"]["pub"] and not fields["header"]["has_default"]
    assert fields["header"]["type_ref"] == records["demo.analysis.Header"]["type_ref"]
    assert fields["count"]["default_bytes_hex"] == "2a00000000000000"
    assert fields["flag"]["default_bytes_hex"] == "01"
    assert fields["maybe"]["default_bytes_hex"] == "01000000000000000700000000000000"
    assert fields["modes"]["default_bytes_hex"] == "01000000feffffff"
    assert fields["text"]["default_encoding"] == "utf8"
    assert fields["text"]["default_bytes_hex"] == "e99baa0a"
    assert all(field["default_eval_error"] is None for field in fields.values())

    walk, = small["functions"]
    assert walk["return_type"] == "i64"
    assert [(param["name"], param["type"]) for param in walk["params"]] == [("record", "Record")]
    assert walk["effects"]["has_while"] and walk["effects"]["has_unsafe"] and walk["effects"]["has_extern_c"]
    assert not walk["effects"]["may_suspend"]
    raw = source.read_bytes()
    for key, start, end in [
        ("while_spans", b"while n", b"}"),
        ("unsafe_spans", b"unsafe {", b"}"),
        ("extern_spans", b"abs(", b")"),
    ]:
        site, = walk["effects"][key]
        spelling = raw[site["offset"]:site["end_offset"]]
        assert spelling.startswith(start) and spelling.endswith(end), (key, spelling)
        assert raw.splitlines()[site["line"] - 1][site["col"] - 1:].startswith(start)

    call, = walk["calls"]
    assert (call["callee"], call["resolved_pkg"], call["may_suspend"]) == ("demo.analysis.abs", "demo.analysis", False)
    assert call["term"] in list(terms(walk["kir_body"]))
    assert any(node[:2] == ["struct", "Scratch"] for node in terms(walk["kir_body"]))
    assert not by_name(report["functions"])["demo.analysis.skip"]["effects"]["has_while"]

    # Both build entry points produce the same typed document as check.
    binary = temp / ("program.exe" if sys.platform == "win32" else "program")
    for prefix in (["build"], []):
        out = temp / "build.json"
        run(*prefix, source, f"--emit-analysis={out}", "--analysis-filter=inspect", "-o", binary, "--opt=0", cwd=temp)
        assert binary.is_file()
        assert out.read_bytes() == filtered.read_bytes()

    run("check", "--analysis-filter=inspect", source, expected=2)
    bad = temp / "syntax.json"
    run("check", f"--emit-analysis={bad}", "--syntax-only", source, expected=2)
    assert not bad.exists()


def check_type_package(temp):
    source = temp / "types.kova"
    source.write_text("""package demo.types

@repr(.c)
struct Record { value: i64 }

fn main() {}
""", newline="\n")
    check_declaration_annotation_layout(source.read_text(), "repr")
    report = export(source, temp / "types.json", "--analysis-filter=repr")
    assert not report["functions"] and not report["symbols"]
    record, = report["structs"]
    package, = report["packages"]
    assert package["name"] == record["package"] == "demo.types"
    assert re.fullmatch(r"[0-9a-f]{16}", package["bmeta_contract_hash"])


def check_target(temp):
    source = temp / "target.kova"
    source.write_text("""package demo.layout
@repr(.c)
struct Pointer {
    mark: u8,
    address: * const u8,
    count: usize = 5,
}
@repr(.packed)
struct Packed {
    one: u8,
    two: i32,
    @repr(align: 4)
    three: i16,
}
@repr(.c, align: 8)
struct Aligned { small: u8 }
fn main() {
    print_i64(std.meta.size_of[* const u8]())
}
""", newline="\n")
    check_declaration_annotation_layout(source.read_text(), "repr", "repr", "repr", "repr")
    native = export(source, temp / "native.json")
    host_flag = f"--target={native['target_triple']}"
    binary = temp / ("layout.exe" if sys.platform == "win32" else "layout")
    built = temp / "native-build.json"
    run("build", source, host_flag, f"--emit-analysis={built}", "-o", binary)
    assert json.loads(built.read_bytes()) == native
    assert int(subprocess.check_output([binary])) == native["pointer_bytes"] == struct.calcsize("P")

    host_equivalent = unversioned_host_triple(native["target_triple"])
    equivalent_binary = temp / ("equivalent.exe" if sys.platform == "win32" else "equivalent")
    equivalent_built = temp / "equivalent-build.json"
    run("build", source, f"--target={host_equivalent}", f"--emit-analysis={equivalent_built}",
        "-o", equivalent_binary)
    assert json.loads(equivalent_built.read_bytes()) == native
    assert int(subprocess.check_output([equivalent_binary])) == native["pointer_bytes"]

    for target in ("i386-unknown-linux-gnu", "wasm32-unknown-unsupported"):
        rejected = temp / "rejected.json"
        output = temp / "rejected-bin"
        run("build", source, f"--target={target}", f"--emit-analysis={rejected}", "-o", output, expected=2)
        assert not rejected.exists() and not output.exists()

    wasm32 = export(source, temp / "wasm32.json", "--target=wasm32-unknown-unknown")
    assert wasm32["pointer_bytes"] == 4 and wasm32["target_triple"] == "wasm32-unknown-unknown"
    wasm64 = export(source, temp / "wasm64.json", "--target=wasm64-unknown-unknown")
    assert wasm64["pointer_bytes"] == 8
    for doc, width in ((wasm32, 4), (wasm64, 8)):
        table = by_name(doc["structs"])
        pointer = table["demo.layout.Pointer"]
        assert (pointer["size_bytes"], pointer["align_bytes"]) == (width * 3, width)
        assert [field["offset_bytes"] for field in pointer["fields"]] == [0, width, width * 2]
        assert pointer["fields"][2]["default_bytes_hex"] == "05" + "00" * (width - 1)
        aligned = table["demo.layout.Aligned"]
        assert (aligned["size_bytes"], aligned["align_bytes"], aligned["align"]) == (8, 8, 8)
        packed = table["demo.layout.Packed"]
        assert (packed["size_bytes"], packed["align_bytes"], packed["align"]) == (12, 4, None)
        assert [(field["offset_bytes"], field["align_bytes"]) for field in packed["fields"]] == [
            (0, 1), (1, 1), (8, 4),
        ]
    assert by_name(wasm32["structs"])["demo.layout.Pointer"]["layout_fingerprint"] != (
        by_name(wasm64["structs"])["demo.layout.Pointer"]["layout_fingerprint"]
    )
    run("run", FIXTURES / "meta_target_layout.kova")


def check_effects(temp):
    source = temp / "effects.kova"
    source.write_text("""package demo.effects
extern "C" fn keel_coro_yield()

fn suspend_here() {
    unsafe { keel_coro_yield() }
}

fn call_twice() {
    suspend_here()
    suspend_here()
}

fn invoke(callback: fn()) {
    callback()
}

fn open[T](item: T) {
    let mut n = 0
    while n < 1 { n += 1 }
}
""", newline="\n")
    report = export(source, temp / "effects.json")
    functions = by_name(report["functions"])
    twice = functions["demo.effects.call_twice"]
    assert twice["effects"]["may_suspend"]
    assert all(site["callee"] == "demo.effects.suspend_here" and site["may_suspend"] for site in twice["calls"])
    first, second = twice["calls"]
    assert first["term"] == second["term"] and first["span"]["offset"] < second["span"]["offset"]
    dynamic, = functions["demo.effects.invoke"]["calls"]
    assert dynamic["dispatch"] == "indirect" and dynamic["callee"] is None and dynamic["may_suspend"]
    generic = functions["demo.effects.open"]
    assert generic["is_generic"] and generic["kir_body"] is None
    loop, = generic["effects"]["while_spans"]
    assert source.read_bytes()[loop["offset"]:loop["end_offset"]] == b"while n < 1 { n += 1 }"


def check_mutable_call(temp):
    source = temp / "mutable.kova"
    source.write_text("""package demo.mutable

fn advance(mut value: i64) -> i64 {
    value += 1
    return value
}

fn main() -> i64 {
    let mut value = 40
    let unchanged = advance(value)
    return unchanged + advance(mut value)
}
""", newline="\n")
    report = export(source, temp / "mutable.json")
    functions = by_name(report["functions"])
    caller = functions["demo.mutable.main"]
    ordinary, lowered = caller["calls"]
    base_link = functions["demo.mutable.advance"]["link_name"]
    assert ordinary["link_name"] == base_link
    assert lowered["link_name"] == base_link + ".$mut"
    symbol, = [item for item in report["symbols"] if item["link_name"] == lowered["link_name"]]
    assert symbol["kir_body"][0][:2] == ["FN", lowered["link_name"]]
    for call, spelling in ((ordinary, b"advance(value)"), (lowered, b"advance(mut value)")):
        assert (call["callee"], call["resolved_pkg"]) == ("demo.mutable.advance", "demo.mutable")
        assert call["term"][:2] == ["call", call["link_name"]]
        assert call["term"] in list(terms(caller["kir_body"]))
        span = call["span"]
        assert source.read_bytes()[span["offset"]:span["end_offset"]] == spelling


def check_builtin_annotation(temp):
    source = temp / "invalid-annotation.kova"
    source.write_text("@unique\nfn invalid() {}\n", newline="\n")
    diagnostics = json.loads(run("check", source, "--format=json", expected=1))["diagnostics"]
    assert [item["code"] for item in diagnostics] == ["E0801"], diagnostics


def check_annotated_layout(temp):
    markers_source = """package markers
@annotation(targets: [.struct])
pub struct persisted {}
"""
    (temp / "markers.kova").write_text(markers_source, newline="\n")
    check_declaration_annotation_layout(markers_source, "annotation")
    source = temp / "layouts.kova"
    source.write_text("""package demo.state
import markers.{persisted}

struct Handle { idx: i32, generation: i32 }
enum Mode { Light, Dark }

@persisted
struct Record {
    count: Handle,
    title: String = "v1",
    legacy_flag: bool = false,
}

@persisted
struct Config {
    left: Settings = Settings { dark: true },
    right: Settings,
    mode: Mode = Mode.Dark,
}

@persisted
struct Settings {
    dark: bool = false,
    signed32: i32 = -13,
    signed64: i64 = -15,
    unsigned32: u32 = 16909060,
    unsigned64: u64 = 72623859790382856,
    scale: f32 = -0.0,
    gain: f64 = -1.25,
    text: String = "雪\\n",
}
""", encoding="utf-8", newline="\n")
    check_declaration_annotation_layout(source.read_text(encoding="utf-8"), "persisted")
    selected = export(source, temp / "state-qualified.json", "--analysis-filter=markers.persisted")
    assert selected == export(source, temp / "state-bare.json", "--analysis-filter=persisted")
    records = by_name(selected["structs"])
    record = records["demo.state.Record"]
    assert [annotation["qualified_name"] for annotation in record["annotations"]] == ["markers.persisted"]
    assert (record["size_bytes"], record["align_bytes"]) == (40, 8)
    assert [
        (field["name"], field["offset_bytes"], field["size_bytes"], field["align_bytes"],
         field["has_default"], field["default_bytes_hex"])
        for field in record["fields"]
    ] == [
        ("count", 0, 8, 4, False, None),
        ("title", 8, 24, 8, True, "7631"),
        ("legacy_flag", 32, 1, 1, True, "00"),
    ]
    excluded = export(source, temp / "unrelated-state.json", "--analysis-filter=unrelated.persisted")
    assert not excluded["structs"] and not excluded["enums"] and not excluded["functions"]

    config = records["demo.state.Config"]
    left, right, mode = config["fields"]
    settings = records["demo.state.Settings"]
    assert left["type_ref"] == right["type_ref"] == settings["type_ref"]
    assert left["default_eval_error"] is None and not right["has_default"]
    default = left["default_value"]
    assert default[:2] == ["struct", settings["link_name"]]
    fields = {name.removesuffix("="): value for name, value in zip(default[2::2], default[3::2], strict=True)}
    assert fields == {
        field["name"]: ["bool", "1"] if field["name"] == "dark" else field["default_value"]
        for field in settings["fields"]
    }
    assert [field["default_bytes_hex"] for field in settings["fields"]] == [
        "00", "f3ffffff", "f1ffffffffffffff", "04030201", "0807060504030201",
        "00000080", "000000000000f4bf", "e99baa0a",
    ]
    assert mode["default_value"] == ["enum", "Mode", "Dark", "1"]


def check_filtered_call_graph(temp):
    operations_source = """package operations
@annotation(targets: [.fn])
pub struct entrypoint {}

pub struct Input { pub value: i64 }

@io
pub fn apply[T](
    input: Input,
    transform: fn(i64) -> T,
) -> T {
    return transform(input.value)
}
"""
    (temp / "operations.kova").write_text(operations_source, newline="\n")
    check_declaration_annotation_layout(operations_source, "annotation")
    source = temp / "call_graph.kova"
    source.write_text("""package demo.calls
import operations

@io
@operations.entrypoint
fn calculate(seed: i64) -> i64 {
    return apply(Input { value: 42 }, |value: i64| value + seed)
}
""", newline="\n")
    check_declaration_annotation_layout(source.read_text(), "operations.entrypoint")
    report = export(source, temp / "calls.json", "--analysis-filter=operations.entrypoint")
    entry, = report["functions"]
    assert entry["qualified_name"] == "demo.calls.calculate"
    annotation, = [item for item in entry["annotations"]
                   if item["qualified_name"] == "operations.entrypoint"]
    assert annotation["qualified_name"] == "operations.entrypoint"
    source_bytes = source.read_bytes()
    annotation_literal = b"@operations.entrypoint"
    assert source_bytes[annotation["span"]["offset"]:annotation["span"]["end_offset"]] == annotation_literal
    assert annotation["span"]["line"] + 1 == entry["span"]["line"] == annotation["span"]["end_line"] + 1
    assert annotation["span"]["col"] == entry["span"]["col"] == 1
    assert entry["span"]["offset"] == annotation["span"]["end_offset"] + 1
    symbols = {symbol["link_name"]: symbol for symbol in report["symbols"]}
    call, = entry["calls"]
    assert call["callee"] == "operations.apply[i64]"
    assert call["term"] in list(terms(entry["kir_body"]))
    span = call["span"]
    assert source_bytes[span["offset"]:span["end_offset"]] == (
        b"apply(Input { value: 42 }, |value: i64| value + seed)"
    )
    assert span["line"] == 7 and span["col"] == 12
    assert source_bytes.splitlines()[span["line"] - 1][span["col"] - 1:].startswith(b"apply(")
    specialization = symbols[call["link_name"]]
    assert specialization["qualified_name"] == call["callee"] and specialization["package"] == "operations"
    (_, _, closure_link, _), = [term for term in terms(call["term"]) if term[:1] == ["CLOSURE"]]
    assert symbols[closure_link]["synthetic"] and symbols[closure_link]["kir_body"]
    assert "operations.Input" in by_name(report["structs"])


def check_project_layout_validation(temp):
    project = temp / "layout-validation"
    (project / "x").mkdir(parents=True)
    entry = project / "main.kova"
    entry.write_text("import x.example\nfn main() {}\n")
    module = project / "x/example.kova"
    module.write_text("package x.example\npub struct Window { items: i64 }\n")
    report = export(entry, project / "analysis.json")
    source, = [source for source in report["sources"] if source["package"] == "x.example"]
    assert source["path"] == "x/example.kova" and not source.get("from_bundled"), source

    module.write_text("""package x.example
pub struct Window { items: []i64 }
pub fn leak() -> Window {
    let items: [2]i64 = [1, 2]
    return Window { items: items[..] }
}
""")
    diagnostics = json.loads(run("check", entry, "--format=json", expected=1))["diagnostics"]
    assert [(item["code"], item["file"]) for item in diagnostics] == [("E0712", "x/example.kova")]


with TemporaryDirectory(prefix="keel-analysis-") as temporary:
    temp = Path(temporary)
    check_schema(temp)
    check_project_layout_validation(temp)
    check_type_package(temp)
    check_target(temp)
    check_effects(temp)
    check_mutable_call(temp)
    check_builtin_annotation(temp)
    check_annotated_layout(temp)
    check_filtered_call_graph(temp)
