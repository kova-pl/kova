#!/usr/bin/env python3
"""Audit seed and production reachability and verify native runtime link providers."""

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from check_rt_abi_parity import ROOT, nm_definitions, normalize, object_format


BUCKETS = ("seed_only", "shared", "production_only", "unreferenced_or_internal")
PRODUCTION_TREES = ("compiler", "core", "std", "runtime", "tests")
IDENT = r"[A-Za-z_]\w*"
COMMENTS = r"//[^\n]*|/\*[\s\S]*?\*/"
QUOTED = r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\\n])*'|`[^`]*`'''
NONCODE = re.compile(rf"(?P<comment>{COMMENTS})|{QUOTED}")
PARENS = re.compile(r"[()]")
BODY_START = re.compile(r"\s*\{")
C_PREFIX = rf"(?P<type>(?:{IDENT}[\s*]+)+?)"
C_FUNCTION = re.compile(rf"^[ \t]*{C_PREFIX}(?P<name>{IDENT})\s*\(", re.M | re.ASCII)
C_DATA = re.compile(
    rf"^{C_PREFIX}(?P<name>{IDENT})\s*(?:\[[^\n;]*\]\s*)?(?P<end>[=;])",
    re.M | re.ASCII,
)
C_DIRECTIVE = re.compile(r"^[ \t]*\#(?:[^\n\\]|\\[^\n]|\\\n)*", re.M)
C_ATTRIBUTE = re.compile(r"\b(?:__attribute__|__declspec|KEEL_WASM_HOST_EXPORT)\s*\(")
C_NONDEFINITION = frozenset(("static", "typedef", "return", "else", "goto"))
KOVA_EXPORT = re.compile(
    rf'@export\s*(?:\(\s*(?:symbol\s*:\s*)?"(?P<alias>{IDENT})"\s*\))?'
    rf'(?:\s*@\w+(?:\([^\n]*\))?)*\s+(?:pub\s+)?(?:unsafe\s+)?'
    rf'(?:extern\s+"C"\s+)?fn\s+(?P<name>{IDENT})\b'
)
KOVA_EXTERN = re.compile(rf'\bextern\s+"C"\s+fn\s+({IDENT})\s*\(')
IR_GLOBAL = re.compile(rf'@(?:"({IDENT})"|({IDENT})(?![\w.$-]))')
IR_DEFINITION = re.compile(
    rf'^\s*(?:define\b[^@\n]*@(?:"({IDENT})"|({IDENT})(?![\w.$-]))'
    rf'|@(?:"({IDENT})"|({IDENT})(?![\w.$-]))[ \t]*=(?![ \t]*extern(?:al|_weak)\b))',
    re.M,
)
BITCODE_RUNTIME_PREFIX = re.compile(rb"keel_|kova_|kovar_")
MAP_NAME = re.compile(r"[A-Za-z_.$][\w.$]*", re.ASCII)
MACH_OBJECT = re.compile(r"^\s*\[\s*(\d+)\]\s+(.+)$")
MACH_SYMBOL = re.compile(r"^\s*(0x[\da-f]+)\s+0x[\da-f]+\s+\[\s*(\d+)\]\s+(\S+)\s*$", re.I)
GNU_ROW = re.compile(
    r"^\s*(?:(?:\.[^\s]+|\*fill\*)\s+)?(0x[\da-f]+)\s+(?:(0x[\da-f]+)(?:\s+|$))?(.*?)\s*$",
    re.I,
)
LLD_ROW = re.compile(r"^\s*([\da-f]+)\s+[\da-f]+\s+[\da-f]+\s+\d+\s+(.+?)\s*$", re.I)
LLD_INPUT = re.compile(r"^(.+?):\(\..*\)$")
ARCHIVE_MEMBER = re.compile(r"^(.+\.(?:a|lib))\((.+)\)$", re.I)

