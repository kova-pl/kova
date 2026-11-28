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


def assert_source_span(report, source, span, spelling, offset):
    raw = source.read_bytes()
    end = offset + len(spelling)
    assert raw[offset:end] == spelling
    line = raw.count(b"\n", 0, offset) + 1
    end_line = raw.count(b"\n", 0, end) + 1
    source_record, = [record for record in report["sources"] if record["id"] == span["source_id"]]
    assert source_record["path"] == span["file"] == source.name
    assert (span["offset"], span["end_offset"]) == (offset, end)
    assert (span["line"], span["col"]) == (line, offset - raw.rfind(b"\n", 0, offset))
    assert (span["end_line"], span["end_col"]) == (end_line, end - raw.rfind(b"\n", 0, end))


def check_same_name_origins(temp):
    identities = []
    for package, annotation in (("private_records", "@sensitive "), ("public_records", "")):
        source = temp / f"{package}.keel"
        schema = "@annotation(targets: [.field])\nstruct sensitive {}\n" if annotation else ""
        source.write_text(f"""package samples.{package}

{schema}
pub struct Credentials {{ {annotation}pub token: String }}
enum Status {{ Ready }}
fn identity(status: Status) -> Status {{ return status }}
""")
        report = export(source, temp / f"{package}.json")
        record = by_name(report["structs"])[f"samples.{package}.Credentials"]
        field, = record["fields"]
        enum, = report["enums"]
        function, = report["functions"]
        assert record["link_name"] == "Credentials"
        assert record["decl_id"] == record["origin_decl_id"] == f"struct:samples.{package}.Credentials"
        assert field["decl_id"] == field["origin_decl_id"] == record["decl_id"]
        assert field["field_id"] == field["origin_field_id"] == f"field:{record['decl_id']}.token"
        assert [item["name"] for item in field["annotations"]] == (["sensitive"] if annotation else [])
        assert enum["decl_id"] == enum["origin_decl_id"] == f"enum:samples.{package}.Status"
        assert function["decl_id"] == f"fn:samples.{package}.identity"
        identities.append({record["decl_id"], field["field_id"], enum["decl_id"], function["decl_id"]})
        assert export(source, temp / "same-name-filter.json", f"--analysis-filter=samples.{package}") == report
    assert identities[0].isdisjoint(identities[1])


