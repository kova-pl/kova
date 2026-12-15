"""Compile the public std surface into the versioned kova query index."""

import argparse
from collections import Counter, defaultdict
from math import log
from dataclasses import dataclass, replace
import struct
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from std_visibility import PRIVATE_STD
from audit_std_core_boundaries import keel_imports, mask_keel_source
from generate_std_capability_index import EXPERIMENTAL_PACKAGE, import_paths, signatures_in_module
from check_diagnostic_registry import parse_registry


CARD_LIMIT = 450
SCHEMA_VERSION = 2
PACKAGE_LINE = re.compile(r"(?m)^package\s+((?:std|x)(?:\.[A-Za-z_]\w*)+)[ \t]*$")
PRIVATE_NAME = re.compile(r"\b_\w*\b(?!\s*:)")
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
    "regex": "std.regex.Regex",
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
    "std.collections.HashMap": 'let map = HashMap[String, i64].new(); defer map.drop()',
    "std.collections.Vec": 'let values = Vec[i64].new(); defer values.drop()',
    "std.regex.Regex": 'let re = Regex.compile("a+") catch { return }; defer re.drop()',
    "std.json.JsonBuilder": 'let mut json = JsonBuilder.new(); defer json.close()',
    "std.http.HttpClient":
        'fn fetch() -> i64 { let r = HttpClient.get_url("http://localhost/") catch { return 0 }; return r.status }',
    "std.net.TcpListener": 'let mut s = TcpListener.bind("127.0.0.1", 0) catch { return }; defer s.close()',
    "std.fs.File": 'fn read(mut file: File, dst: []mut u8) -> usize { return file.read(dst) catch { return 0 } }',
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
CLEANUP = ("drop", "destroy", "close", "release", "dispose", "deinit", "teardown", "abort")
FACTORIES = ("new", "create", "open", "bind", "connect", "compile", "msg", "parse", "with_capacity")


@dataclass(frozen=True, order=True)
class Export:
    owner: str
    name: str
    kind: str
    declaration: str
    trait: str = ""
    file: str = ""
    line: int = 1
    experimental: bool = False
    unique: bool = False
    annotations: tuple[str, ...] = ()
    cost_tags: tuple[str, ...] = ()
    complexity: str = ""

    def render_signature(self, prefix=""):
        return " ".join((*self.annotations, prefix + self.declaration))

    @property
    def signature(self):
        return self.render_signature()


def compact(text):
    return " ".join(text.split())


def public_text(text):
    return not (PRIVATE_NAME.search(text) or PRIVATE_STD.search(text)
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
                stop = balanced_end(masked, index + suffix.end() - 1)
                internal |= match[0] == "@doc" and masked[index + suffix.end():stop - 1].strip() == "hidden"
                index = stop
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
    experimental = False
    forbidden = set()
    exports = set()
    owner = trait = ""
    fields = False
    attributes = []
    cost_tags = []
    complexity = ""
    while match := TOKEN.search(masked, index):
        index = match.end()
        if match["attribute"]:
            if match[0] in {"@io", "@pure", "@unsafe", "@must_use", "@unique"}:
                attributes.append(match[0])
            if match[0] in {"@io", "@pure", "@unsafe", "@no_alloc", "@no_suspend", "@view"}:
                cost_tags.append(match[0])
            internal |= match[0] == "@internal"
            experimental |= match[0] == "@experimental"
            suffix = re.match(r"\s*\(", masked[index:])
            if suffix:
                end = balanced_end(masked, index + suffix.end() - 1)
                raw_args = source[index + suffix.end():end - 1]
                hidden |= match[0] == "@doc" and masked[index + suffix.end():end - 1].strip() == "hidden"
                if match[0] == "@complexity":
                    steps_m = re.search(r'steps\s*:\s*"([^"]+)"', raw_args)
                    if steps_m:
                        complexity = steps_m.group(1).strip()
                    alloc_m = re.search(r'max_allocs\s*:\s*(\d+)', raw_args)
                    if alloc_m:
                        if int(alloc_m.group(1)) == 0:
                            cost_tags.append("@no_alloc")
                        else:
                            cost_tags.append("@bounded_alloc")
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
                                   source.count("\n", 0, match.start()) + 1, experimental, "@unique" in attributes,
                                   tuple(attributes) if kind == "fn" else (),
                                   tuple(dict.fromkeys(cost_tags)), complexity))
                if masked[end:end + 1] == "{":
                    if kind == "enum":
                        exports.update(enum_variants(source, masked, end, name, file))
                    elif kind in {"struct", "trait"}:
                        fields = kind == "struct"
                        owner, trait = name, "" if fields else name
                        index += 1
        attributes.clear()
        cost_tags.clear()
        complexity = ""
        internal = False
        hidden = False
        experimental = False
    return exports, forbidden


