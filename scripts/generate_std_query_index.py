"""Compile the public std surface into the versioned kova query index."""

import argparse
from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import re
import tempfile

from audit_std_core_boundaries import keel_imports, mask_keel_source
from generate_std_capability_index import import_paths, signatures_in_module


CARD_LIMIT = 450
RESULT_LIMIT = 5
SCHEMA_VERSION = 1
PACKAGE_LINE = re.compile(r"(?m)^package\s+((?:std|x)(?:\.[A-Za-z_]\w*)+)[ \t]*$")
PRIVATE_NAME = re.compile(r"\b_\w*\b(?!\s*:)")
# The compiler reserves std.contracts alongside std.internal for trusted sources.
PRIVATE_CONTRACT = re.compile(r"\bstd\.contracts\b")
TOKEN = re.compile(
    r"(?P<attribute>@[A-Za-z_]\w*)"
    r"|(?P<visibility>\bpub\s+(?:extern\s+)?|\bextern\s+(?:pub\s+)?)?"
    r"\b(?P<kind>fn|const|struct|enum|trait|type)\s+(?P<name>[A-Za-z_]\w*)"
    r"|\bpub\s+(?P<field>[A-Za-z_]\w*)\s*:"
    r"|\bimpl\b|[^\s]"
)
IDENTIFIER = re.compile(r"\s*([A-Za-z_]\w*)\s*")
VERSION = re.compile(r'fn stage1_version\(\) -> String \{ return "([^"]+)" \}')
ALIASES = {
    "thread": "std.task.TaskMgr",
    "mutex": "std.sync.Mutex",
    "select": "std.sync.Channel",
    "arc": "std.mem.SharedBuffer",
    "anyhow": "std.err.AnyError",
    "hashmap": "std.collections.HashMap",
    "vec": "std.collections.Vec",
    "regex": "std.text.Regex",
    "json": "std.json.JsonBuilder",
    "http": "std.http.HttpClient",
    "tcplistener": "std.net.TcpListener",
    "file": "std.fs.File",
    "channel": "std.sync.Channel",
}
# Compiler syntax with a std entry point. The parser supplies the surface
# spelling, the std scan supplies the import, and the doc runner checks usage.
COMPILER_SURFACE = {
    "select": (
        "std.sync.Channel",
        'fn receive(ch: Channel[i64]) -> i64 { return select { v = recv(ch) => { v catch { -1 } } } }',
    ),
}
EXAMPLES = {
    "std.task.TaskMgr": 'let tasks = TaskMgr.new(1); defer tasks.destroy()',
    "std.sync.Mutex": 'let lock = Mutex[i64].new(0); defer lock.destroy()',
    "std.sync.Channel": 'let ch = Channel[i64].new(1); defer ch.destroy()',
    "std.mem.SharedBuffer":
        'fn share(buf: SharedBuffer[u8]) -> SharedBuffer[u8] { return buf.retain() }',
    "std.err.AnyError": 'fn report() -> AnyError { return AnyError.msg("missing configuration") }',
    "std.collections.HashMap": 'let map = HashMap[String, i64].new(); defer map.destroy()',
    "std.collections.Vec": 'let values = Vec[i64].new(); defer values.destroy()',
    "std.text.Regex": 'let re = Regex.compile("a+") catch { return }',
    "std.json.JsonBuilder": 'let mut json = JsonBuilder.new(); defer json.close()',
    "std.http.HttpClient":
        'fn fetch() -> i64 { let r = HttpClient.get_url("http://localhost/") catch { return 0 }; return r.status }',
    "std.net.TcpListener": 'let mut s = TcpListener.bind("127.0.0.1", 0) catch { return }; defer s.close()',
    "std.fs.File": 'fn read(file: File) -> i64 { let b = file.read(64) catch { return 0 }; return b.len() }',
}
PREFERRED_MEMBERS = {
    "std.collections.HashMap": ("insert", "get", "remove"),
    "std.collections.Vec": ("push", "index_get", "len"),
    "std.err.AnyError": ("context", "code", "message"),
    "std.fs.File": ("read", "write", "metadata"),
    "std.http.HttpClient": ("get_url", "post_url", "get_loopback"),
    "std.json.JsonBuilder": ("begin_object", "field_str", "finish"),
    "std.mem.SharedBuffer": ("retain", "get", "slice"),
    "std.sync.Channel": ("send", "recv", "try_recv"),
    "std.sync.Mutex": ("with_lock", "update", "replace"),
    "std.task.TaskMgr": ("spawn", "join", "isolated"),
}
CLEANUP = ("destroy", "close", "release", "dispose", "deinit", "teardown", "abort")
FACTORIES = ("new", "create", "open", "bind", "connect", "compile", "msg", "parse", "with_capacity")