def check_alias_origins(temp):
    definitions = temp / "alias_defs.keel"
    definitions.write_text("""package samples.alias_defs

@annotation(targets: [.field])
struct sensitive {}

pub type SecretToken = String
pub struct Credentials { @sensitive pub token: SecretToken }
pub type Account = Credentials
pub type AccountAlias = Account
pub type UnusedAlias = i64
""")
    source = temp / "alias_entry.keel"
    source.write_text("""package samples.alias_entry
import alias_defs

struct AccountHolder { account: AccountAlias }
enum Source { Stored(SecretToken) }
fn read_token(user: AccountAlias) -> SecretToken { return user.token }
""")
    out = temp / "alias-report.json"
    report = export(source, out, "--analysis-filter=samples.alias_entry")
    exported = out.read_bytes()
    export(source, out, "--analysis-filter=samples.alias_entry")
    assert out.read_bytes() == exported
    aliases = by_name(report["type_aliases"])
    assert set(aliases) == {f"samples.alias_defs.{name}" for name in ("SecretToken", "Account", "AccountAlias")}
    secret, account, chained = (
        aliases[f"samples.alias_defs.{name}"] for name in ("SecretToken", "Account", "AccountAlias")
    )
    for alias in aliases.values():
        assert alias["decl_id"] == f"alias:{alias['qualified_name']}"
        assert alias["package"] == "samples.alias_defs" and alias["pub"]
        assert alias["annotations"] == []
    records = by_name(report["structs"])
    credentials = records["samples.alias_defs.Credentials"]
    assert account["type_ref"] == chained["type_ref"] == credentials["type_ref"]
    assert account["origin_decl_id"] == chained["origin_decl_id"] == credentials["decl_id"]
    assert secret["origin_decl_id"] is None and secret["type_ref"] == "str"
    assert not account["target_alias_refs"] and not secret["target_alias_refs"]
    raw = definitions.read_bytes()
    spelling = b"type AccountAlias = Account"
    assert_source_span(report, definitions, chained["span"], spelling, raw.index(spelling))

    def assert_alias(refs, alias, file, spelling, offset):
        ref, = refs
        assert ref["target_decl_id"] == alias["decl_id"]
        assert_source_span(report, file, ref["span"], spelling, offset)

    assert_alias(chained["target_alias_refs"], account, definitions, b"Account", raw.index(b"= Account\n") + 2)
    token, = credentials["fields"]
    assert [annotation["name"] for annotation in token["annotations"]] == ["sensitive"]
    assert_alias(token["type_alias_refs"], secret, definitions, b"SecretToken", raw.index(b": SecretToken") + 2)
    read_token, = report["functions"]
    user, = read_token["params"]
    account_field, = records["samples.alias_entry.AccountHolder"]["fields"]
    raw = source.read_bytes()
    assert user["type_ref"] == account_field["type_ref"] == credentials["type_ref"]
    field_alias = raw.index(b": AccountAlias") + 2
    assert_alias(account_field["type_alias_refs"], chained, source, b"AccountAlias", field_alias)
    assert_alias(user["type_alias_refs"], chained, source, b"AccountAlias", raw.index(b": AccountAlias", field_alias) + 2)
    assert_alias(read_token["return_type_alias_refs"], secret, source, b"SecretToken", raw.index(b"-> SecretToken") + 3)
    enum, = report["enums"]
    variant, = enum["variants"]
    payload_refs, = variant["payload_type_alias_refs"]
    assert_alias(payload_refs, secret, source, b"SecretToken", raw.index(b"Stored(") + len(b"Stored("))

    projection, = read_token["references"]
    assert projection["kind"] == "field"
    assert projection["target_decl_id"] == projection["origin_decl_id"] == credentials["decl_id"]
    assert projection["target_field_id"] == projection["origin_field_id"] == token["field_id"]
    assert projection["term"] == ["field", ["var", "user"], "token", "0"]
    assert_source_span(report, source, projection["span"], b"token", raw.index(b"user.token") + len(b"user."))


def check_helper_references(temp):
    helpers = temp / "helper_defs.keel"
    helpers.write_text("""package samples.helper_defs
@annotation(targets: [.field])
struct sensitive {}

pub struct User[T] {
    @sensitive pub api_key: T,
}

@pure pub fn read_token(user: User[String]) -> String {
    let label = "雪"; let first = user.api_key
    return user.api_key
}

fn unrelated() {}
""", encoding="utf-8")
    source = temp / "helper_entry.keel"
    source.write_text("""package samples.helper_entry
import helper_defs

fn forward(user: User[String]) -> String { return read_token(user) }
fn select() -> @pure fn(User[String]) -> String { return read_token }
""")
    out = temp / "helper-refs.json"
    report = export(source, out, "--analysis-filter=samples.helper_entry")
    first_export = out.read_bytes()
    export(source, out, "--analysis-filter=samples.helper_entry")
    assert out.read_bytes() == first_export
    functions = by_name(report["functions"])
    assert set(functions) == {"samples.helper_entry.forward", "samples.helper_entry.select"}
    helper, = report["symbols"]
    assert helper["qualified_name"] == "samples.helper_defs.read_token"
    records = by_name(report["structs"])
    origin = records["samples.helper_defs.User"]
    concrete = records["samples.helper_defs.User[String]"]
    source_field, = origin["fields"]
    field, = concrete["fields"]
    assert concrete["origin_decl_id"] == origin["decl_id"] != concrete["decl_id"]
    assert field["origin_field_id"] == source_field["field_id"] != field["field_id"]
    assert [item["name"] for item in source_field["annotations"]] == ["sensitive"]

    forward = functions["samples.helper_entry.forward"]
    call, = forward["calls"]
    assert call["target_decl_id"] == helper["decl_id"]
    assert call["term"] in list(terms(forward["kir_body"]))
    raw = source.read_bytes()
    spelling = b"read_token(user)"
    assert_source_span(report, source, call["span"], spelling, raw.index(spelling))
    assert not forward["references"]

    select = functions["samples.helper_entry.select"]
    address, = select["references"]
    assert address["kind"] == "function" and address["target_decl_id"] == helper["decl_id"]
    assert address["term"] in list(terms(select["kir_body"]))
    assert_source_span(report, source, address["span"], b"read_token", raw.rindex(b"read_token"))

    raw = helpers.read_bytes()
    first, second = helper["references"]
    first_offset = raw.index(b"user.api_key") + len(b"user.")
    second_offset = raw.rindex(b"user.api_key") + len(b"user.")
    assert first["term"] == second["term"] == ["field", ["var", "user"], "api_key", "0"]
    assert list(terms(helper["kir_body"])).count(first["term"]) == 2
    for projection, offset in ((first, first_offset), (second, second_offset)):
        assert projection["kind"] == "field"
        assert projection["target_decl_id"] == concrete["decl_id"]
        assert projection["target_field_id"] == field["field_id"]
        assert projection["origin_decl_id"] == origin["decl_id"]
        assert projection["origin_field_id"] == source_field["field_id"]
        assert_source_span(report, helpers, projection["span"], b"api_key", offset)