def restricted_bindings(masked):
    names = set()
    for module, items in re.findall(r"\bimport\s+([\w.]+)\.\s*\{([^}]*)\}", masked):
        if not public_text(module):
            for item in items.split(","):
                if item.strip():
                    names.add(item.split()[-1])  # Local name, including "Type as Alias".
    return names


def scan_std(root, experimental_modules=None):
    policy = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    sources, modules = {}, {}
    forbidden = defaultdict(set)
    for symbol in policy.get("query_excluded_symbols", []):
        package, name = symbol.rsplit(".", 1)
        forbidden[package].add(name)
    restricted = {}
    experimental_packages = set()
    for path in sorted(path for scope in ("std", "x") for path in (root / scope).rglob("*.kova")):
        relative = path.relative_to(root)
        package = ".".join(relative.parts[:2])
        if policy["packages"].get(package, {}).get("tier", "INTERNAL_ONLY") == "INTERNAL_ONLY" or not public_text(package):
            continue
        source = path.read_text(encoding="utf-8")
        masked = mask_keel_source(source)
        declared = PACKAGE_LINE.search(masked)
        if not declared or policy.get("query_files", {}).get(relative.as_posix()) != declared[1] or not public_text(declared[1]):
            continue
        if policy["packages"][package]["tier"] == "STD_EXPERIMENTAL" or EXPERIMENTAL_PACKAGE.search(masked):
            experimental_packages.add(declared[1])
        exports, hidden = scan_exports(source, masked, relative.as_posix())
        forbidden[declared[1]].update(hidden)
        restricted[relative] = restricted_bindings(masked)
        sources[relative] = (declared[1], exports, keel_imports(source))
        for module in import_paths(relative):
            if public_text(module) and (module not in modules or len(relative.parts) > len(modules[module].parts)):
                modules[module] = relative
    for relative, (package, exports, _) in sources.items():
        excluded = forbidden[package] | restricted[relative]
        exports.difference_update({
            e for e in exports
            if e.owner in excluded or e.trait in excluded or e.name in excluded
            or excluded.intersection(re.findall(r"[A-Za-z_]\w*", re.sub(r"\b\w+\s*:(?!:)", "", e.signature)))
        })
        if package in experimental_packages:
            sources[relative] = (package, {replace(e, experimental=True) for e in exports}, sources[relative][2])
    if experimental_modules is not None:
        experimental_modules.update(module for module, path in modules.items()
                                    if sources[path][0] in experimental_packages)
    return sources, modules


def public_modules(root, experimental_modules=None):
    sources, modules = scan_std(root, experimental_modules)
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


TYPE_KINDS = {"struct", "enum", "trait", "type"}
BUILTINS = set("String bool i8 i16 i32 i64 isize u8 u16 u32 u64 usize f32 f64".split())
PRIORITY = [
    "std.collections.Vec", "std.collections.HashMap", "std.collections.HashSet", "std.collections.Deque",
    "std.json.JsonBuilder", "std.json.JsonCursor", "std.http.HttpClient", "std.http.HttpResponse",
    "std.regex.Regex", "std.io.Reader", "std.io.Writer", "std.io.read_exact", "std.io.write_all",
    "std.err.AnyError", "std.task.TaskScope",
]
HINTS = {
    "string": "std.text", "option": "std.collections.Vec.get", "result": "std.err.AnyError",
    "box": "std.collections.cmap.swap_box.SwapBox", "rwlock": "std.sync.rwlock.RwLock", "duration": "std.time.Duration",
    "path": "std.path.components.PathBuf", "command": "std.process.Cmd", "vec.lenght": "Vec.len",
}