FILE_SUBSYSTEM = {
    "bytes": "mem", "carrier": "sched", "collections": "mem", "coro": "sched",
    "err": "core", "host": "os", "http": "net", "keel": "core", "stack": "sched",
    "stackless": "sched", "tls": "net", "types": "mem", "wasip2": "os", "wasm": "core",
}
SYMBOL_SUBSYSTEM = (
    ("chan", ("vthread_chan_", "vthread_slot_", "sync_chan_", "sync_permit_", "chan_",
              "abi_select_")),
    ("sched", ("vthread_", "ws_sched_", "local_sched_", "os_sched_", "sched_", "sl_",
               "stackless_", "coro_", "task_")),
    ("mem", ("mem_", "alloc_", "arena_", "borrow_", "chunk_", "island_", "gc_",
             "bytes_", "str_", "buf_", "ivec_", "svec_", "typed_buf_", "collection_")),
    ("obs", ("obs_",)),
    ("sync", ("sync_", "mutex_", "sem_", "completion_", "cancel_", "wait_")),
    ("net", ("net_", "tcp_", "udp_", "dns_", "http_", "tls_")),
    ("fs", ("fs_", "file_", "path_", "read_file", "write_file", "remove_file",
            "remove_dir", "make_temp_dir")),
    ("os", ("os_", "host_", "env_", "crypto_", "argc", "argv", "monotonic_", "wall_")),
    ("io", ("io_", "print", "eprint", "offload_", "reactor_")),
    ("debug", ("debug_", "crash_")),
)


def read_text(path):
    return path.read_text(encoding="utf-8")


def closing_paren(source, opening):
    depth = 1
    for match in PARENS.finditer(source, opening + 1):
        depth += 1 if match[0] == "(" else -1
        if depth == 0:
            return match.end()
    return len(source)


def mask_comments(source, *, strings=False):
    def replacement(match):
        if match.lastgroup == "comment" or strings:
            return "\n" * match[0].count("\n") or " "
        return match[0]

    return NONCODE.sub(replacement, source)


def c_symbols(source):
    source = mask_comments(source, strings=True)
    # A platform-specific #define can rename a function declarator, as with
    # KEEL_ENTRY_FALLBACK in rt_coro_pal.c. Inventory both target variants.
    aliases = defaultdict(set)
    for macro, name in re.findall(r"^[ \t]*#define[ \t]+([A-Z_]\w*)[ \t]+([a-z_]\w*)[ \t]*$", source, re.M):
        aliases[macro].add(name)
    source = C_DIRECTIVE.sub("\n", source)
    parts = []
    cursor = 0
    for match in C_ATTRIBUTE.finditer(source):
        if match.start() >= cursor:
            parts.append(source[cursor:match.start()])
            cursor = closing_paren(source, match.end() - 1)
    parts.append(source[cursor:])
    source = " ".join(parts)
    for match in C_FUNCTION.finditer(source):
        if C_NONDEFINITION.intersection(re.findall(IDENT, match["type"])):
            continue
        end = closing_paren(source, match.end() - 1)
        if BODY_START.match(source, end):
            yield from aliases.get(match["name"], {match["name"]})
    for match in C_DATA.finditer(source):
        types = set(re.findall(IDENT, match["type"]))
        if (not types & C_NONDEFINITION and types not in ({"struct"}, {"union"}, {"enum"})
                and (match["end"] == "=" or "extern" not in types)):
            yield match["name"]


def subsystem(name, path):
    short = re.sub(r"^(?:keel_|kova_)(?:rt_)?", "", name)
    for label, prefixes in SYMBOL_SUBSYSTEM:
        if short.startswith(prefixes):
            return label
    stem = path.stem.removeprefix("rt_").split("_")[0]
    return FILE_SUBSYSTEM.get(stem, stem if stem in dict(SYMBOL_SUBSYSTEM) else "core")


def c_inventory(root):
    definitions = defaultdict(set)
    for path in sorted((root / "runtime/native").glob("*.c")):
        for name in c_symbols(read_text(path)):
            definitions[name].add(path.relative_to(root))
    return dict(definitions)