def check_specialization_ids(temp):
    source = temp / "specializations.keel"
    source.write_text("""package samples.specializations

struct Slot[T] { value: T }
fn same[T](value: T) -> T { return value }
fn number(value: Slot[(i64, i64, i32)]) -> (i64, i64, i32) { return same(value.value) }
fn text(value: Slot[(i64, i64, String)]) -> (i64, i64, String) { return same(value.value) }
fn select_closure() -> fn(i64) -> i64 { return same[i64] }
fn select_callback() -> extern "c" fn(i64) -> i64 { return same[i64] }
""")
    report = export(source, temp / "specializations.json")
    functions = {record["link_name"]: record for record in report["functions"]}
    structs = {record["type_ref"]: record for record in report["structs"]}
    target_ids, field_ids = set(), set()
    for name in ("number", "text"):
        function = functions[name]
        call, = function["calls"]
        reference, = function["references"]
        param, = function["params"]
        owner = structs[param["type_ref"]]
        field, = owner["fields"]
        target = functions[call["link_name"]]
        assert call["target_decl_id"] == target["decl_id"] != functions["same"]["decl_id"]
        assert reference["target_decl_id"] == owner["decl_id"] != reference["origin_decl_id"]
        assert reference["target_field_id"] == field["field_id"] != reference["origin_field_id"]
        target_ids.add(target["decl_id"])
        field_ids.add(field["field_id"])
    assert len(target_ids) == len(field_ids) == 2
    for name, opcode in (("select_closure", "CLOSURE"), ("select_callback", "FN_ADDR")):
        function = functions[name]
        reference, = function["references"]
        target, = [record for record in report["functions"]
                   if record["decl_id"] == reference["target_decl_id"]]
        assert reference["kind"] == "function"
        assert reference["term"][0] == opcode
        assert reference["term"][-1] == target["link_name"]
        assert target["qualified_name"] == "samples.specializations.same[i64]"
        assert any(term == reference["term"] for term in terms(function["kir_body"]))


def check_schema(temp):
    source = temp / "sample.keel"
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

extern "c" fn abs(value: i32) -> i32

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
""", encoding="utf-8")
    unfiltered = temp / "full.json"
    filtered = temp / "filtered.json"
    report = export(source, unfiltered)
    assert report["schema"] == "keel.analysis.v1"
    assert re.fullmatch(r"\d+\.\d+\.\d+", report["compiler_version"])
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
    assert group == report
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
    source = temp / "types.keel"
    source.write_text("""package demo.types

@repr(.c)
struct Record { value: i64 }