def type_card(symbol, export, members, import_line, example=None, preferred=""):
    methods = [m for m in members if m.kind != "field"]
    fields = [m.signature for m in members if m.kind == "field"]
    by_name = {member.name: member for member in methods}
    primary = next((by_name[name] for name in FACTORIES if name in by_name), None)
    clean = next((name for name in CLEANUP if name in by_name), None)
    cleanup = None
    if clean:
        cleanup = f"defer .{clean}()"
        if clean != "drop":
            cleanup += " (no using let)"
    if export.kind != "trait":
        example = example or EXAMPLES.get(symbol) or fallback_example(export, methods)
    card = {
        "import": import_line,
        "constructor": primary.render_signature(export.name + ".") if primary else None,
        "cleanup": cleanup,
        "example": example,
        "total_members": len(methods),
        "members": [],
        "fields": fields[:4],
    }
    order = {name: rank for rank, name in enumerate(PREFERRED_MEMBERS.get(symbol, ()))}
    candidates = sorted(methods, key=lambda m: (
        m.name != preferred, m == primary or m.name in CLEANUP, order.get(m.name, len(order)), m.name,
    ))
    preview = [m.signature for m in candidates if m != primary and m.name not in CLEANUP]
    card["members"] = preview[:3]
    # Trim the preview only. Exact lookups and expanded cards never abbreviate signatures.
    while len(encoded(card).encode()) > CARD_LIMIT:
        if card["members"]:
            card["members"].pop()
        elif card["fields"]:
            card["fields"].pop()
        elif card["constructor"]:
            card["constructor"] = None
        else:
            raise ValueError(f"Type-Card for {symbol} exceeds {CARD_LIMIT} bytes")
    return card, [m.signature for m in candidates], fields, primary


def encode_cost(export, primary=None):
    tags = set(export.cost_tags)
    complexity = export.complexity
    if primary is not None:
        tags.update(primary.cost_tags)
        if not complexity:
            complexity = primary.complexity
    alloc = ""
    if "@no_alloc" in tags:
        alloc = "0"
    elif "@bounded_alloc" in tags or export.name.startswith(("Bounded", "Inline", "Fixed", "Bitpack")):
        alloc = "b"
    elif "@view" in tags:
        alloc = "z"
    suspend = ""
    if "@no_suspend" in tags:
        suspend = "0"
    elif "@io" in tags:
        suspend = "m"
    elif "@pure" in tags:
        suspend = "0"
    effects = ""
    if "@pure" in tags:
        effects += "p"
    if "@io" in tags:
        effects += "i"
    if "@unsafe" in tags:
        effects += "u"
    if not (alloc or suspend or effects or complexity):
        return ""
    return f"{alloc}|{suspend}|{effects}|{complexity}"


def result(module, export, members=(), example=None, preferred="", imported=None):
    name = export.owner or export.name
    symbol = f"{module}.{name}"
    import_line = f"import {module}.{{{imported or name}}}"
    row = {"symbol": symbol, "kind": export.kind, "module": module, "scope": module.split(".")[0],
           "stability": "x" if module.startswith("x.") else "experimental" if export.experimental else "stable",
           "file": export.file, "line": export.line}
    row["_ownership"] = ("unique" if export.unique else "shared_handle" if name in
                         {"SharedBuffer", "Channel", "Mutex", "RwLock", "TaskMgr"} else "value")
    primary = None
    if export.kind in {"struct", "enum", "trait"}:
        row["card"], row["_members"], row["_fields"], primary = type_card(
            symbol, export, members, import_line, example, preferred)
        if primary:
            row["_constructor"] = primary.declaration
    else:
        row.update(signature=export.signature, **{"import": import_line})
        if export.owner:
            row.update(symbol=f"{symbol}.{export.name}", owner=name, trait=export.trait or None)
    cost_code = encode_cost(export, primary)
    if cost_code:
        row["_cost"] = cost_code
    return row


def render(row):
    card = row.get("card")
    if not card:
        # query_record prepends the symbol from the first field of the JSON row.
        lines = [row.get("import"), row.get("signature")]
    else:
        lines = [card["import"], card["constructor"], card["cleanup"], *card["members"],
                 *card["fields"], card["example"]]
    return "\n".join(line for line in lines if line)


def rank(row):
    symbol = row["symbol"]
    priority = PRIORITY.index(symbol) if symbol in PRIORITY else len(PRIORITY)
    return row["stability"] != "stable", priority, row["kind"] not in TYPE_KINDS, symbol.count("."), symbol