def kova_exports(root):
    exports = set()
    runtime = root / "runtime"
    roots = list(runtime.rglob("c_abi_exports.kova"))
    wait_core = runtime / "sync/wait_core_exports.kova"
    if wait_core.is_file():
        roots.append(wait_core)
    for path in sorted(roots):
        source = mask_comments(read_text(path))
        exports.update(match["alias"] or match["name"] for match in KOVA_EXPORT.finditer(source))
        for match in KOVA_EXTERN.finditer(source):
            end = closing_paren(source, match.end() - 1)
            if re.match(r"(?:[ \t]*->[^\n;{]+)?\s*\{", source[end:]):
                exports.add(match[1])
    return exports


def production_paths(root, candidates):
    paths = sorted(path.relative_to(root) for directory in PRODUCTION_TREES
                   for path in (root / directory).rglob("*.kova"))
    rg = shutil.which("rg")
    if rg and paths and candidates:
        # Fixed-string prefilter only. Parse the same source tokens with or
        # without rg. Explicit filenames avoid local ignore rules.
        try:
            result = subprocess.run(
                [rg, "--no-config", "--text", "--no-unicode", "-lwF0", "-f", "-", "--",
                 *(path.as_posix() for path in paths)],
                cwd=root, input="\n".join(sorted(candidates)) + "\n",
                capture_output=True, text=True, encoding="utf-8",
            )
        except OSError:
            pass  # An argument list too large for the host can use the Python scan.
        else:
            if result.returncode in (0, 1):
                paths = sorted(Path(path) for path in result.stdout.split("\0") if path)
    return paths


def production_source_references(root, candidates):
    prefixes = "|".join(re.escape(prefix) for prefix in sorted({name[:4] for name in candidates}))
    tokens = re.compile(
        rf"{COMMENTS}|(?P<string>{QUOTED})|\bfn\s+{IDENT}(?=\s*[(\[])"
        rf"|\b(?P<symbol>(?:{prefixes})\w*)\b", re.ASCII,
    )
    found = set()
    for path in production_paths(root, candidates):
        for literal, symbol in tokens.findall(read_text(root / path)):
            if symbol in candidates:
                found.add(symbol)
            elif literal and path.parts[0] == "compiler":
                # Stage-1 also emits runtime references as LLVM IR strings.
                # Keep exact symbol literals such as the llvm_ir_stackless constants.
                if literal[1:-1] in candidates:
                    found.add(literal[1:-1])
                found.update((a or b) for a, b in IR_GLOBAL.findall(literal) if (a or b) in candidates)
    return found


def llvm_tools(tool):
    if found := shutil.which(tool):
        yield found
    if brew := shutil.which("brew"):
        candidate = Path(brew).parent.parent / "opt/llvm/bin" / tool
        if candidate.is_file():
            yield str(candidate)


def nm_commands(explicit=None):
    if explicit:
        return [explicit]
    return list(dict.fromkeys([*llvm_tools("llvm-nm"), *filter(None, (shutil.which("nm"),))]))


def nm_undefined(output):
    for line in output.splitlines():
        if match := re.fullmatch(r"\s*(\S+)\s+[Uwv](?:\s+[\da-fA-F]+){0,2}\s*", line):
            yield match[1]


def read_nm(path, commands, *, undefined=False):
    fmt = object_format(path)
    failures = []
    options = ["-P", "-g", "-u"] if undefined else ["-P", "-g"]
    for command in commands:
        try:
            result = subprocess.run([command, *options, str(path.resolve())],
                                    capture_output=True, text=True, errors="replace",
                                    env={**os.environ, "LC_ALL": "C"})
        except OSError as error:
            failures.append(f"{Path(command).name}: {error.strerror}")
            continue
        # Some nm versions return success for a bitcode archive they could
        # not decode. Treat reported inspection errors as tool failures.
        if result.returncode == 0 and not re.search(r"error:|plugin needed", result.stderr, re.I):
            return result.stdout, fmt
        failures.append(f"{Path(command).name}: {result.stderr.strip() or result.returncode}")
    raise ValueError(f"cannot read symbols from {path}: " + "; ".join(failures or ["install llvm-nm or nm"]))


