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


def check_state_layout(temp):
    fixture = FIXTURES / "ui_state_snap_gen1.keel"
    selected = export(fixture, temp / "state-alias.json", "--analysis-filter=ui.state")
    assert selected == export(fixture, temp / "state-bare.json", "--analysis-filter=state")
    assert selected["structs"]
    excluded = export(fixture, temp / "unrelated-state.json", "--analysis-filter=unrelated.state")
    assert not excluded["structs"] and not excluded["enums"] and not excluded["functions"]

    for name in ("ui_state_snap_gen1", "ui_state_snap_nested"):
        fixture = FIXTURES / f"{name}.keel"
        legacy = temp / "state.jsonl"
        out = temp / "state-analysis.json"
        run("check", fixture, f"--emit-view-hir={legacy}", f"--emit-analysis={out}", "--analysis-filter=state")
        report = json.loads(out.read_text())
        records = by_name(report["structs"])
        previous = json.loads(legacy.read_text().splitlines()[0])
        if name.endswith("_nested"):
            assert (compact(replay_state_schemas(report)) + "\n").encode() == legacy.read_bytes()
        for schema in previous["ui_state_schemas"]:
            record = records[schema["declaring_type"]]
            assert (record["size_bytes"], record["align_bytes"]) == (schema["width"], schema["align"])
            for field, old in zip(record["fields"], schema["fields"], strict=True):
                assert (field["name"], field["offset_bytes"], field["size_bytes"], field["align_bytes"]) == (
                    old["field_name"], old["offset"], old["width"], old["align"]
                )
                assert field["has_default"] == old["has_default"]
                if old["codec_id"] == 10:
                    # The storage layout includes the payload reserve, while the
                    # snapshot codec copies only the enum's discriminant.
                    assert field["default_bytes_hex"].startswith(bytes(old["default_value"]).hex())
                elif isinstance(old["default_value"], list):
                    assert field["default_bytes_hex"] == bytes(old["default_value"]).hex(), field
                elif isinstance(old["default_value"], dict):
                    assert field["default_value"][0] == "struct"
                    assert field["default_value"][3] == ["bool", "1"]



def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def fingerprint(text):
    value = 14695981039346656037
    for byte in text.encode():
        value = ((value ^ byte) * 1099511628211) & ((1 << 64) - 1)
    return value


def replay_state_schemas(report):
    records = by_name(report["structs"])
    enums = {enum["type_ref"] for enum in report["enums"]}
    structs = {record["type_ref"]: record for record in records.values()}
    codecs = {"bool": 1, "i32": 2, "i64": 3, "u32": 4, "u64": 5, "f32": 6, "f64": 7, "String": 8}

    def codec(field):
        if field["type_ref"] in enums:
            return 10
        if field["type"] == "SignalHandle":
            return 9
        return codecs.get(field["type"])

    def nested_default(record, term):
        assert term[:2] == ["struct", record["link_name"]]
        fields = {key.removesuffix("="): val for key, val in zip(term[2::2], term[3::2], strict=True)}
        result = {}
        for field in record["fields"]:
            val = fields[field["name"]]
            field_codec = codec(field)
            if field_codec is None:
                result[field["name"]] = nested_default(structs[field["type_ref"]], val)
                continue
            if field_codec == 8:
                encoded = json.loads(val[1]).encode()
            elif field_codec in (6, 7):
                value = float.fromhex(val[-1]) if "0x" in val[-1] else float(val[-1])
                encoded = struct.pack("<f" if field_codec == 6 else "<d", value)
            else:
                width = 4 if field_codec == 10 else field["size_bytes"]
                encoded = int(val[-1]).to_bytes(width, "little", signed=field_codec in (2, 3))
            result[field["name"]] = list(encoded)
        return result

    def schema_for(record):
        identity = record["qualified_name"]
        layout = "keel.state_layout.v1:" + compact(identity)
        fields = []
        for field in record["fields"]:
            field_codec = codec(field)
            descriptor = {
                "declaring_type": identity, "field_name": field["name"], "codec_id": field_codec,
                "offset": field["offset_bytes"], "width": field["size_bytes"], "align": field["align_bytes"],
            }
            associated = None if field_codec is not None else structs[field["type_ref"]]
            if associated:
                descriptor["nested_type"] = associated["qualified_name"]
                child = schema_for(associated)
                layout += compact({**descriptor, "nested_fingerprint": child["state_layout_fingerprint"]})
            else:
                layout += compact(descriptor)
            value = None
            if field["has_default"]:
                if associated:
                    value = nested_default(associated, field["default_value"])
                else:
                    native = bytes.fromhex(field["default_bytes_hex"])
                    value = list(native[:4] if field_codec == 10 else native)
            fields.append({**descriptor, "is_signal": field_codec == 9, "required": True,
                           "has_default": field["has_default"], "default_value": value})
        return {
            "declaring_type": identity, "state_layout_fingerprint": fingerprint(layout),
            "width": record["size_bytes"], "align": record["align_bytes"], "fields": fields,
        }

    abi = 65536 + report["pointer_bytes"]
    schemas = [schema_for(r) for _, r in sorted(records.items())
               if any(a["name"] == "state" for a in r["annotations"])]
    hashes = ",".join(str(schema["state_layout_fingerprint"]) for schema in schemas)
    return {
        "schema": "keel.ui_state_schemas.v1", "target_abi_id": abi,
        "state_layout_fingerprint": fingerprint(f"keel.state_catalog.v1:{abi}:{hashes}"),
        "ui_state_schemas": schemas,
    }