def build_rows(root):
    exact, domains, keywords, summary, types = (defaultdict(dict) for _ in range(5))
    implementations = defaultdict(list)
    suggestions = defaultdict(set)
    policy = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    core = {name for name, package in policy["packages"].items() if package["tier"] == "TIER1_FREEZE"}
    experimental_modules = set()
    modules = public_modules(root, experimental_modules)
    declarations = {}
    owners = defaultdict(set)
    entries = sorted({pair for entries in modules.values() for pair in entries})
    for module, export in entries:
        if not export.owner:
            symbol = f"{module}.{export.name}"
            declarations[symbol] = (module, export)
            if export.kind in TYPE_KINDS:
                owners[export.name].add(module)

    traits = {export.name for _, export in declarations.values() if export.kind == "trait"}
    members = defaultdict(list)
    for module, export in entries:
        if not export.owner:
            continue
        # Extension impls can live outside the type's module. Only attach them
        # to unambiguous public declarations. Primitives import the trait.
        candidates = owners.get(export.owner, set())
        if module not in candidates and len(candidates) == 1:
            module, = candidates
        primitive = export.owner in BUILTINS and bool(export.trait)
        if module not in candidates and not primitive:
            continue
        if export.trait and export.trait not in traits:
            # Built-in Drop has no importable std trait. Show its method on
            # the owner card without creating a separate trait lookup.
            if export.trait == "Drop" and export.name == "drop":
                members[f"{module}.{export.owner}"].append(export)
            continue
        parent = declarations.get(f"{module}.{export.owner}")
        if parent:
            export = replace(export, experimental=export.experimental or parent[1].experimental, unique=parent[1].unique)
        row = result(module, export, imported=export.trait if primitive else export.owner)
        if export.trait and export.owner != export.trait:
            key = f"i:{module}.{export.trait}.{export.owner}".lower()
            for lookup in (key, f"i:{export.trait}.{export.owner}".lower(), f"i:{export.trait}".lower()):
                implementations[lookup].append(row)
        symbol = f"{module}.{export.owner}"
        members[symbol].append(export)
        short = f"{export.owner}.{export.name}"
        suggestions[export.owner.lower()].add(short)
        for key in (row["symbol"], short):
            exact[key.lower()][row["symbol"], export.trait, export.signature] = row

    cards = {symbol: result(module, export, members[symbol])
             for symbol, (module, export) in sorted(declarations.items())}
    for symbol, row in cards.items():
        module, export = declarations[symbol]
        suggestions[str(len(export.name))].add(export.name)
        for key in (symbol, export.name):
            exact[key.lower()][symbol] = row
            if export.kind in TYPE_KINDS:
                types[key.lower()][symbol] = row
        for key in {*words(export.name), " ".join(words(export.name))}:
            keywords[key][symbol] = row
        for member in members[symbol]:
            if member.trait == "Drop":
                continue
            for key in words(member.name):
                keywords[key].setdefault(symbol, row)

    def module_row(package):
        return {"symbol": package, "kind": "module", "module": package, "scope": "std",
                "stability": "experimental" if package in experimental_modules else "stable"}

    for module, entries in modules.items():
        paths = sorted({f"{owner}.{e.owner or e.name}" for owner, e in entries} & cards.keys())
        domain_rows = {symbol: cards[symbol] for symbol in paths}
        package = ".".join(module.split(".")[:2])
        domains[module.lower()].update(domain_rows)
        if module.startswith("x."):
            domains[package].update(domain_rows)
        else:
            domains[module.removeprefix("std.").lower()].update(domain_rows)
        for symbol in paths:
            short = declarations[symbol][1].name
            alias = f"{module}.{short}".lower()
            exact[alias][symbol] = cards[symbol]
            if cards[symbol]["kind"] in TYPE_KINDS:
                types[alias][symbol] = cards[symbol]
            for member in members[symbol]:
                key = f"{symbol}.{member.name}".lower()
                exact[f"{alias}.{member.name.lower()}"].update(exact[key])
        if package in core:
            for key in words(module.removeprefix("std.")):
                summary[key][package] = module_row(package)

    for key, matches in keywords.items():
        for row in matches.values():
            package = ".".join(row["module"].split(".")[:2])
            if package in core:
                if package not in modules:
                    package = row["module"]
                summary[key][package] = module_row(package)

    for alias, symbol in ALIASES.items():
        if symbol not in cards:
            raise ValueError(f"Rosetta alias {alias!r} cannot import {symbol}")
        if alias in {"json", "http", "regex"}:
            exact[alias].update(domains[alias])
        else:
            exact[alias] = {symbol: cards[symbol]}
    parser = (root / "compiler/parser.kova").read_text(encoding="utf-8")
    for word, (symbol, example) in COMPILER_SURFACE.items():
        if f'at_kw(st, "{word}")' not in parser or ALIASES.get(word) != symbol:
            raise ValueError(f"Compiler surface {word!r} is missing or has an invalid std entry point")
        module, export = declarations[symbol]
        exact[word] = {symbol: result(module, export, members[symbol], example, preferred="recv")}

    rows = {key: sorted(group, key=rank) for key, group in implementations.items()}
    for prefix, table in (("e", exact), ("d", domains), ("a", keywords), ("l", summary), ("t", types)):
        for key, results in table.items():
            if results:
                rows[f"{prefix}:{key}"] = sorted(results.values(), key=rank)
    examples = {
        (row["card"]["import"], row["card"]["example"])
        for rows_at_key in rows.values() for row in rows_at_key if row.get("card", {}).get("example")
    }
    # Only misses consult these bounded buckets of public spellings.
    for key, names in suggestions.items():
        rows["s:" + key] = ",".join(sorted(names))
    for package in policy["packages"]:
        if package.startswith("x.") and "d:" + package in rows:
            rows["r:std." + package[2:]] = package
    rows["r:std.extract"] = "std.bytes.bitpack"
    rows["r:std.bytesize"] = "std.bytes.bytesize"
    for key, name in HINTS.items():
        if "e:" + name.lower() not in rows and "d:" + name.lower() not in rows:
            raise ValueError(f"Unknown suggestion {name}")
        rows["r:" + key] = name
    return rows, examples