def nm_symbols(path, commands, *, undefined=False):
    output, fmt = read_nm(path, commands, undefined=undefined)
    parse = nm_undefined if undefined else nm_definitions
    return {normalize(name, fmt) for name in parse(output)}


def binary_definitions(path, commands):
    output, fmt = read_nm(path, commands)
    defined = defaultdict(set)
    for line in output.splitlines():
        for name in nm_definitions(line):
            defined[normalize(name, fmt)].add(int(line.split()[2], 16))
    return defined


def seed_symbol_list(path, candidates):
    found = set()
    for line in read_text(path).splitlines():
        fields = line.partition("#")[0].split()
        if len(fields) == 1:
            found.add(fields[0])
        elif len(fields) >= 2 and fields[1] in ("U", "w", "v"):
            found.add(fields[0])
        elif len(fields) == 2 and fields[0] in ("U", "w", "v"):
            found.add(fields[1])
    return found | {name[1:] for name in found if name.startswith("_") and name not in candidates}


def ir_references(source):
    source = re.sub(r';(?=(?:[^"\n]*"[^"\n]*")*[^"\n]*$)[^\n]*', "", source, flags=re.M)
    defined = {next(name for name in match if name) for match in IR_DEFINITION.findall(source)}
    return {a or b for a, b in IR_GLOBAL.findall(source)} - defined


def fallback_seed(path, raw, candidates):
    if not raw.startswith((b"BC\xc0\xde", b"\xde\xc0\x17\x0b")):
        source = raw.decode("utf-8")
        if re.search(r"^\s*(?:@|(?:declare|define|source_filename|target triple)\b)", source, re.M):
            return ir_references(source), "llvm_ir", path
        raise ValueError(f"{path}: expected LLVM bitcode or textual LLVM IR")
    companion = path.with_suffix(".ll")
    if companion.is_file():
        return ir_references(read_text(companion)), "llvm_ir", companion
    # KIR records explicit externs but the compiler can add calls when
    # lowering them. Also protect names visible in the bitcode string data.
    # Substring matches can overattribute seed use, so label this evidence.
    companion = path.with_suffix(".kir")
    found = set()
    if companion.is_file():
        found.update(re.findall(rf"^EXT\s+({IDENT})\b", read_text(companion), re.M))
    groups = defaultdict(list)
    for name in candidates:
        encoded = name.encode()
        if len(encoded) >= 10 and BITCODE_RUNTIME_PREFIX.match(encoded):
            groups[encoded[:10]].append((encoded, name))
        elif encoded in raw:
            found.add(name)
    if groups:
        for match in BITCODE_RUNTIME_PREFIX.finditer(raw):
            offset = match.start()
            found.update(name for encoded, name in groups.get(raw[offset:offset + 10], ())
                         if raw.startswith(encoded, offset))
    return found, "conservative_kir_and_bitcode_strings" if companion.is_file() else "conservative_bitcode_strings", path


def relative(path, root):
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _resolve_manifest_bitcode(manifest):
    import sys

    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import fetch_bootstrap_seeds

    fields = fetch_bootstrap_seeds.manifest_fields(manifest)
    directory = fetch_bootstrap_seeds.resolve(manifest)
    return directory / fields["bitcode_file"]