@dataclass(frozen=True, order=True)
class Export:
    owner: str
    name: str
    kind: str
    signature: str
    trait: str = ""
    file: str = ""
    line: int = 1


def compact(text):
    return " ".join(text.split())


def public_text(text):
    return not (PRIVATE_NAME.search(text) or re.search(r"\bstd\.internal\b", text) or PRIVATE_CONTRACT.search(text)
                or re.search(r'\bextern\s+"C"', text) or "@internal" in text)


def balanced_end(text, start):
    opening = text[start]
    closing = {"(": ")", "[": "]", "{": "}"}[opening]
    depth = 1
    for index in range(start + 1, len(text)):
        if text[index] == opening:
            depth += 1
        elif text[index] == closing:
            depth -= 1
            if depth == 0:
                return index + 1
    return len(text)


def signature_stop(text, start, stops="{};"):
    index = start
    while index < len(text) and text[index] not in stops:
        if text[index] in "([":
            index = balanced_end(text, index)
        elif text[index] == "\n":
            continuation = re.match(r"\s*->", text[index:])
            if continuation is None:
                break
            index += continuation.end()
        else:
            index += 1
    return index


def enum_variants(source, masked, start, owner, file):
    end = balanced_end(masked, start) - 1
    index = start + 1
    internal = False
    while index < end:
        match = TOKEN.search(masked, index, end)
        if match is None:
            break
        index = match.end()
        if match["attribute"]:
            internal |= match[0] == "@internal"
            suffix = re.match(r"\s*\(", masked[index:end])
            if suffix:
                index = balanced_end(masked, index + suffix.end() - 1)
            continue
        name_match = re.match(r"[A-Za-z_]\w*", masked[match.start():end])
        if not name_match:
            continue
        name = name_match[0]
        index = match.start() + len(name)
        suffix = re.match(r"\s*([({])", masked[index:end])
        if suffix:
            index = balanced_end(masked, index + suffix.end() - 1)
        signature = compact(source[match.start():index])
        if not internal and not name.startswith("_") and public_text(signature):
            yield Export(owner, name, "variant", signature, file=file, line=source.count("\n", 0, match.start()) + 1)
        internal = False
        # A discriminant can contain identifiers that are not variant names.
        discriminant = re.match(r"[ \t]*=[^,\n}]*", masked[index:end])
        if discriminant:
            index += discriminant.end()


def impl_scope(masked, index):
    # Skip balanced type arguments on the binder, trait and target separately.
    def skip_args(offset):
        args = re.compile(r"\s*\[").match(masked, offset)
        return balanced_end(masked, args.end() - 1) if args else offset

    name = IDENTIFIER.match(masked, skip_args(index))
    if not name:
        return None
    index = skip_args(name.end())
    trait = ""
    target = re.compile(r"\s*for\b").match(masked, index)
    if target:
        trait = name[1]
        name = IDENTIFIER.match(masked, target.end())
        if not name:
            return None
        index = skip_args(name.end())
    body = re.compile(r"\s*\{").match(masked, index)
    if body:
        return name[1], trait, body.end()