CONSTRAINTS = ("zero_copy", "no_alloc", "bounded", "atomic")
HAN = re.compile(r"[\u3400-\u9fff]+")
DIAGNOSTIC_BILINGUAL_TERMS = {
    "E0101": "syntax parse token expected 语法 解析 期望",
    "E0120": "expected type syntax 缺少 类型 语法",
    "E0121": "legacy error union result syntax 旧语法 错误联合 返回值",
    "E0200": "duplicate type definition 重复 类型 定义",
    "E0201": "duplicate symbol definition 重复 符号 定义",
    "E0202": "type mismatch unknown type generic arity 类型 不匹配 未知类型 泛型 参数",
    "E0225": "c struct field ffi layout 结构体 字段 布局",
    "E0700": "retired value annotation struct pure 废弃 注解 纯值",
    "E0702": "retired context_value capability explicit 废弃 上下文 能力 显式传递",
    "E0712": "borrow escape view lifetime owner mutation slice 借用 逃逸 视图 生命周期 所有者 切片",
    "E0716": "view field enum struct storage 视图 字段 枚举 存储",
    "E0725": "retired may_suspend no_suspend suspendable 废弃 挂起 注解 协程",
    "E0801": "annotation target invalid 注解 目标 无效",
    "E0802": "duplicate conflicting annotation 重复 冲突 注解",
    "E0803": "annotation argument invalid 注解 参数 错误",
    "E0813": "comptime quota overflow bounds division zero 编译期 溢出 越界 除零",
    "E0815": "wire descriptor layout metadata annotation 布局 元数据 注解",
    "E0925": "internal private import package boundary std.internal 内部 私有 导入 边界 禁止",
    "E0935": "invariant seal ownership hir 不变量 所有权 封闭",
    "E0943": "scoped mutable callback escape overlap suspend 作用域 可变 回调 逃逸 挂起",
    "W0101": "unused import remove 未使用 导入 清理",
    "W0102": "unused variable binding 未使用 变量 绑定",
    "W0103": "unused mut mutable constant 可变 常量 警告",
    "W0104": "dead code unreachable helper 死代码 未使用 函数",
    "W0105": "unreachable code after return 不可达 代码",
    "KOV-PERF-001": "large parameter copy hot path reference 大参数 拷贝 热路径 引用 性能",
    "KOV-PERF-002": "large return copy hot path caller storage 大返回值 拷贝 热路径 性能",
    "KOV-PERF-003": "large pointer copy raw load fields 大指针 拷贝 字段 性能",
}
DIAGNOSTIC_RELATED = {
    "E0121": ["err.anyerror_context"],
    "E0712": ["io.memory_writer", "std.mem.SharedBuffer"],
    "E0925": ["std.collections"],
    "E0943": ["sync.mutex_with_lock"],
    "KOV-PERF-001": ["io.memory_writer"],
}