class BasicViewLowering:
    """Test consumer for the operations and primitives in the basic fixture."""

    primitives = {"Column": 0, "Text": 1, "Scroll": 3, "Canvas": 6, "Overlay": 7}
    properties = (
        "transform opacity scroll_x scroll_y bg color border_color shadow radius text width height "
        "min_width min_height max_width max_height padding margin gap flex direction align justify "
        "font font_size border_width when_branch items dynamic_children window_drag backdrop"
    ).split()

    def __init__(self, report):
        self.abi = 65536 + report["pointer_bytes"]
        self.functions = {f["link_name"]: f for f in report["functions"] + report["symbols"]}
        self.templates = []
        self.styles = []
        self.slot = 0

    def returned(self, link, args):
        header, *statements = self.functions[link]["kir_body"]
        env = {param.split(":", 1)[0]: arg for param, arg in zip(header[3:], args)}
        if statements[0][0] == "EXPR":
            statements = statements[0][1][3][1:]
        for statement in statements:
            if statement[0].lower() == "let":
                _, name, _, value = statement
                env[name] = self.value(value, env, link)
            elif statement[0].lower() in ("ret", "tail"):
                return self.value(statement[1], env, link)
        raise AssertionError(f"Missing return in {link}")

    def value(self, term, env, link):
        op, *args = term
        if op == "bool":
            return int(args[0])
        if op == "str":
            return json.loads(args[0])
        if op == "scalar":
            ty, value = args
            if ty.startswith("f"):
                return float.fromhex(value) if "0x" in value else float(value)
            return int(value)
        if op == "enum":
            return tuple(args)
        if op == "var":
            return env[args[0]]
        if op == "field":
            return self.value(args[0], env, link)[args[1]]
        if op == "ifexpr":
            return self.value(args[2] if self.value(args[1], env, link) else args[3], env, link)
        if op in ("struct", "struct_spread"):
            fields = self.value(args[1], env, link).copy() if op == "struct_spread" else {}
            start = 2 if op == "struct_spread" else 1
            for name, member in zip(args[start::2], args[start + 1::2], strict=True):
                fields[name.removesuffix("=")] = self.value(member, env, link)
            return fields
        if op == "wrap":
            return None if args[0] == "none" else self.value(args[-1], env, link)
        if op == "new":
            return self.value(args[0], env, link)
        if op == "SLICE_LITERAL":
            return [self.value(value, env, link) for value in args[1:]]
        if op == "CLOSURE":
            return lambda: self.returned(args[1], [self.value(expr, env, link) for expr in args[2:]])
        if op == "call":
            target, *operands = args
            values = [self.value(value, env, link) for value in operands]
            name = self.functions[target]["name"]
            if name in (*self.primitives, "When"):
                site, = [site for site in self.functions[link]["calls"] if site["term"] == term]
                span = {key: site["span"][key] for key in ("file", "line", "col", "end_line", "end_col")}
                return name, values[0], span
            if name in ("const", "peek_once"):
                return values[0]
            return self.returned(target, values)
        raise AssertionError(f"Unexpected operation {op}")

    @staticmethod
    def literal(codec, bits=0, text=""):
        return {"codec_id": codec, "bits": bits, "text": text}

    def prop(self, name, value):
        ident = self.properties.index(name)
        tier = 0 if ident <= 3 else 1 if ident <= 8 or ident == 30 else 2
        if ident == 9:
            literal = self.literal(8, text=value)
        elif ident in (4, 5, 6):
            literal = self.literal(4, {"Transparent": 0, "FgPrimary": 0x172033FF}[value[1]])
        elif ident in (7, 20, 21, 22, 23, 30):
            literal = self.literal(10, int(value[2]))
        elif ident == 29:
            literal = self.literal(1, value)
        else:
            if ident in (16, 17):
                value = value["top"]
            literal = self.literal(6, struct.unpack("<I", struct.pack("<f", value))[0])
        return {"property_id": ident, "dirty_tier": tier, "value": literal}

    def next_slot(self):
        self.slot += 1
        return self.slot

    def template(self, node):
        index = len(self.templates)
        nodes = []
        self.templates.append({"template_id": index, "nodes": nodes})
        self.node(node, nodes, (False, False))
        return index

    def node(self, call, nodes, parent):
        name, props, span = call
        index = len(nodes)
        nodes.append(None)
        slot = self.next_slot()
        primitive = self.primitives[name]

        style = props["style"].copy()
        if name == "Column" and props["gap"] >= 0:
            style["gap"] = props["gap"]
        style_constant = {"props": [self.prop(prop, style[prop]) for prop in self.properties if prop in style]}
        if style_constant not in self.styles:
            self.styles.append(style_constant)
        width = style["width"] >= 0 or parent[0]
        height = style["height"] >= 0 or (parent[1] and style["flex"] > 0)
        rigid = primitive in (3, 7) or (width and height) or style["sized_by_parent"]
        repaint = primitive == 3 or style["repaint_boundary"]
        offers = (style["align"][1] == "Stretch" and width, primitive != 3 and height)

        writes = [self.prop(key, props[key]) for key in ("color", "text", "font", "scroll_x", "scroll_y")
                  if props.get(key) is not None]
        bags = []
        if props.get("macos"):
            bags.append({"platform_mask": 1, "props": [self.prop("backdrop", props["macos"]["backdrop"])]})
        if props.get("desktop"):
            bags.append({"platform_mask": 23, "props": [self.prop("window_drag", props["desktop"]["window_drag"])]})
        children = []
        for child in props.get("children", []):
            if child[0] == "When":
                branch = child[1]
                yes = self.template(branch["then_view"]())
                no = self.template(branch["else_view"]())
                expr = {"op": 0, "value": self.literal(1, branch["cond"]), "import_idx": 0}
                children.append(self.child(1, yes, no, self.next_slot(), [expr]))
            else:
                child_index = self.node(child, nodes, offers)
                children.append(self.child(0, child_index, 4294967295, 0, []))
        nodes[index] = {
            "structural_slot_id": slot, "primitive": primitive,
            "dirty_tier": 3 if any(child["kind"] for child in children) else 2,
            "boundary_flags": int(bool(rigid)) + 2 * int(bool(repaint)),
            "style_idx": self.styles.index(style_constant), "props": writes,
            "rx_bindings": [], "event_bindings": [], "platform_bags": bags,
            "children": children, "source_span": span,
        }
        return index

    @staticmethod
    def child(kind, index, alternative, slot, expression):
        return {"kind": kind, "index": index, "else_template": alternative, "structural_slot_id": slot,
                "expression": expression}

    def lower(self, entry):
        self.template(self.returned(entry["link_name"], []))
        return {
            "schema": "keel.view_hir.v1",
            "view_id": fingerprint(entry["qualified_name"]),
            "module": entry["package"], "fn_name": entry["name"], "target_abi_id": self.abi,
            "state_layout_fingerprint": fingerprint(f"{self.abi}:"),
            "field_imports": [], "callback_imports": [], "child_imports": [],
            "style_constants": self.styles, "templates": self.templates,
        }