def scan_exports(source, masked, file=""):
    index = 0
    internal = False
    hidden = False
    forbidden = set()
    exports = set()
    owner = trait = ""
    fields = False
    while match := TOKEN.search(masked, index):
        index = match.end()
        if match["attribute"]:
            internal |= match[0] == "@internal"
            suffix = re.match(r"\s*\(", masked[index:])
            if suffix:
                end = balanced_end(masked, index + suffix.end() - 1)
                hidden |= match[0] == "@doc" and masked[index + suffix.end():end - 1].strip() == "hidden"
                index = end
            continue
        if match[0] == "impl" and not owner:
            scope = impl_scope(masked, index)
            if scope and not (internal or hidden):
                owner, trait, index = scope
        elif match[0] == "{":
            # Skip function bodies and any non-public declaration as a unit.
            index = balanced_end(masked, match.start())
        elif match[0] == "}":
            owner = trait = ""
            fields = False
        elif match["field"] and fields:
            end = signature_stop(masked, index, "{},;")
            signature = compact(source[match.start():end]).removeprefix("pub ")
            if not internal and not hidden and not match["field"].startswith("_") and public_text(signature):
                exports.add(Export(owner, match["field"], "field", signature, "", file,
                                   source.count("\n", 0, match.start()) + 1))
            index = end
        elif match["kind"]:
            kind, name = match["kind"], match["name"]
            visibility = (match["visibility"] or "").split()
            external = "extern" in visibility
            if not owner and (internal or external or hidden):
                forbidden.add(name)
            end = signature_stop(masked, index)
            signature = compact(source[match.start():end])
            if kind == "const":
                signature = signature.split("=", 1)[0].rstrip()
            index = end
            if (("pub" in visibility or trait) and not external and not internal and not hidden
                    and not name.startswith("_") and public_text(signature) and (not owner or kind == "fn")):
                if owner:
                    signature = signature.removeprefix("pub ").removeprefix("fn ")
                exports.add(Export(owner, name, "method" if owner else kind, signature, trait, file,
                                   source.count("\n", 0, match.start()) + 1))
                if masked[end:end + 1] == "{":
                    if kind == "enum":
                        exports.update(enum_variants(source, masked, end, name, file))
                    elif kind in {"struct", "trait"}:
                        fields = kind == "struct"
                        owner, trait = name, "" if fields else name
                        index += 1
        internal = False
        hidden = False
    return exports, forbidden


def scan_std(root):
    policy = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    sources, modules = {}, {}
    forbidden = defaultdict(set)
    for path in sorted(path for scope in ("std", "x") for path in (root / scope).rglob("*.kova")):
        relative = path.relative_to(root)
        package = ".".join(relative.parts[:2])
        if package not in policy["packages"] or not public_text(package):
            continue
        source = path.read_text(encoding="utf-8")
        masked = mask_keel_source(source)
        declared = PACKAGE_LINE.search(masked)
        if not declared or not public_text(declared[1]):
            continue
        exports, hidden = scan_exports(source, masked, relative.as_posix())
        forbidden[declared[1]].update(hidden)
        sources[relative] = (declared[1], exports, keel_imports(source))
        for module in import_paths(relative):
            if public_text(module) and (module not in modules or len(relative.parts) > len(modules[module].parts)):
                modules[module] = relative
    for package, exports, _ in sources.values():
        excluded = forbidden[package]
        exports.difference_update({
            e for e in exports
            if e.owner in excluded or e.trait in excluded or e.name in excluded
            or excluded.intersection(re.findall(r"[A-Za-z_]\w*", e.signature))
        })
    return sources, modules


def public_modules(root):
    sources, modules = scan_std(root)
    exports = {}
    canonical = {}
    for module, entry in sorted(modules.items(), key=lambda item: (item[0].count("."), item[0])):
        for export in sorted(signatures_in_module(entry, sources, modules)):
            # Prefer the shortest verified facade. Symbols in separate packages
            # can share a name and signature.
            identity = sources[entry][0], export
            canonical.setdefault(identity, module)
            exports.setdefault(module, []).append((canonical[identity], export))
    return exports


def words(name):
    return re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).lower())