def seed_references(args, root, candidates):
    if args.seed_symbols_file:
        path = args.seed_symbols_file
        return seed_symbol_list(path, candidates), [{"method": "symbol_list", "path": relative(path, root)}]
    paths = [args.seed_bc] if args.seed_bc else sorted((root / "bootstrap").glob("*.bc"))
    if not paths:
        manifest = root / "bootstrap" / "SEED_MANIFEST.txt"
        if manifest.is_file():
            paths = [_resolve_manifest_bitcode(manifest)]
    if not paths:
        raise ValueError("no bootstrap/*.bc found; supply --seed-bc or --seed-symbols-file")
    commands = nm_commands(args.nm)
    found, evidence = set(), []
    for path in paths:
        with path.open("rb") as stream:
            binary = stream.read(4) in (b"BC\xc0\xde", b"\xde\xc0\x17\x0b")
        try:
            if not binary:
                symbols, method, source = fallback_seed(path, path.read_bytes(), candidates)
            else:
                symbols, method, source = nm_symbols(path, commands, undefined=True), "nm_undefined", path
        except ValueError:
            if args.nm or not binary:
                raise
            symbols, method, source = fallback_seed(path, path.read_bytes(), candidates)
        found.update(symbols)
        evidence.append({"method": method, "path": relative(source, root)})
    return found, evidence


def audit_reachability(args, root):
    definitions = c_inventory(root)
    if not definitions:
        raise ValueError("no exported C runtime definitions found in runtime/native/*.c")
    exports = kova_exports(root)
    candidates = definitions.keys() | exports
    seed, evidence = seed_references(args, root, candidates)
    if args.prod_obj:
        production = nm_symbols(args.prod_obj, nm_commands(args.nm), undefined=True)
        production_evidence = {"method": "nm_undefined", "path": relative(args.prod_obj, root)}
    else:
        production = production_source_references(root, candidates)
        production_evidence = {"method": "keel_source", "paths": list(PRODUCTION_TREES)}

    subsystems = defaultdict(lambda: dict.fromkeys(BUCKETS, 0))
    totals = dict.fromkeys(BUCKETS, 0)
    symbols = {}
    for name, paths in sorted(definitions.items()):
        if name in seed:
            bucket = "shared" if name in production else "seed_only"
        else:
            bucket = "production_only" if name in production else "unreferenced_or_internal"
        sources = sorted(paths)
        group = subsystem(name, sources[0])
        symbols[name] = {"subsystem": group, "bucket": bucket, "kova_exported": name in exports,
                         "c_sources": [path.as_posix() for path in sources]}
        subsystems[group][bucket] += 1
        totals[bucket] += 1
    ranked = sorted((name for name in subsystems if subsystems[name]["production_only"]),
                    key=lambda name: (-subsystems[name]["production_only"], name))
    return {
        "seed_evidence": evidence, "production_evidence": production_evidence,
        "symbols": symbols, "subsystems": dict(subsystems), "totals": totals,
        "top_production_only": [{"subsystem": name, "count": subsystems[name]["production_only"]}
                                for name in ranked],
        "kova_exports": sorted(exports),
    }


def print_reachability(report):
    print("# Runtime symbol reachability\n")
    print("Seed evidence — " + ", ".join(f'`{item["path"]}` ({item["method"]})'
                                         for item in report["seed_evidence"]))
    print(f'Production evidence — {report["production_evidence"]["method"]}\n')
    print("| Subsystem | " + " | ".join(BUCKETS) + " |")
    print("| --- | " + " | ".join("---:" for _ in BUCKETS) + " |")
    for name, counts in [*sorted(report["subsystems"].items()), ("**Total**", report["totals"])]:
        print(f"| {name} | " + " | ".join(str(counts[bucket]) for bucket in BUCKETS) + " |")
    top = ", ".join(f'{item["subsystem"]} ({item["count"]})' for item in report["top_production_only"][:5])
    print(f"\n**Top production_only cutover candidates** — {top or 'none'}")
    if sched := report["subsystems"].get("sched"):
        print(f'\n**sched pilot** — {sched["production_only"]} production_only, '
              f'{sched["shared"]} shared, {sched["seed_only"]} seed_only.')
    print(f'\nKova C ABI exports ({len(report["kova_exports"])}) — '
          + (", ".join(f"`{name}`" for name in report["kova_exports"]) or "none"))