def recipe_cost_code(tags, code):
    alloc = "0" if "no_alloc" in tags else "b" if "bounded" in tags else "z" if "zero_copy" in tags else ""
    has_io = any(mod in code for mod in ("std.fs.", "std.net.", "std.http.", "std.task.", "std.sync.", "x.resilience."))
    suspend = "m" if has_io else "0" if ("no_alloc" in tags or "zero_copy" in tags) else ""
    effects = "i" if any(mod in code for mod in ("std.fs.", "std.net.", "std.http.", "std.task.")) else ""
    if not (alloc or suspend or effects):
        return ""
    return f"{alloc}|{suspend}|{effects}|"


def intent_terms(text):
    yield from words(text)
    for run in HAN.findall(text):
        for i in range(len(run) - 1):
            yield run[i:i + 2]


def recipe_index(root, rows, sdk):
    """Compile the posting lists once. Runtime only adds integer scores."""
    directory = {}
    documents = []
    for file in sorted((root / "std/recipes").glob("*.kova")):
        header, code = file.read_text(encoding="utf-8").split("package main", 1)
        name, contract_text, terms = [line.split(" ", 2)[2] for line in header.strip().splitlines()]
        ownership, movement, failure, *tags = contract_text.split()
        if "p:" + name in directory or f'@test("{name}")' not in code or "std.obs.Counter" in code:
            raise ValueError(f"Invalid recipe: {name}")
        full_code = "package main" + code
        cost_code = recipe_cost_code(tags, full_code)
        recipe_contract = [ownership, movement, failure] + ([cost_code] if cost_code else [])
        row = {"symbol": name, "id": name, "kind": "recipe", "constraints": tags,
               "stability": "x" if name.startswith("x.") else "stable",
               "_contract": recipe_contract, "_code": full_code}
        directory["p:" + name] = [row]
        mask = sum(1 << CONSTRAINTS.index(tag) for tag in tags)
        documents.append((name, mask, (name, terms, " ".join(tags))))
    recipe_count = len(documents)
    # A single canonical posting per public declaration, including Rosetta
    # spellings. Reuse the symbol index for the corresponding card.
    aliases = defaultdict(list)
    for alias, symbol in ALIASES.items():
        aliases[symbol].append(alias)
    symbols = {r["symbol"]: r for key, group in rows.items() if key.startswith("t:") or key.startswith("d:")
               for r in group}
    for name, row in sorted(symbols.items(), key=lambda pair: rank(pair[1])):
        short = name.rsplit(".", 1)[1]
        documents.append((name.lower(), 0, (short + " " + short.lower(), " ".join(aliases[name]), row["module"])))
    diag_start = len(documents)
    registry_path = root / "compiler/diagnostics/registry.kova"
    if registry_path.is_file():
        rules = parse_registry(registry_path.read_text(encoding="utf-8"))
        for code, rule in sorted(rules.items()):
            if rule.get("status") != "active":
                continue
            key = code.lower()
            slug = rule["slug"]
            rendered = (f"{slug} [{rule['category']}]\n"
                        f"invariant: {rule['invariant']}\n"
                        f"wrong: {rule['wrong']}\n"
                        f"right: {rule['right']}\n")
            diag_row = {
                "symbol": code, "id": code, "kind": "diagnostic",
                "code": code, "slug": slug, "category": rule["category"],
                "invariant": rule["invariant"], "wrong": rule["wrong"], "right": rule["right"],
                "stability": "stable",
                "_contract": [rule["category"], "machine" if rule.get("machine_applicable") else "manual",
                              "agent_deny" if rule.get("agent_deny") else "diagnostic"],
                "_code": rendered,
            }
            if code in DIAGNOSTIC_RELATED:
                diag_row["related"] = DIAGNOSTIC_RELATED[code]
            directory["x:" + key] = [diag_row]
            slug_key = slug.lower()
            if slug_key != key and ("x:" + slug_key) not in directory:
                directory["x:" + slug_key] = [diag_row]
            bilingual = DIAGNOSTIC_BILINGUAL_TERMS.get(code, "")
            # Index curated bilingual diagnostics + exact code/slug in BM25F.
            if bilingual or code in DIAGNOSTIC_RELATED:
                documents.append((key, 0, (code + " " + slug, bilingual,
                                           rule["invariant"] + " " + rule["wrong"])))
            else:
                documents.append((key, 0, (code + " " + slug, "", "")))
    postings = defaultdict(list)
    descriptors = []
    # BM25F field lengths are normalized separately for recipes, symbols, and diagnostics.
    groups = [
        (0, documents[:recipe_count]),
        (recipe_count, documents[recipe_count:diag_start]),
        (diag_start, documents[diag_start:]),
    ]
    for start, group in groups:
        if not group:
            continue
        fields = [[Counter(intent_terms(text)) for text in doc[2]] for doc in group]
        means = [max(1, sum(sum(f.values()) for f in column) / len(group)) for column in zip(*fields)]
        df = Counter(term for doc in fields for term in set().union(*doc))
        for number, ((key, tags, _), doc) in enumerate(zip(group, fields), start):
            descriptors.append(f"{key}:{tags}:{len(set().union(*doc))}")
            for term in sorted(set().union(*doc)):
                tf = sum(weight * field[term] / (0.5 + 0.5 * sum(field.values()) / mean)
                         for field, mean, weight in zip(doc, means, (4, 3, 1)))
                idf = log((len(group) + 1) / (df[term] + 0.5))
                score = round(100 * idf * 2.2 * tf / (1.2 + tf))
                if number < recipe_count:
                    score *= 6
                elif number >= diag_start:
                    score *= 3
                postings[term].append(f"{number}:{score}")
    directory["n:docs"] = ",".join(descriptors)
    directory["n:recipes"] = str(recipe_count)
    directory["n:diags"] = str(diag_start)
    for term, hits in postings.items():
        directory["w:" + term] = ",".join(hits)
    return index_bytes(directory, sdk)