def fallback_example(export, members):
    generic = export.signature.removeprefix(f"pub {export.kind} {export.name}").strip()
    if export.kind == "enum" and not generic.startswith("["):
        for variant in members:
            if variant.kind == "variant" and variant.signature == variant.name:
                return f"let value = {export.name}.{variant.name}"
    if generic.startswith("["):
        generic = generic[:balanced_end(generic, 0)]
    else:
        generic = ""
    parameters = re.findall(r"(?:^|,)\s*(?:const\s+)?([A-Za-z_]\w*)", generic[1:-1])
    arguments = f"[{', '.join(parameters)}]" if parameters else ""
    return f"fn example{generic}(value: {export.name}{arguments}) {{}}"


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def type_card(symbol, export, members, import_line, example=None, preferred=""):
    by_name = {member.name: member for member in members}
    primary = next((by_name[name] for name in FACTORIES if name in by_name), None)
    clean = [name for name in CLEANUP if name in by_name]
    example = example or EXAMPLES.get(symbol) or fallback_example(export, members)
    cleanup = f"Cleanup: defer .{clean[0]}() (`using let` is unavailable)" if clean else None
    card = {
        "import": import_line,
        "constructor": f"{export.name}.{primary.signature}" if primary else None,
        "cleanup": cleanup,
        "members": [],
        "example": example,
    }
    order = {name: rank for rank, name in enumerate(PREFERRED_MEMBERS.get(symbol, ()))}
    candidates = sorted(
        (member for member in members
         if member != primary and (member.name == preferred or member.name not in CLEANUP)),
        key=lambda member: (member.name != preferred, order.get(member.name, len(order)), member.name),
    )
    for member in candidates[:3]:
        card["members"].append(member.signature)
    # Keep the full constructor and example whenever possible, and abbreviate
    # long member signatures to searchable names before dropping any member.
    if len(encoded(card).encode()) > CARD_LIMIT:
        card["members"] = [member.name for member in candidates[:3]]
    if len(encoded(card).encode()) > CARD_LIMIT and primary:
        card["constructor"] = f"{export.name}.{primary.name}(…)"
    if len(encoded(card).encode()) > CARD_LIMIT:
        raise ValueError(f"Type-Card for {symbol} exceeds {CARD_LIMIT} bytes")
    return card


def result(module, export, members, example=None, preferred=""):
    symbol = f"{module}.{export.name}"
    import_line = f"import {module}.{{{export.name}}}"
    row = {"symbol": symbol, "kind": export.kind, "module": module}
    if export.kind in {"struct", "enum"}:
        row["card"] = type_card(symbol, export, members, import_line, example, preferred)
    else:
        row.update(signature=export.signature, **{"import": import_line})
    return row


def render(row):
    card = row.get("card")
    if not card:
        lines = [row["symbol"], row.get("import"), row.get("signature")]
    else:
        lines = [card["import"], card["constructor"], card["cleanup"], *card["members"], card["example"]]
        if len(("\n".join(line for line in lines if line) + "\n").encode()) > CARD_LIMIT:
            raise ValueError(f"Rendered Type-Card for {row['symbol']} exceeds {CARD_LIMIT} bytes")
    return "\n".join(line for line in lines if line)