fn main() {}
""")
    report = export(source, temp / "types.json", "--analysis-filter=repr")
    assert not report["functions"] and not report["symbols"]
    record, = report["structs"]
    package, = report["packages"]
    assert package["name"] == record["package"] == "demo.types"
    assert re.fullmatch(r"[0-9a-f]{16}", package["bmeta_contract_hash"])


def check_target(temp):
    source = temp / "target.keel"
    source.write_text("""package demo.layout
@repr(.c)
struct Pointer {
    mark: u8,
    address: * const u8,
    count: usize = 5,
}
@repr(.packed)
@align(8)
struct Packed {
    one: u8,
    two: i32,
    @align(4)
    three: i16,
}
fn main() {
    print_i64(std.meta.size_of[* const u8]())
}
""")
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
        packed = table["demo.layout.Packed"]
        assert (packed["size_bytes"], packed["align_bytes"], packed["align"]) == (16, 8, 8)
        assert [(field["offset_bytes"], field["align_bytes"]) for field in packed["fields"]] == [
            (0, 1), (1, 1), (8, 4),
        ]
    assert by_name(wasm32["structs"])["demo.layout.Pointer"]["layout_fingerprint"] != (
        by_name(wasm64["structs"])["demo.layout.Pointer"]["layout_fingerprint"]
    )
    run("run", FIXTURES / "meta_target_layout.keel")


def check_effects(temp):
    source = temp / "effects.keel"
    source.write_text("""package demo.effects
extern "c" fn keel_coro_yield()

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
""")
    report = export(source, temp / "effects.json")
    functions = by_name(report["functions"])
    twice = functions["demo.effects.call_twice"]
    assert twice["effects"]["may_suspend"]
    assert all(site["callee"] == "demo.effects.suspend_here" and site["may_suspend"] for site in twice["calls"])
    first, second = twice["calls"]
    assert first["term"] == second["term"] and first["span"]["offset"] < second["span"]["offset"]
    dynamic, = functions["demo.effects.invoke"]["calls"]
    assert dynamic["dispatch"] == "indirect" and dynamic["callee"] is None and dynamic["may_suspend"]
    assert dynamic["target_decl_id"] is None
    generic = functions["demo.effects.open"]
    assert generic["is_generic"] and generic["kir_body"] is None
    loop, = generic["effects"]["while_spans"]
    assert source.read_bytes()[loop["offset"]:loop["end_offset"]] == b"while n < 1 { n += 1 }"


def check_effect_proofs(temp):
    definitions = temp / "proof_defs.keel"
    definitions.write_text("""package samples.proof_defs

@pure @no_alloc @no_suspend
pub extern "c" fn abs(value: i32) -> i32

@pure @no_alloc @no_suspend
pub fn checked(value: i64) -> i64 { return value + 1 }

@no_alloc
pub fn no_alloc_only(value: i64) -> i64 { return value }

@pure @no_alloc @no_suspend
pub fn foreign_wrapper(value: i32) -> i32 { return unsafe { abs(value) } }

@pure @no_alloc @no_suspend
pub fn transitive_foreign(value: i32) -> i32 { return foreign_wrapper(value) }

@pure @no_alloc @no_suspend
pub fn helper_one(value: i64) -> i64 { return value + 1 }

@pure @no_alloc @no_suspend
pub fn helper_two(value: i64) -> i64 { return helper_one(helper_one(value)) }

@pure @no_alloc @no_suspend
pub fn helper_three(value: i64) -> i64 { return helper_two(value) + 1 }

@pure @no_alloc @no_suspend
pub fn recursion_even(value: i64) -> i64 {
    if value == 0 { return 0 }
    return recursion_odd(value - 1)
}

@pure @no_alloc @no_suspend
pub fn recursion_odd(value: i64) -> i64 {
    if value == 0 { return 1 }
    return recursion_even(value - 1)
}

@pure @no_alloc @no_suspend
pub fn identity[T](value: T) -> T { return value }
""")
    source = temp / "proof_entry.keel"
    source.write_text("""package samples.proof_entry
import proof_defs