def contract(row):
    if "_contract" in row:
        return row["_contract"]
    signature = row.get("_constructor", row.get("signature", ""))
    movement = ("move" if re.search(r"\bmove ", signature) else
                "borrow" if "self" in signature or "[]" in signature or "mut " in signature else "copy")
    returns = signature.rpartition(" -> ")[2] if " -> " in signature else ""
    base = [row.get("_ownership", "value"), movement,
            returns if returns.startswith(("Result[", "Option[")) else "infallible"]
    if row.get("_cost"):
        base.append(row["_cost"])
    return base


def index_bytes(rows, version):
    # Each directory entry occupies one line. Spans address a compact JSON
    # row and rendered text, with two more arrays for expandable cards.
    payload = bytearray()
    directory = []
    spans = {}
    for key, rows_at_key in sorted(rows.items()):
        if not (re.fullmatch(r"[a-z]:[A-Za-z0-9_. -]+", key) or (key.startswith("w:") and HAN.fullmatch(key[2:]))):
            raise ValueError(f"Invalid unescaped ASCII directory key: {key!r}")
        if isinstance(rows_at_key, str):
            if not re.fullmatch(r"[A-Za-z0-9_.,:-]+", rows_at_key):
                raise ValueError(f"Invalid suggestion list for {key}")
            directory.append(f'{encoded(key)}:{encoded(rows_at_key)}')
            continue
        offsets = []
        for row in rows_at_key:
            public = {k: v for k, v in row.items() if not k.startswith("_")}
            parts = [public, row.get("_code") or render(row) + "\n", contract(row)]
            if "card" in row:
                parts.extend((row["_members"], row["_fields"]))
            record = ",\t".join(map(encoded, parts)).encode()
            if record not in spans:
                if payload:
                    payload.extend(b",\n")
                payload.extend(b"[")
                spans[record] = f"{len(payload)}:{len(record)}"
                payload.extend(record)
                payload.extend(b"]")
            offsets.append(spans[record])
        directory.append(f'{encoded(key)}:"{",".join(offsets)}"')
    directory_bytes = (",\n".join(directory) + "\n").encode("utf-8")
    header = (f'{{"schema_version":{SCHEMA_VERSION},"version":{encoded(version)},'
              f'"sdk_id":"query-v3-{version}","fingerprint":"0000000000000000","directory_bytes":{len(directory_bytes)},'
              f'"payload_bytes":{len(payload)},\n"directory":{{\n').encode("ascii")
    data = header + directory_bytes + b'},\n"records":[\n' + payload + b"\n]}\n"
    # Word-wise FNV on aligned little-endian blocks, mirrored by query_open.
    checksum = 0xcbf29ce484222325
    end = len(data) & ~7
    for word, in struct.iter_unpack("<Q", memoryview(data)[len(header) & ~7:end]):
        checksum = ((checksum ^ word) * 1099511628211) & 0xffffffffffffffff
    for byte in data[end:]:
        checksum = ((checksum ^ byte) * 1099511628211) & 0xffffffffffffffff
    return data.replace(b'0000000000000000', f"{checksum:016x}".encode(), 1)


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


