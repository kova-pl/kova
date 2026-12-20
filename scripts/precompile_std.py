"""Precompile battery packages into a target-specific offline SDK overlay."""

import argparse
from contextlib import contextmanager
import errno
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import tarfile
import tempfile
import time

from generate_std_capability_index import FILE_LIST, generate, scan_std, signatures_in_module


ROOT = Path(__file__).resolve().parents[1]
TRIPLE = re.compile(r"[A-Za-z0-9_]+(?:-[A-Za-z0-9_.]+){2,}")
SDK_ABI = 2
SCALAR_TYPES = {
    "void", "bool", "String", "i8", "i16", "i32", "i64", "isize",
    "u8", "u16", "u32", "u64", "usize", "f32", "f64",
}
LLVM_DEFINITION = re.compile(r'^define [^@\n]+@("([^"]+)"|([-\w.$]+))\(', re.MULTILINE)
LLVM_LINKAGE = re.compile(r"^(?:weak(?:_odr)?|linkonce(?:_odr)?|available_externally) ")


def archive_ir(ir, summary):
    # Only expose portable call boundaries. The object contains its own
    # implementation closure, including private and generic callees.
    candidates = {}
    owner = summary["package"]
    def eligible(fn):
        return (not fn.get("type_params") and not fn.get("comptime") and not fn.get("extern_abi")
                and not any(fn["param_mut"]) and not any(fn["param_move"])
                and not any(row["name"] in ("may_suspend", "export") for row in fn.get("annotations", [])))

    for fn in summary["fns"]:
        if not eligible(fn):
            continue
        name = fn["name"]
        symbol = f"$pkg.{len(owner)}_{owner}{len(name)}_{name}" if summary.get("qualified_imports") else name
        candidates["keel_fn_" + symbol] = symbol
    if not summary.get("qualified_imports"):
        for method in summary["methods"]:
            if eligible(method) and not method.get("trait"):
                symbol = "$method." + method["name"]
                candidates["keel_fn_" + symbol] = symbol
    exports = []

    def isolate(match):
        symbol = match[2] or match[3]
        header = match[0]
        if header.startswith(("define internal ", "define private ")):
            return header
        definition = LLVM_LINKAGE.sub("", header.removeprefix("define "))
        if symbol in candidates:
            exports.append(candidates[symbol])
            return "define weak " + definition
        return "define internal " + definition

    return LLVM_DEFINITION.sub(isolate, ir), sorted(exports)


def package_entries(root, requested):
    manifest = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    batteries = {
        name: row for name, row in manifest["packages"].items()
        if name.startswith("std.") and row["tier"] not in ("TIER1_FREEZE", "INTERNAL_ONLY")
    }
    sources, modules = scan_std(root, batteries, manifest.get("query_files"))
    modules = {name: source for name, source in modules.items() if signatures_in_module(source, sources, modules)}
    if requested:
        for name in sorted(set(requested)):
            if name not in modules:
                raise ValueError(f"no battery package entry for {name!r}")
            yield name, modules[name]
        return

    # Select the canonical import for each declared package. Split modules
    # without a matching entry use the source file that imports the other
    # members, then the shortest import path for that entry.
    entries = {}
    for name, source in modules.items():
        declared, _, imports = sources[source]
        rank = (declared != name, name.count("."), -len(imports), name)
        if declared not in entries or rank < entries[declared][0]:
            entries[declared] = (rank, name, source)
    for _, name, source in sorted(entries.values(), key=lambda entry: entry[1]):
        yield name, source


def invoke(command, root, env, log_path, output=None):
    with log_path.open("wb") as log:
        if output:
            with output.open("wb") as stream:
                status = subprocess.run(command, cwd=root, env=env, stdout=stream, stderr=log).returncode
        else:
            status = subprocess.run(command, cwd=root, env=env, stdout=log, stderr=log).returncode
    if status:
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        raise RuntimeError(f"{' '.join(map(str, command))} failed ({status})\n" + "\n".join(tail))