fn use_checked(value: i64) -> i64 { return no_alloc_only(identity(checked(value))) }
fn use_external(value: i32) -> i32 { return unsafe { abs(value) } }
""")
    all_effects = {"pure", "no_alloc", "no_suspend"}

    def assert_proofs(function, declared, verified):
        assert function["effects"]["proofs"] == {
            effect: {"declared": effect in declared, "verified": effect in verified}
            for effect in all_effects
        }

    report = export(source, temp / "proofs.json")
    functions = by_name(report["functions"])
    checked = functions["samples.proof_defs.checked"]
    external = functions["samples.proof_defs.abs"]
    open_generic = functions["samples.proof_defs.identity"]
    specialized = functions["samples.proof_defs.identity[i64]"]
    for record in (checked, external, open_generic, specialized):
        assert all(record["effects"][flag] for flag in ("is_pure", "no_alloc", "no_suspend"))
        assert not record["effects"]["may_suspend"]
    assert checked["kir_body"] and specialized["kir_body"]
    assert external["kir_body"] is None and open_generic["kir_body"] is None
    assert open_generic["is_generic"] and not specialized["is_generic"]
    for function in (checked, specialized):
        assert_proofs(function, all_effects, all_effects)
    for function in (external, open_generic):
        assert_proofs(function, all_effects, set())
    for name in ("foreign_wrapper", "transitive_foreign"):
        assert_proofs(functions[f"samples.proof_defs.{name}"], all_effects, set())
    for name in ("helper_one", "helper_two", "helper_three", "recursion_even", "recursion_odd"):
        assert_proofs(functions[f"samples.proof_defs.{name}"], all_effects, all_effects)
    assert_proofs(functions["samples.proof_entry.use_checked"], set(), set())
    assert_proofs(functions["samples.proof_defs.no_alloc_only"], {"no_alloc"}, {"no_alloc"})

    out = temp / "proofs-filtered.json"
    filtered = export(source, out, "--analysis-filter=samples.proof_entry")
    snapshot = out.read_bytes()
    export(source, out, "--analysis-filter=samples.proof_entry")
    assert out.read_bytes() == snapshot
    linked = by_name(filtered["symbols"])
    assert set(linked) == {f"samples.proof_defs.{name}" for name in ("checked", "abs", "no_alloc_only", "identity[i64]")}
    for name, record in linked.items():
        assert record["effects"]["proofs"] == functions[name]["effects"]["proofs"]
    assert linked["samples.proof_defs.no_alloc_only"]["kir_body"] is None

    rejected = temp / "rejected-effect.keel"
    for code, body in (
        ("E0209", "@pure fn rejected() { ordinary() }"),
        ("E0219", "@no_alloc fn rejected(a: String, b: String) -> String { return a ++ b }"),
        ("E0220", "@no_suspend fn rejected() { ordinary() }"),
    ):
        rejected.write_text(f"fn ordinary() {{}}\n{body}\n")
        result = subprocess.run([COMPILER, "check", rejected, f"--emit-analysis={out}"], capture_output=True, text=True)
        assert result.returncode == 1 and f"error[{code}]" in result.stderr, result.stderr
        assert out.read_bytes() == snapshot


def check_exporter_boundaries():
    exporter = Path(__file__).resolve().parents[1] / "stage1" / "analysis_export.keel"
    assert not re.search(r"\b(?:ui|view|agent|policy)\b|agent_policy|ui_view|kview|widget|e_ui_",
                         exporter.read_text(), re.IGNORECASE)


def check_mutable_call(temp):
    source = temp / "mutable.keel"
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
""")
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
        assert call["target_decl_id"] == functions["demo.mutable.advance"]["decl_id"]
        assert call["term"][:2] == ["call", call["link_name"]]
        assert call["term"] in list(terms(caller["kir_body"]))
        span = call["span"]
        assert source.read_bytes()[span["offset"]:span["end_offset"]] == spelling


def check_builtin_annotation(temp):
    source = temp / "invalid-annotation.keel"
    source.write_text("@view fn invalid() {}\n")
    diagnostics = json.loads(run("check", source, "--format=json", expected=1))["diagnostics"]
    assert [item["code"] for item in diagnostics] == ["E0801"], diagnostics