def build_rows(root):
    exact, domains, keywords, summary = (defaultdict(dict) for _ in range(4))
    policy = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    core = {name for name, package in policy["packages"].items() if package["tier"] == "core"}
    modules = public_modules(root)
    declarations = {}
    members = defaultdict(list)
    for entries in modules.values():
        for module, export in entries:
            path = f"{module}.{export.owner or export.name}"
            if export.owner:
                if export not in members[path]:
                    members[path].append(export)
            else:
                declarations[path] = (module, export)

    cards = {symbol: result(module, export, members[symbol])
             for symbol, (module, export) in sorted(declarations.items())}
    for symbol, row in cards.items():
        module, export = declarations[symbol]
        for key in (symbol, export.name):
            exact[key.lower()][symbol] = row
        for key in {*words(export.name), " ".join(words(export.name))}:
            keywords[key][symbol] = row
        for member in members[symbol]:
            member_row = result(module, export, members[symbol], preferred=member.name)
            for key in (f"{symbol}.{member.name}", f"{export.name}.{member.name}"):
                exact[key.lower()][symbol] = member_row
            for key in words(member.name):
                keywords[key].setdefault(symbol, member_row)

    for module, entries in modules.items():
        paths = sorted({f"{owner}.{e.owner or e.name}" for owner, e in entries} & cards.keys())
        domain_rows = {symbol: cards[symbol] for symbol in paths}
        domains[module].update(domain_rows)
        domains[module.removeprefix("std.")].update(domain_rows)
        for symbol in paths:
            short = declarations[symbol][1].name
            exact[f"{module}.{short}".lower()][symbol] = cards[symbol]
            for member in members[symbol]:
                exact[f"{module}.{short}.{member.name}".lower()][symbol] = result(
                    *declarations[symbol], members[symbol], preferred=member.name
                )
        package = ".".join(module.split(".")[:2])
        if package in core:
            for key in words(module.removeprefix("std.")):
                summary[key][package] = {"symbol": package, "kind": "module", "module": package}

    for key, matches in keywords.items():
        for row in matches.values():
            package = ".".join(row["module"].split(".")[:2])
            if package not in core:
                continue
            if package not in modules:
                package = row["module"]
            summary[key][package] = {"symbol": package, "kind": "module", "module": package}

    for alias, symbol in ALIASES.items():
        if symbol not in cards:
            raise ValueError(f"Rosetta alias {alias!r} cannot import {symbol}")
        exact[alias] = {symbol: cards[symbol]}
    parser = (root / "compiler/parser.kova").read_text(encoding="utf-8")
    for word, (symbol, example) in COMPILER_SURFACE.items():
        if f'at_kw(st, "{word}")' not in parser or ALIASES.get(word) != symbol:
            raise ValueError(f"Compiler surface {word!r} is missing or has an invalid std entry point")
        module, export = declarations[symbol]
        exact[word] = {symbol: result(module, export, members[symbol], example, preferred="recv")}

    rows = {}
    for prefix, table in (("e", exact), ("d", domains), ("a", keywords), ("l", summary)):
        for key, results in table.items():
            ranked = sorted(results.values(), key=lambda row: (
                row["kind"] not in {"struct", "enum"}, row["symbol"].count("."), row["symbol"]
            ))
            rows[f"{prefix}:{key}"] = ranked[:RESULT_LIMIT]
    examples = {
        (row["card"]["import"], row["card"]["example"])
        for rows_at_key in rows.values() for row in rows_at_key if "card" in row
    }
    return rows, examples


def index_bytes(rows, version):
    # Each sorted directory entry occupies one line. Offsets address the
    # contents of a record pair, relative to the start of the records array.
    payload = bytearray()
    directory = []
    spans = {}
    for key, rows_at_key in sorted(rows.items()):
        offsets = []
        for row in rows_at_key:
            record = (encoded(row) + ",\t" + encoded(render(row) + "\n")).encode()
            if record not in spans:
                if payload:
                    payload.extend(b",\n")
                payload.extend(b"[")
                spans[record] = f"{len(payload)}:{len(record)}"
                payload.extend(record)
                payload.extend(b"]")
            offsets.append(spans[record])
        directory.append(f'{encoded(key)}:"{",".join(offsets)}"')
    directory_bytes = (",\n".join(directory) + "\n").encode("ascii")
    header = (f'{{"schema_version":{SCHEMA_VERSION},"version":{encoded(version)},'
              f'"directory_bytes":{len(directory_bytes)},\n"directory":{{\n').encode("ascii")
    return header + directory_bytes + b'},\n"records":[\n' + payload + b"\n]}\n"


def doc_examples(examples):
    modules = defaultdict(list)
    for import_line, example in sorted(examples):
        modules[import_line.split(".{", 1)[0]].append((import_line, example))
    blocks = []
    for entries in modules.values():
        imports = dict.fromkeys(import_line for import_line, _ in entries)
        lines = ["```kova,no_run", *imports]
        for index, (_, example) in enumerate(entries):
            if example.startswith("fn "):
                example = re.sub(r"^fn \w+", f"fn query_example_{index}", example)
            else:
                example = f"fn query_example_{index}() {{ {example} }}"
            lines.append(example)
        lines.append("```")
        blocks.append("\n".join("/// " + line for line in lines))
    return ("\n///\n".join(blocks) + "\n").encode()


def publish(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            temporary.chmod(0o644)
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--doc-examples", type=Path, required=True)
    args = parser.parse_args()
    version = VERSION.search((args.root / "compiler/kova_s1.kova").read_text(encoding="utf-8"))
    if not version:
        raise ValueError("Cannot bind the query index to the Stage-1 compiler version")
    rows, examples = build_rows(args.root)
    publish(args.out, index_bytes(rows, version[1]))
    publish(args.doc_examples, doc_examples(examples))


if __name__ == "__main__":
    main()