def metadata_inputs(metadata, source, root):
    semantic, header = metadata.read_bytes().splitlines()
    metadata.write_bytes(header + b"\n")
    inputs = {}
    for record in json.loads(semantic)["files"]:
        path = (source.parent / record["path"]).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"source outside SDK distribution for {source}: {path}")
        inputs[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return header.decode("utf-8"), inputs


def valid_hex(value, width):
    return isinstance(value, str) and len(value) == width and bool(re.fullmatch("[0-9a-f]+", value))


# Adapted from tests/cli/test_kpir_binary_protocol.py so offline SDK builds
# can verify BLAKE3-256 without an external command or Python extension.
MASK32 = 0xFFFFFFFF
IV = (0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A,
      0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19)
PERMUTATION = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)
LANES = ((0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15),
         (0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14))
BLOCK = struct.Struct("<16I")


def ror32(word, shift):
    return (word >> shift) | ((word << (32 - shift)) & MASK32)


def blake3_compress(cv, block, counter, size, flags):
    state = [*cv, *IV[:4], counter & MASK32, counter >> 32, size, flags]
    message = BLOCK.unpack(block.ljust(BLOCK.size, b"\0"))
    for _ in range(7):
        for i, (a, b, c, d) in enumerate(LANES):
            for word, first, second in ((message[2 * i], 16, 12), (message[2 * i + 1], 8, 7)):
                state[a] = (state[a] + state[b] + word) & MASK32
                state[d] = ror32(state[d] ^ state[a], first)
                state[c] = (state[c] + state[d]) & MASK32
                state[b] = ror32(state[b] ^ state[c], second)
        message = tuple(message[i] for i in PERMUTATION)
    return tuple(a ^ b for a, b in zip(state[:8], state[8:]))