def check_annotated_layout(temp):
    (temp / "markers.keel").write_text("""package markers
@annotation(targets: [.struct])
pub struct persisted {}
""")
    source = temp / "layouts.keel"
    source.write_text("""package demo.state
import markers.{persisted}

struct Handle { idx: i32, generation: i32 }
enum Mode { Light, Dark }

@persisted struct Record {
    count: Handle,
    title: String = "v1",
    legacy_flag: bool = false,
}

@persisted struct Config {
    left: Settings = Settings { dark: true },
    right: Settings,
    mode: Mode = Mode.Dark,
}

@persisted struct Settings {
    dark: bool = false,
    signed32: i32 = -13,
    signed64: i64 = -15,
    unsigned32: u32 = 16909060,
    unsigned64: u64 = 72623859790382856,
    scale: f32 = -0.0,
    gain: f64 = -1.25,
    text: String = "雪\\n",
}
""", encoding="utf-8")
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
    (temp / "operations.keel").write_text("""package operations
@annotation(targets: [.fn])
pub struct entrypoint {}

pub struct Input { pub value: i64 }

pub fn apply[T](input: Input, transform: fn(i64) -> T) -> T {
    return transform(input.value)
}
""")
    source = temp / "call_graph.keel"
    source.write_text("""package demo.calls
import operations

@operations.entrypoint fn calculate(seed: i64) -> i64 {
    return apply(Input { value: 42 }, |value: i64| value + seed)
}
""")
    report = export(source, temp / "calls.json", "--analysis-filter=operations.entrypoint")
    entry, = report["functions"]
    assert entry["qualified_name"] == "demo.calls.calculate"
    assert [annotation["qualified_name"] for annotation in entry["annotations"]] == ["operations.entrypoint"]
    symbols = {symbol["link_name"]: symbol for symbol in report["symbols"]}
    call, = entry["calls"]
    assert call["callee"] == "operations.apply[i64]"
    assert call["term"] in list(terms(entry["kir_body"]))
    span = call["span"]
    assert source.read_bytes()[span["offset"]:span["end_offset"]] == (
        b"apply(Input { value: 42 }, |value: i64| value + seed)"
    )
    specialization = symbols[call["link_name"]]
    assert specialization["qualified_name"] == call["callee"] and specialization["package"] == "operations"
    (_, _, closure_link, _), = [term for term in terms(call["term"]) if term[:1] == ["CLOSURE"]]
    assert symbols[closure_link]["synthetic"] and symbols[closure_link]["kir_body"]
    assert "operations.Input" in by_name(report["structs"])


def check_project_layout_validation(temp):
    project = temp / "layout-validation"
    (project / "x").mkdir(parents=True)
    entry = project / "main.keel"
    entry.write_text("import x.example\nfn main() {}\n")
    module = project / "x/example.keel"
    module.write_text("package x.example\npub struct Window { items: i64 }\n")
    report = export(entry, project / "analysis.json")
    source, = [source for source in report["sources"] if source["package"] == "x.example"]
    assert source["path"] == "x/example.keel" and not source.get("from_bundled"), source

    module.write_text("package x.example\npub struct Window { items: []i64 }\n")
    diagnostics = json.loads(run("check", entry, "--format=json", expected=1))["diagnostics"]
    assert [(item["code"], item["file"]) for item in diagnostics] == [("E0906", "x/example.keel")]


with TemporaryDirectory(prefix="keel-analysis-") as temporary:
    temp = Path(temporary)
    check_schema(temp)
    check_project_layout_validation(temp)
    check_type_package(temp)
    check_target(temp)
    check_same_name_origins(temp)
    check_alias_origins(temp)
    check_helper_references(temp)
    check_specialization_ids(temp)
    check_effects(temp)
    check_effect_proofs(temp)
    check_exporter_boundaries()
    check_mutable_call(temp)
    check_builtin_annotation(temp)
    check_annotated_layout(temp)
    check_filtered_call_graph(temp)