def mach_map_symbols(lines):
    objects = {}
    table = None
    for line in lines:
        if line.startswith("#"):
            heading = line[1:].strip()
            if heading in ("Object files:", "Sections:", "Symbols:", "Dead Stripped Symbols:"):
                table = heading
        elif table == "Object files:" and (match := MACH_OBJECT.fullmatch(line)):
            objects[match[1]] = match[2].strip()
        elif table == "Symbols:" and (match := MACH_SYMBOL.fullmatch(line)):
            address, index, name = match.groups()
            if index in objects:
                yield normalize(name, "macho"), int(address, 16), objects[index]


def gnu_map_symbols(lines):
    # The discarded-section prefix can contain the same input sections as
    # the live map. Only follow input ownership in the final memory map.
    for index, line in enumerate(lines):
        if line.strip() == "Linker script and memory map":
            lines = lines[index + 1:]
            break
    provider = None
    for line in lines:
        if match := GNU_ROW.fullmatch(line):
            address, size, tail = match.groups()
            if size is not None:
                provider = tail if ARCHIVE_MEMBER.fullmatch(tail) or tail.endswith((".o", ".obj")) else None
            elif provider and MAP_NAME.fullmatch(tail):
                yield tail, int(address, 16), provider
        elif line.strip():
            provider = None


def lld_map_symbols(lines):
    provider = None
    for line in lines:
        if match := LLD_ROW.fullmatch(line):
            address, tail = match.groups()
            if input_section := LLD_INPUT.fullmatch(tail):
                provider = input_section[1]
            elif provider and not tail.startswith(".") and MAP_NAME.fullmatch(tail):
                yield tail, int(address, 16), provider
            elif tail.startswith("."):
                provider = None


def read_link_map(path):
    lines = read_text(path).splitlines()
    if "# Object files:" in lines and "# Symbols:" in lines:
        rows = mach_map_symbols(lines)
    elif any(line.split() == ["VMA", "LMA", "Size", "Align", "Out", "In", "Symbol"] for line in lines):
        rows = lld_map_symbols(lines)
    else:
        rows = gnu_map_symbols(lines)
    providers = defaultdict(set)
    for name, address, provider in rows:
        providers[name].add((address, provider))
    return providers


def is_archive_provider(provider, archive, bases):
    member = ARCHIVE_MEMBER.fullmatch(provider)
    if not member:
        return False
    path = Path(member[1])
    if path.is_absolute():
        return path.resolve() == archive
    return any((base / path).resolve() == archive for base in bases)


def check_provider(name, definitions, kova, rows, archive, bases):
    missing_from = [label for label, symbols in (("Kova archive", kova), ("final binary", definitions))
                    if name not in symbols]
    if missing_from:
        return {"status": "missing", "detail": "absent from " + " and ".join(missing_from)}
    addresses = definitions[name]
    matched = {(address, provider) for address, provider in rows if address in addresses}
    if not matched:
        if rows:
            actual = ", ".join(f"{address:#x}" for address in sorted(addresses))
            mapped = ", ".join(f"{address:#x}" for address in sorted({address for address, _ in rows}))
            detail = f"binary address {actual} differs from link map address {mapped}"
        else:
            detail = "no live link map entry proves the provider"
        return {"status": "unproven", "detail": detail}
    providers = sorted({provider for _, provider in matched})
    if len(providers) != 1 or {address for address, _ in matched} != addresses:
        return {"status": "unproven", "detail": "ambiguous or incomplete link map ownership",
                "providers": providers}
    if is_archive_provider(providers[0], archive, bases):
        return {"status": "verified", "providers": providers}
    return {"status": "shadowed", "detail": "final definition comes from " + providers[0],
            "providers": providers}