def blake3_node(data, chunk):
    if len(data) > 1024:
        # Split at the largest power-of-two chunk count with a right subtree.
        left = 1024 << (((len(data) - 1) // 1024).bit_length() - 1)
        children = (blake3_compress(*blake3_node(data[:left], chunk)) +
                    blake3_compress(*blake3_node(data[left:], chunk + left // 1024)))
        return IV, BLOCK.pack(*children), 0, BLOCK.size, 4  # PARENT

    cv = IV
    last = max(0, (len(data) - 1) // BLOCK.size)
    for i in range(last):
        block = data[i * BLOCK.size:(i + 1) * BLOCK.size]
        cv = blake3_compress(cv, block, chunk, BLOCK.size, int(i == 0))  # CHUNK_START
    block = data[last * BLOCK.size:]
    return cv, block, chunk, len(block), 2 | int(last == 0)  # CHUNK_END


def blake3_256(data):
    cv, block, counter, size, flags = blake3_node(data, 0)
    return struct.pack("<8I", *blake3_compress(cv, block, counter, size, flags | 8))  # ROOT


FACT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


def canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def declaration_key(record, kind):
    # Mirror bmeta_fact_decl_key in compiler/hir_facts/fact_wire.kova.
    name = record.get("name")
    trait = record.get("trait", "")
    if not isinstance(name, str) or not isinstance(trait, str):
        raise ValueError("invalid fact declaration name")
    logical = []
    depth = 0
    for char in name + ("." + trait if trait else ""):
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        elif not depth:
            logical.append(char)
    symbol = "".join(logical)
    if depth or not FACT_NAME.fullmatch(symbol):
        return None
    # The signature hashes a list of key:value fragments, without object braces.
    fields = [canonical_json(key) + ":" + canonical_json(record[key]) for key in sorted(record)
              if key != "comptime_body" and (key != "param_names" or "effects_of" in record)]
    signature = blake3_256(("[" + ",".join(fields) + "]").encode()).hex()
    return kind, symbol, signature


def raw_fact_rows(header):
    """Locate summary.semantic_facts[3] in an already validated JSON header."""
    decoder = json.JSONDecoder()
    separators = re.compile(r"[\s,:]*")

    def member(start, field):
        pos = separators.match(header, start + 1).end()
        found = None
        while header[pos] != "}":
            key, end = decoder.raw_decode(header, pos)
            pos = separators.match(header, end).end()
            if key == field:
                found = pos  # Match json.loads' last-key-wins behavior.
            _, end = decoder.raw_decode(header, pos)
            pos = separators.match(header, end).end()
        return found

    summary = member(separators.match(header).end(), "summary")
    facts = member(summary, "semantic_facts")
    pos = separators.match(header, facts + 1).end()
    for _ in range(3):
        _, end = decoder.raw_decode(header, pos)
        pos = separators.match(header, end).end()
    _, end = decoder.raw_decode(header, pos)
    return header[pos:end]


def valid_fact_section(summary, facts, header):
    owner = summary.get("package")
    if not isinstance(owner, str) or not FACT_NAME.fullmatch(owner):
        return False
    exports = {}
    for field in ("fns", "methods", "structs", "enums"):
        records = summary.get(field, [])
        if not isinstance(records, list):
            return False
        kind = "fn" if field in ("fns", "methods") else "type"
        for record in records:
            if not isinstance(record, dict):
                return False
            key = declaration_key(record, kind)
            if key is None:
                continue
            params = record.get("params", [])
            if key in exports or not isinstance(params, list):
                return False
            exports[key] = 1 + len(params) if kind == "fn" else 1
    _, target, digest, rows = facts
    previous = None
    for row in rows:
        if not valid_fact_row(row):
            return False
        key = tuple(row[:3])
        if exports.get(key) != len(row[3]) or (previous is not None and key <= previous):
            return False
        previous = key
    payload = f"kova.semantic-facts.v4\n{owner}\n{target}\n{raw_fact_rows(header)}"
    return blake3_256(payload.encode()).hex() == digest


def valid_fact_row(row):
    # Wire v4 stores one value vector per result/parameter plus function effects.
    if not isinstance(row, list) or len(row) != 5:
        return False
    kind, symbol, signature, values, effects = row
    if (kind not in ("fn", "type") or not isinstance(symbol, str) or not FACT_NAME.fullmatch(symbol)
            or not valid_hex(signature, 64) or not isinstance(values, list) or not values
            or (kind == "type" and len(values) != 1)):
        return False

    def vector(items, fields, required=()):
        return (isinstance(items, list) and len(items) == len(fields)
                and all((item is None and i not in required) or
                        (type(item) is field and (field is bool or 0 <= item < 2**63))
                        for i, (item, field) in enumerate(zip(items, fields))))

    value_types = (int, int, int, int, int, int, int, int, bool, int, bool, int)
    effect_types = (int, int, bool, int, bool, int, bool, bool, bool)
    if not vector(effects, effect_types) or (effects[5] is not None and effects[5] > 7):
        return False
    for index, value in enumerate(values):
        if not vector(value, value_types, (0, 1, 2, 3, 4, 9)):
            return False
        known, flags, storage, access, keepalive, extent, size, align, _, witnesses, frozen, prefix = value
        if (known > 2047 or flags & ~known
                or (flags & 128 and (not flags & 256 or flags & 32))
                or (flags & 1024 and not flags & 128) or storage > 6 or access > 4 or keepalive > 5
                or witnesses > 15 or bool(witnesses & 8) != (frozen is True)
                or (frozen and (keepalive != 4 or access != 4))):
            return False
        if (size is None) != (align is None) or (align is not None and (not align or align & (align - 1))):
            return False
        # Slot zero is the result. Only a parameter can own an interval.
        if extent is not None and (not 1 <= index <= 2**32 or not extent or prefix != extent):
            return False
    return True


def validate_metadata(header, name):
    document = json.loads(header)
    if not isinstance(document, dict):
        raise ValueError(f"invalid metadata emitted for {name}")
    version = document.get("version")
    fingerprint = document.get("fingerprint")
    summary = document.get("summary")
    if (type(version) is not int or version not in (1, 2, 3)
            or not isinstance(fingerprint, str) or not fingerprint or not isinstance(summary, dict)):
        raise ValueError(f"invalid metadata emitted for {name}")
    facts = summary.get("semantic_facts")
    if version >= 2 and (not isinstance(facts, list) or len(facts) != 4
                         or type(facts[0]) is not int or facts[0] != (4 if version == 3 else version)
                         or not isinstance(facts[1], str) or not facts[1].strip()):
        raise ValueError(f"invalid v{version} semantic facts or target emitted for {name}")
    if version == 3:
        layers = summary.get("bmeta_layers")
        if (not valid_hex(fingerprint, 16) or document.get("semantic_fingerprint") != fingerprint
                or not isinstance(layers, dict) or layers.get("abi") != "l3_abi_v3"
                or layers.get("l3_anchored_to_l1") is not True
                or not all(valid_hex(layers.get(key), 16) for key in
                           ("l1_public_contract", "l2_private_impl_summary", "l3_entry_abi"))
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_ .-]*", facts[1])
                or not valid_hex(facts[2], 64) or not isinstance(facts[3], list)
                or not valid_fact_section(summary, facts, header)):
            raise ValueError(f"invalid v3 metadata emitted for {name}")
    return summary


def precompile(args, root, staging):
    env = {
        **os.environ, "KEEL_SOURCE_ROOT": str(root), "KOVA_STD_DIR": str(root / "std"),
        "KEEL_STD_DIR": str(root / "std"), "KEEL_NO_CACHE": "1",
        "KEEL_STD_SDK_PRECOMPILE": "1",
    }
    env.pop("KEEL_INSTALLED_ROOT", None)
    cache = staging / "std" / "cache" / args.target
    cache.mkdir(parents=True)
    log = staging / "tool.log"
    obj = staging / "package.o"
    ir = staging / "package.ll"
    version = staging / "version"
    invoke([args.kova, "--version"], root, env, log, version)
    compiler = version.read_text(encoding="utf-8").strip()
    packages = {}
    for name, relative in package_entries(root, args.package):
        metadata = cache / "bmeta" / relative.with_suffix(".bmeta")
        suffix = ".lib" if "-windows-" in args.target else ".a"
        library = cache / "lib" / f"lib{name}{suffix}"
        metadata.parent.mkdir(parents=True, exist_ok=True)
        library.parent.mkdir(parents=True, exist_ok=True)
        source = root / relative
        options = [source, f"--target={args.target}", "--opt=0", "--backend=llvm"]
        invoke([args.kova, "check", *options, "--emit-sema-json", "--emit-bmeta"], root, env, log, metadata)
        header, inputs = metadata_inputs(metadata, source, root)
        summary = validate_metadata(header, name)
        invoke([args.kova, "check", *options, "--emit-llvm"], root, env, log, ir)
        isolated, exports = archive_ir(ir.read_text(encoding="utf-8"), summary)
        ir.write_text(isolated, encoding="utf-8", newline="\n")
        pic = [] if args.target.startswith(("wasm32-", "wasm64-")) or suffix == ".lib" else ["-fPIC"]
        invoke([
            args.clang, f"--target={args.target}", "-O0", *pic, "-ffunction-sections",
            "-fdata-sections", "-Wno-override-module", "-c", ir, "-o", obj,
        ], root, env, log)
        invoke([args.ar, "rcsD", library, obj], root, env, log)
        # The legacy metadata format omits some layouts and source bodies.
        # Signature-only modules can be loaded directly from metadata.
        has_declarations = any(summary.get(key) for key in (
            "aliases", "structs", "enums", "traits", "methods", "impls", "consts", "lazy_imports",
        ))
        standalone = (name == summary["package"] and not has_declarations
                      and len(exports) == len(summary["fns"])
                      and all(set([fn["ret"], *fn["params"]]) <= SCALAR_TYPES for fn in summary["fns"])
                      and len(inputs) == 1)
        row = {
            "bmeta": metadata.relative_to(cache).as_posix(),
            "archive": library.relative_to(cache).as_posix(),
            "source": relative.relative_to("std").as_posix(),
            "inputs": inputs,
            "metadata_sha256": hashlib.sha256(metadata.read_bytes()).hexdigest(),
            "archive_sha256": hashlib.sha256(library.read_bytes()).hexdigest(),
            "standalone": standalone,
            "exports": {name: True for name in exports},
        }
        companion = metadata.with_suffix(".comptime")
        if companion.is_file():
            row["comptime"] = companion.relative_to(cache).as_posix()
            row["comptime_sha256"] = hashlib.sha256(companion.read_bytes()).hexdigest()
        packages[name] = row
    (cache / "packages.json").write_text(
        json.dumps({"target": args.target, "abi": SDK_ABI, "compiler": compiler, "packages": packages},
                   indent=2) + "\n",
        encoding="utf-8", newline="\n",
    )
    return cache, len(packages)


def seal_generation(cache):
    manifest = cache / "packages.json"
    contents = manifest.read_bytes()
    payload = [path for path in cache.iterdir() if path != manifest]
    generation = cache / "generations" / hashlib.sha256(contents).hexdigest()
    generation.mkdir(parents=True)
    for path in payload:
        path.rename(generation / path.name)
    (generation / manifest.name).write_bytes(contents)
    return generation


def write_archive(output, cache, index, triple):
    files = [
        (f"std/cache/{triple}/{file.relative_to(cache).as_posix()}", file)
        for file in cache.rglob("*") if file.is_file()
    ]
    files.extend(
        (f"index/{name}", index / name)
        for name in (index / FILE_LIST).read_text(encoding="ascii").splitlines()
    )
    with output.open("wb") as stream, gzip.GzipFile(fileobj=stream, filename="", mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            for name, path in sorted(files):
                info = tarfile.TarInfo(name)
                info.size = path.stat().st_size
                info.mode = 0o644
                with path.open("rb") as contents:
                    archive.addfile(info, contents)


@contextmanager
def publication_lock(path):
    # Leave the lock file in place so waiters always lock the same inode.
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def publish(cache, archive, final_cache, final_archive):
    manifest = final_cache / "packages.json"
    previous = archive.with_name("previous")
    generation, = (cache / "generations").iterdir()
    with publication_lock(final_cache.parent / f".{final_cache.name}.lock"):
        published = final_cache / "generations" / generation.name
        published.parent.mkdir(parents=True, exist_ok=True)
        # A reader may still link this generation after a later publication.
        if not published.exists():
            generation.rename(published)
        if manifest.exists():
            previous.write_bytes(manifest.read_bytes())
        (cache / manifest.name).replace(manifest)
        try:
            archive.replace(final_archive)
        except OSError:
            if previous.exists():
                previous.replace(manifest)
            else:
                manifest.unlink()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path, required=True, help="SDK overlay output directory")
    parser.add_argument("--target", required=True)
    parser.add_argument("--kova", type=Path, required=True)
    parser.add_argument("--ar", default="llvm-ar")
    parser.add_argument("--clang", default="clang")
    parser.add_argument("--index", type=Path, help="use an already generated offline index")
    parser.add_argument("--package", action="append", default=[], help="precompile a specific battery package")
    args = parser.parse_args()
    if not TRIPLE.fullmatch(args.target):
        parser.error("expected a target triple")
    root = args.root.resolve()
    args.kova = args.kova.resolve()
    output = args.out.resolve()
    final_cache = output / "std" / "cache" / args.target
    final_cache.parent.mkdir(parents=True, exist_ok=True)
    archive_name = f"kova-std-{args.target}.tar.gz"
    try:
        with tempfile.TemporaryDirectory(prefix=".kova-std-", dir=output) as directory:
            staging = Path(directory)
            cache, count = precompile(args, root, staging)
            seal_generation(cache)
            index = args.index
            if index is None:
                index = staging / "index"
                generate(root, index)
            archive = staging / archive_name
            write_archive(archive, cache, index, args.target)
            publish(cache, archive, final_cache, output / archive_name)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Precompiled {count} std battery packages for {args.target}")


if __name__ == "__main__":
    main()