def check_view_inputs(temp):
    fixture = FIXTURES / "ui_view_basic.keel"
    legacy = temp / "view.jsonl"
    out = temp / "view-analysis.json"
    run("check", fixture, f"--emit-view-hir={legacy}", f"--emit-analysis={out}", "--analysis-filter=ui.view")
    report = json.loads(out.read_bytes())
    assert [record["name"] for record in report["functions"]] == ["panel"]
    panel, = report["functions"]
    symbols = {symbol["link_name"]: symbol for symbol in report["symbols"]}
    sites = [*panel["calls"], *(call for symbol in symbols.values() for call in symbol["calls"])]
    spans = {tuple(site["span"][k] for k in ("line", "col", "end_line", "end_col")) for site in sites}
    assert (compact(BasicViewLowering(report).lower(panel)) + "\n").encode() == legacy.read_bytes()
    gold = json.loads(legacy.read_bytes())
    for template in gold["templates"]:
        for node in template["nodes"]:
            location = node["source_span"]
            assert tuple(location[k] for k in ("line", "col", "end_line", "end_col")) in spans
    assert any(symbol.get("synthetic") and symbol.get("kir_body") for symbol in symbols.values())
    assert any(symbol["package"] == "x.ui" and symbol["name"] == "Column" for symbol in symbols.values())
    assert "ColumnProps" in {record["link_name"] for record in report["structs"]}


with TemporaryDirectory(prefix="keel-analysis-") as temporary:
    temp = Path(temporary)
    check_schema(temp)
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
    check_state_layout(temp)
    check_view_inputs(temp)