def verify_doc_examples(root, compiler, data):
    fences = data.count(b"/// ```kova,no_run\n")
    expected = f"doc-test result: ok. {fences} passed; 0 failed; 0 ignored"
    with tempfile.TemporaryDirectory(prefix="kova-query-doc-") as directory:
        compiler = compiler.resolve()
        if not compiler.is_relative_to(root):
            # Bundled annotation privileges follow the executable's SDK.
            sdk = Path(directory) / "sdk"
            (sdk / "bin").mkdir(parents=True)
            for name in ("std", "core", "runtime", "x"):
                shutil.copytree(root / name, sdk / name)
            for library in compiler.parent.glob("*keel_llvm_bridge*"):
                if library.suffix in {".dll", ".dylib", ".so"}:
                    shutil.copy2(library, sdk / "bin")
            compiler = Path(shutil.copy2(compiler, sdk / "bin"))
            root = sdk
        env = dict(os.environ, KOVA_STD_DIR=str(root / "std"), KEEL_STD_DIR=str(root / "std"),
                   KEEL_INSTALLED_ROOT=str(root), KEEL_SOURCE_ROOT=str(root))
        source = Path(directory) / "std_query_examples.kova"
        source.write_bytes(data)
        compiler = str(compiler)
        check = subprocess.run([compiler, "test", "--doc", str(source), "--compiler", compiler],
                               cwd=directory, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding="utf-8", errors="replace")
    lines = check.stdout.splitlines()
    if check.returncode or not fences or not lines or lines[-1] != expected:
        # Keep diagnostics for early failures even when many later fences pass.
        diagnostics = [line for line in lines if not (line.startswith("test ") and line.endswith(" ... ok"))]
        raise ValueError("Indexed examples failed compilation\n" + "\n".join(diagnostics[-80:]))
    print(expected)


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
    parser.add_argument("--out", type=Path)
    parser.add_argument("--doc-examples", type=Path)
    parser.add_argument("--compiler", type=Path, help="Stage-1 compiler required when publishing indexes")
    parser.add_argument("--update-fingerprints", action="store_true",
                        help="refresh the checked-in compiler constants after changing the SDK surface")
    args = parser.parse_args()
    publishing = args.out is not None or args.doc_examples is not None
    if publishing and not (args.out and args.doc_examples and args.compiler):
        parser.error("publishing requires --out, --doc-examples and --compiler")
    if not publishing and not args.update_fingerprints:
        parser.error("specify outputs to publish or use --update-fingerprints alone")
    args.root = args.root.resolve()
    version = VERSION.search((args.root / "compiler/kova_s1.kova").read_text(encoding="utf-8"))
    if not version:
        raise ValueError("Cannot bind the query index to the Stage-1 compiler version")
    rows, examples = build_rows(args.root)
    symbols = index_bytes(rows, version[1])
    surface = json.loads(symbols)["fingerprint"]
    sdk = version[1] + "-" + surface
    recipes = recipe_index(args.root, rows, sdk)
    if len(symbols) > 5_000_000 or len(recipes) > 300_000:
        raise ValueError(f"Query index budget exceeded: {len(symbols)}, {len(recipes)}")
    # Keep std battery inputs outside Stage-1 while pinning both installed
    # indexes to this compiler, including recipe-only changes.
    constants = args.root / "compiler/query_fingerprints.kova"
    expected = (
        "// Generated by scripts/generate_std_query_index.py --update-fingerprints\n"
        "package kova_stage1\n\n"
        f'pub const QUERY_SYMBOLS: String = "{surface}"\n'
        f'pub const QUERY_RECIPES: String = "{json.loads(recipes)["fingerprint"]}"\n'
    )
    if not args.update_fingerprints and constants.read_text(encoding="utf-8") != expected:
        parser.error("stale compiler/query_fingerprints.kova, rerun with --update-fingerprints alone")
    if publishing:
        data = doc_examples(examples)
        try:
            verify_doc_examples(args.root, args.compiler, data)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    if args.update_fingerprints:
        publish(constants, expected.encode())
    if not publishing:
        return
    publish(args.out.with_name("std_query_recipes.index"), recipes)
    publish(args.out, symbols)
    publish(args.doc_examples, data)


if __name__ == "__main__":
    main()