def verify_final_link(args, root):
    commands = nm_commands(args.nm)
    archive = args.rt_core_archive.resolve()
    kova = nm_symbols(archive, commands)
    if args.c_runtime_archive:
        c_paths = [args.c_runtime_archive]
    else:
        c_paths = sorted(path for path in args.c_objects.rglob("*")
                         if path.suffix in (".o", ".obj") and path.is_file())
        if not c_paths:
            raise ValueError(f"no .o or .obj files found in {args.c_objects}")
    c_providers = set().union(*(nm_symbols(path, commands) for path in c_paths))
    definitions = binary_definitions(args.binary, commands)
    seed_evidence = []
    if args.expect_kova:
        expected = {name.strip() for group in args.expect_kova for name in group.split(",")}
        if not all(MAP_NAME.fullmatch(name) for name in expected):
            raise ValueError("--expect-kova requires comma-separated symbol names")
    else:
        exports = kova | kova_exports(root)
        seed, seed_evidence = seed_references(args, root, exports)
        expected = (exports & definitions.keys()) - seed

    link_map = read_link_map(args.link_map) if args.link_map else {}
    bases = () if not args.link_map else (Path.cwd(), args.link_map.parent, args.binary.parent)
    results = {name: check_provider(name, definitions, kova, link_map.get(name, ()), archive, bases)
               for name in sorted(expected)}
    passed = bool(results) and all(result["status"] == "verified" for result in results.values())
    return {
        "passed": passed, "expected_archive": relative(args.rt_core_archive, root),
        "kova_providers": sorted(kova), "c_providers": sorted(c_providers),
        "duplicates": sorted(kova & c_providers), "seed_evidence": seed_evidence,
        "symbols": results,
    }


def print_verification(report):
    print(f'Exported definitions — {len(report["kova_providers"])} Kova, {len(report["c_providers"])} C')
    print(f'Duplicate definitions ({len(report["duplicates"])}) — ' + (", ".join(report["duplicates"]) or "none"))
    if not report["symbols"]:
        print("No active non-seed Kova exports found in the final binary.")
    for name, result in report["symbols"].items():
        if result["status"] == "verified":
            print(f'  verified {name} <- {result["providers"][0]}')
        else:
            print(f'- expected {name} <- {report["expected_archive"]}')
            print(f'+ {result["status"]} {name} — {result["detail"]}')
    print("Final-link provider verification " + ("PASS" if report["passed"] else "FAIL"))


def main(argv=None, *, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--audit-reachability", action="store_true", help="audit runtime references (default)")
    mode.add_argument("--verify-final-link", action="store_true", help="verify final native link providers")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    parser.add_argument("--nm", "--llvm-nm", help="path or name of an nm-compatible executable")
    seed = parser.add_mutually_exclusive_group()
    seed.add_argument("--seed-bc", type=Path, help="seed bitcode or textual LLVM IR")
    seed.add_argument("--seed-symbols-file", type=Path, help="seed undefined names, one per line or nm output")
    parser.add_argument("--prod-obj", type=Path, help="read production undefined symbols from a native object")
    parser.add_argument("--rt-core-archive", type=Path, help="Kova runtime core archive")
    c_runtime = parser.add_mutually_exclusive_group()
    c_runtime.add_argument("--c-runtime-archive", type=Path, help="C runtime archive")
    c_runtime.add_argument("--c-objects", type=Path, help="directory of C runtime object files")
    parser.add_argument("--binary", type=Path, help="final linked executable with symbols")
    parser.add_argument("--link-map", type=Path, help="linker map from the binary's link; needed for provider proof")
    parser.add_argument("--expect-kova", action="append",
                        help="comma-separated symbols to verify (default: active non-seed Kova exports)")
    args = parser.parse_args(argv)
    if args.verify_final_link:
        if not (args.rt_core_archive and (args.c_runtime_archive or args.c_objects) and args.binary):
            parser.error("--verify-final-link requires --rt-core-archive, --binary, and --c-runtime-archive or --c-objects")
        if args.prod_obj:
            parser.error("--prod-obj applies to reachability only")
    elif any((args.rt_core_archive, args.c_runtime_archive, args.c_objects, args.binary, args.link_map,
              args.expect_kova)):
        parser.error("archive, binary and linker map options require --verify-final-link")
    try:
        report = verify_final_link(args, root) if args.verify_final_link else audit_reachability(args, root)
    except (OSError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif args.verify_final_link:
        print_verification(report)
    else:
        print_reachability(report)
    return int(args.verify_final_link and not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
